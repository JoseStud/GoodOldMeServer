"""Tests for the stacks-deploy-ref stage script.

Runs .github/scripts/stacks/advance_stacks_deploy_ref.sh against a local fake
GitHub API (GITHUB_API_URL) and a stub `infisical` binary, with a throwaway
RSA key standing in for the GitHub App key. Real curl, jq and openssl are
used, so the App JWT the fake API receives is checked for a valid RS256
signature. No network or real secret is touched.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ".github/scripts/stacks/advance_stacks_deploy_ref.sh"

OWNER = "JoseStud"
REPO = "stacks"
APP_ID = "123456"
INSTALLATION_ID = 4242
INSTALL_TOKEN = "ghs_FAKEinstallationTOKEN0123456789abcdef"

SHA_A = "a" * 40
SHA_B = "b" * 40

STUB_INFISICAL = """\
#!/usr/bin/env bash
# `infisical run --path=X -- cmd...`: run cmd with fake secrets for path X.
path=""
while [[ $# -gt 0 && "$1" != "--" ]]; do
  case "$1" in --path=*) path="${1#--path=}" ;; esac
  shift
done
shift
if [[ "${path}" == "/management" ]]; then
  [[ -n "${STUB_APP_ID:-}" ]] && export STACKS_DEPLOY_APP_ID="${STUB_APP_ID}"
  [[ -n "${STUB_APP_KEY_FILE:-}" ]] && export STACKS_DEPLOY_APP_PRIVATE_KEY="$(cat "${STUB_APP_KEY_FILE}")"
fi
exec "$@"
"""


def _b64url_decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


@dataclass
class FakeGitHub:
    """State and scripted failures for the fake GitHub REST API."""

    deploy_sha: str | None = None
    # (method, route) -> (status, message); route is one of
    # "installation", "access_tokens", "get_ref", "create_ref", "update_ref".
    failures: dict[tuple[str, str], tuple[int, str]] = field(default_factory=dict)
    # Accept ref writes with a success status but do not apply them.
    drop_writes: bool = False
    requests: list[dict] = field(default_factory=list)

    @property
    def writes(self) -> list[dict]:
        return [r for r in self.requests if r["route"] in {"create_ref", "update_ref"}]


def _route(method: str, path: str) -> str | None:
    repo = f"/repos/{OWNER}/{REPO}"
    routes = {
        ("GET", f"{repo}/installation"): "installation",
        ("POST", f"/app/installations/{INSTALLATION_ID}/access_tokens"): "access_tokens",
        ("GET", f"{repo}/git/ref/heads/deploy"): "get_ref",
        ("POST", f"{repo}/git/refs"): "create_ref",
        ("PATCH", f"{repo}/git/refs/heads/deploy"): "update_ref",
    }
    return routes.get((method, path))


def _make_handler(state: FakeGitHub):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # keep pytest output clean
            return

        def _send(self, status: int, payload: dict | None = None) -> None:
            body = json.dumps(payload or {}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            route = _route(self.command, self.path)
            auth = self.headers.get("Authorization", "")
            bearer = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
            state.requests.append({
                "method": self.command,
                "path": self.path,
                "route": route,
                "bearer": bearer,
                "body": json.loads(raw) if raw else None,
            })

            if route is None:
                self._send(404, {"message": "Not Found"})
                return
            if (self.command, route) in state.failures:
                status, message = state.failures[(self.command, route)]
                self._send(status, {"message": message})
                return

            # App endpoints take the JWT; repo endpoints the installation token.
            if route in {"installation", "access_tokens"}:
                if bearer.count(".") != 2:
                    self._send(401, {"message": "A JSON web token could not be decoded"})
                    return
            elif bearer != INSTALL_TOKEN:
                self._send(401, {"message": "Bad credentials"})
                return

            body = state.requests[-1]["body"]
            if route == "installation":
                self._send(200, {"id": INSTALLATION_ID})
            elif route == "access_tokens":
                self._send(201, {"token": INSTALL_TOKEN, "expires_at": "2099-01-01T00:00:00Z"})
            elif route == "get_ref":
                if state.deploy_sha is None:
                    self._send(404, {"message": "Not Found"})
                else:
                    self._send(200, {
                        "ref": "refs/heads/deploy",
                        "object": {"sha": state.deploy_sha, "type": "commit"},
                    })
            elif route == "create_ref":
                if state.deploy_sha is not None:
                    self._send(422, {"message": "Reference already exists"})
                    return
                if not state.drop_writes:
                    state.deploy_sha = body["sha"]
                self._send(201, {"ref": body["ref"], "object": {"sha": body["sha"]}})
            elif route == "update_ref":
                if not state.drop_writes:
                    state.deploy_sha = body["sha"]
                self._send(200, {"ref": "refs/heads/deploy", "object": {"sha": body["sha"]}})

        do_GET = _handle
        do_POST = _handle
        do_PATCH = _handle

    return Handler


@pytest.fixture(autouse=True)
def require_tools() -> None:
    for tool in ("curl", "jq", "openssl"):
        if shutil.which(tool) is None:
            pytest.skip(f"{tool} is required for the deploy-ref script")


@pytest.fixture(scope="module")
def app_key(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A throwaway RSA key pair standing in for the GitHub App key."""
    keydir = tmp_path_factory.mktemp("app-key")
    private = keydir / "app.pem"
    public = keydir / "app.pub.pem"
    subprocess.run(
        ["openssl", "genrsa", "-out", str(private), "2048"],
        check=True, capture_output=True,
    )
    subprocess.run(
        ["openssl", "pkey", "-in", str(private), "-pubout", "-out", str(public)],
        check=True, capture_output=True,
    )
    return {"private": private, "public": public}


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture
def api_url(github: FakeGitHub):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(github))
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def stubs(tmp_path: Path) -> Path:
    stub_dir = tmp_path / "stubs"
    stub_dir.mkdir()
    stub = stub_dir / "infisical"
    stub.write_text(STUB_INFISICAL)
    stub.chmod(0o755)
    return stub_dir


def _run(
    api_url: str,
    stubs: Path,
    app_key: dict[str, Path],
    stacks_sha: str,
    *,
    shadow_mode: str = "false",
    with_app_id: bool = True,
    with_app_key: bool = True,
) -> subprocess.CompletedProcess:
    env = {
        k: v for k, v in os.environ.items()
        if "proxy" not in k.lower()
        and k not in {"SHADOW_MODE", "STACKS_REPO_OWNER", "STACKS_REPO_NAME", "INFISICAL_MACHINE_IDENTITY_ID"}
    }
    env.update(
        PATH=f"{stubs}:{env.get('PATH', '')}",
        NO_PROXY="127.0.0.1,localhost",
        GITHUB_API_URL=api_url,
        INFISICAL_PROJECT_ID="test-project",
        INFISICAL_TOKEN="test-infisical-token",
        SHADOW_MODE=shadow_mode,
    )
    if with_app_id:
        env["STUB_APP_ID"] = APP_ID
    if with_app_key:
        env["STUB_APP_KEY_FILE"] = str(app_key["private"])

    return subprocess.run(
        ["bash", SCRIPT, stacks_sha],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _assert_no_credentials_in_output(
    proc: subprocess.CompletedProcess, github: FakeGitHub, app_key: dict[str, Path]
) -> None:
    output = proc.stdout + proc.stderr
    assert INSTALL_TOKEN not in output
    for bearer in {r["bearer"] for r in github.requests if r["bearer"]}:
        assert bearer not in output, "the App JWT must never be printed"
        # No fragment of a JWT either (header.payload is distinctive).
        assert bearer.rsplit(".", 1)[0] not in output
    key_lines = [
        line for line in app_key["private"].read_text().splitlines()
        if line and not line.startswith("-----")
    ]
    assert not any(line in output for line in key_lines), "no key material in output"
    assert "PRIVATE KEY" not in output


# ── Happy paths ────────────────────────────────────────────────────────────


def test_creates_ref_when_absent(api_url, stubs, app_key, github) -> None:
    proc = _run(api_url, stubs, app_key, SHA_B)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert github.deploy_sha == SHA_B
    assert [w["route"] for w in github.writes] == ["create_ref"]
    assert github.writes[0]["body"] == {"ref": "refs/heads/deploy", "sha": SHA_B}
    assert f"refs/heads/deploy: created at {SHA_B}" in proc.stdout
    _assert_no_credentials_in_output(proc, github, app_key)


def test_noop_when_already_current(api_url, stubs, app_key, github) -> None:
    github.deploy_sha = SHA_B

    proc = _run(api_url, stubs, app_key, SHA_B)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert github.writes == []
    assert f"refs/heads/deploy is already at {SHA_B}." in proc.stdout
    _assert_no_credentials_in_output(proc, github, app_key)


@pytest.mark.parametrize(
    ("current", "target"),
    [(SHA_A, SHA_B), (SHA_B, SHA_A)],
    ids=["forward", "backward-rollback"],
)
def test_force_moves_ref(api_url, stubs, app_key, github, current, target) -> None:
    github.deploy_sha = current

    proc = _run(api_url, stubs, app_key, target)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert github.deploy_sha == target
    assert [w["route"] for w in github.writes] == ["update_ref"]
    # force is what lets a gitlink revert move deploy backwards.
    assert github.writes[0]["body"] == {"sha": target, "force": True}
    assert f"refs/heads/deploy: {current} -> {target}" in proc.stdout
    _assert_no_credentials_in_output(proc, github, app_key)


def test_token_is_narrowed_and_jwt_is_valid(api_url, stubs, app_key, github, tmp_path) -> None:
    github.deploy_sha = SHA_A

    proc = _run(api_url, stubs, app_key, SHA_B)
    assert proc.returncode == 0, proc.stdout + proc.stderr

    mint = next(r for r in github.requests if r["route"] == "access_tokens")
    assert mint["body"] == {"repositories": [REPO], "permissions": {"contents": "write"}}

    # Ref reads and writes use the installation token, not the App JWT.
    for request in github.requests:
        if request["route"] in {"get_ref", "create_ref", "update_ref"}:
            assert request["bearer"] == INSTALL_TOKEN

    jwt = mint["bearer"]
    header_b64, payload_b64, signature_b64 = jwt.split(".")
    assert json.loads(_b64url_decode(header_b64)) == {"alg": "RS256", "typ": "JWT"}
    payload = json.loads(_b64url_decode(payload_b64))
    assert payload["iss"] == APP_ID
    assert 0 < payload["exp"] - payload["iat"] <= 600

    signature = tmp_path / "jwt.sig"
    signature.write_bytes(_b64url_decode(signature_b64))
    verify = subprocess.run(
        [
            "openssl", "dgst", "-sha256",
            "-verify", str(app_key["public"]),
            "-signature", str(signature),
        ],
        input=f"{header_b64}.{payload_b64}".encode(),
        capture_output=True,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr


# ── Shadow mode ────────────────────────────────────────────────────────────


def test_shadow_mode_reads_but_never_writes(api_url, stubs, app_key, github) -> None:
    github.deploy_sha = SHA_A

    proc = _run(api_url, stubs, app_key, SHA_B, shadow_mode="true")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert github.writes == []
    assert github.deploy_sha == SHA_A
    # It still proved the credential works: token minted and ref read.
    routes = [r["route"] for r in github.requests]
    assert "access_tokens" in routes and "get_ref" in routes
    assert f"would move refs/heads/deploy: {SHA_A} -> {SHA_B}" in proc.stdout
    _assert_no_credentials_in_output(proc, github, app_key)


# ── Failures ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (("GET", "installation"), 401),
        (("POST", "access_tokens"), 403),
        (("PATCH", "update_ref"), 403),
        (("PATCH", "update_ref"), 404),
        (("PATCH", "update_ref"), 422),
    ],
    ids=["installation-401", "mint-403", "update-403", "update-404", "update-422"],
)
def test_rejections_fail_and_leave_ref_unchanged(
    api_url, stubs, app_key, github, failure, status
) -> None:
    github.deploy_sha = SHA_A
    github.failures[failure] = (status, "Rejected by fake API")

    proc = _run(api_url, stubs, app_key, SHA_B)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"GitHub API {status} while" in proc.stderr
    assert "Rejected by fake API" in proc.stderr
    assert github.deploy_sha == SHA_A
    _assert_no_credentials_in_output(proc, github, app_key)


def test_create_rejected_with_422(api_url, stubs, app_key, github) -> None:
    github.failures[("POST", "create_ref")] = (422, "Repository rule violations found")

    proc = _run(api_url, stubs, app_key, SHA_B)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "GitHub API 422 while creating refs/heads/deploy" in proc.stderr
    assert github.deploy_sha is None
    _assert_no_credentials_in_output(proc, github, app_key)


@pytest.mark.parametrize(
    ("with_app_id", "with_app_key", "missing"),
    [
        (False, True, "STACKS_DEPLOY_APP_ID"),
        (True, False, "STACKS_DEPLOY_APP_PRIVATE_KEY"),
        (False, False, "STACKS_DEPLOY_APP_ID STACKS_DEPLOY_APP_PRIVATE_KEY"),
    ],
    ids=["no-app-id", "no-private-key", "neither"],
)
def test_missing_credential_fails_without_contacting_github(
    api_url, stubs, app_key, github, with_app_id, with_app_key, missing
) -> None:
    proc = _run(
        api_url, stubs, app_key, SHA_B,
        with_app_id=with_app_id, with_app_key=with_app_key,
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"Missing required secret(s) in /management: {missing}" in proc.stderr
    assert github.requests == []


def test_read_back_mismatch_fails(api_url, stubs, app_key, github) -> None:
    github.deploy_sha = SHA_A
    github.drop_writes = True

    proc = _run(api_url, stubs, app_key, SHA_B)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert f"refs/heads/deploy reads back as {SHA_A}, expected {SHA_B}." in proc.stderr
    _assert_no_credentials_in_output(proc, github, app_key)


@pytest.mark.parametrize("bad_sha", ["", "main", "A" * 40, "a" * 39])
def test_invalid_sha_is_rejected_before_any_call(api_url, stubs, app_key, github, bad_sha) -> None:
    proc = _run(api_url, stubs, app_key, bad_sha)

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "Invalid STACKS_SHA" in proc.stdout
    assert github.requests == []
