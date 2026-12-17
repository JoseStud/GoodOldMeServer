"""Tests for the health-gated webhook redeploy stage.

Runs .github/scripts/stages/health_gated_redeploy.sh against stub
`infisical`, `curl`, `gomplate` and `sleep` binaries, so no network or
real secrets are touched. The stub curl records every URL it is asked for.
A local bare repo stands in for JoseStud/stacks (STACKS_REPO_URL), so the
stage's checkout of STACKS_SHA and its refs/heads/deploy check use real git.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

MANIFEST = """\
version: 1
stacks:
  management:
    compose_path: management/docker-compose.yml
    portainer_managed: false
    depends_on: []
  gateway:
    compose_path: gateway/docker-compose.yml
    portainer_managed: true
    depends_on: []
    healthcheck_url: https://gateway-health.{{ .Env.BASE_DOMAIN }}/healthz
  auth:
    compose_path: auth/docker-compose.yml
    portainer_managed: true
    depends_on: [gateway]
    healthcheck_url: https://auth.{{ .Env.BASE_DOMAIN }}/api/health
  home-dashboard:
    compose_path: home-dashboard/docker-compose.yml
    portainer_managed: true
    depends_on: [gateway, auth]
"""

STUB_INFISICAL = """\
#!/usr/bin/env bash
# `infisical run --path=X -- cmd...`: run cmd with fake secrets for path X.
path=""
while [[ $# -gt 0 && "$1" != "--" ]]; do
  case "$1" in --path=*) path="${1#--path=}" ;; esac
  shift
done
shift
case "${path}" in
  /infrastructure)
    [[ -n "${STUB_BASE_DOMAIN:-}" ]] && export BASE_DOMAIN="${STUB_BASE_DOMAIN}" ;;
  /deployments)
    export WEBHOOK_URL_GATEWAY=https://hooks.invalid/gateway
    export WEBHOOK_URL_AUTH=https://hooks.invalid/auth
    export WEBHOOK_URL_HOME_DASHBOARD=https://hooks.invalid/home-dashboard ;;
esac
exec "$@"
"""

STUB_CURL = """\
#!/usr/bin/env bash
for a in "$@"; do case "$a" in http*) echo "$a" >> "${STUB_LOG}" ;; esac; done
printf 200
"""

STUB_GOMPLATE = """\
#!/usr/bin/env bash
sed "s/{{ \\.Env\\.BASE_DOMAIN }}/${BASE_DOMAIN}/g"
"""


@pytest.fixture(autouse=True)
def require_yq() -> None:
    if shutil.which("yq") is None:
        pytest.skip("yq is required for the webhook redeploy script")


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        [
            "git",
            "-c", "user.name=test",
            "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false",
            "-c", "init.defaultBranch=main",
            "-c", "push.negotiate=false",
            *args,
        ],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def stacks_remote(tmp_path: Path) -> dict[str, str]:
    """A bare stacks repo with two commits that both carry MANIFEST.

    Returns the file:// URL plus the commit SHAs: `old` and `trusted`
    (the newer one, used as STACKS_SHA). No refs/heads/deploy yet.
    """
    src = tmp_path / "stacks-src"
    src.mkdir()
    _git("init", "-q", cwd=src)
    (src / "stacks.yaml").write_text(MANIFEST)
    _git("add", ".", cwd=src)
    _git("commit", "-qm", "old", cwd=src)
    old = _git("rev-parse", "HEAD", cwd=src)
    (src / "README.md").write_text("trusted\n")
    _git("add", ".", cwd=src)
    _git("commit", "-qm", "trusted", cwd=src)
    trusted = _git("rev-parse", "HEAD", cwd=src)

    bare = tmp_path / "stacks.git"
    _git("init", "-q", "--bare", str(bare), cwd=tmp_path)
    url = f"file://{bare}"
    _git("push", "-q", url, f"{trusted}:refs/heads/main", cwd=src)
    return {"url": url, "src": str(src), "old": old, "trusted": trusted}


def _set_deploy_ref(remote: dict[str, str], sha: str) -> None:
    _git("push", "-q", "--force", remote["url"], f"{sha}:refs/heads/deploy", cwd=Path(remote["src"]))


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """A checkout-shaped dir: real .github scripts plus a fixture manifest."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".github").symlink_to(REPO_ROOT / ".github")
    (work / "stacks").mkdir()
    (work / "stacks/stacks.yaml").write_text(MANIFEST)

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in {
        "infisical": STUB_INFISICAL,
        "curl": STUB_CURL,
        "gomplate": STUB_GOMPLATE,
        "sleep": "#!/bin/sh\nexit 0\n",
    }.items():
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    return work


def _run(
    workdir: Path,
    base_domain: str | None,
    *,
    stacks_sha: str = "",
    repo_url: str = "",
    shadow_mode: str | None = None,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    stubs = workdir.parent / "stubs"
    log = workdir.parent / "calls.log"
    log.write_text("")

    env = {
        k: v for k, v in os.environ.items()
        if k not in {"BASE_DOMAIN", "STACKS_SHA", "SHADOW_MODE", "STACKS_REPO_URL"}
        and not k.startswith("WEBHOOK_URL_")
    }
    env.update(
        PATH=f"{stubs}:{env.get('PATH', '')}",
        INFISICAL_PROJECT_ID="test-project",
        INFISICAL_TOKEN="test-token",
        STUB_LOG=str(log),
    )
    if base_domain is not None:
        env["STUB_BASE_DOMAIN"] = base_domain
    if stacks_sha:
        env["STACKS_SHA"] = stacks_sha
    if repo_url:
        env["STACKS_REPO_URL"] = repo_url
    if shadow_mode is not None:
        env["SHADOW_MODE"] = shadow_mode

    proc = subprocess.run(
        ["bash", ".github/scripts/stages/health_gated_redeploy.sh"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc, [line for line in log.read_text().splitlines() if line]


def _run_trusted(workdir: Path, remote: dict[str, str], base_domain: str | None):
    """Run with STACKS_SHA = remote's trusted commit and deploy pointing at it."""
    _set_deploy_ref(remote, remote["trusted"])
    return _run(
        workdir,
        base_domain,
        stacks_sha=remote["trusted"],
        repo_url=remote["url"],
    )


def test_missing_base_domain_aborts_before_any_webhook(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    proc, calls = _run_trusted(workdir, stacks_remote, base_domain=None)

    assert proc.returncode != 0
    assert "BASE_DOMAIN is missing" in proc.stderr
    assert not [c for c in calls if c.startswith("https://hooks.invalid/")], (
        "no production webhook may fire when BASE_DOMAIN is unresolved"
    )


def test_redeploys_in_dependency_order_with_health_gates(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    proc, calls = _run_trusted(workdir, stacks_remote, base_domain="example.invalid")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    webhooks = [c.rsplit("/", 1)[1] for c in calls if c.startswith("https://hooks.invalid/")]
    assert webhooks == ["gateway", "auth", "home-dashboard"]

    # Every health URL is fully rendered (no empty domain, no template left).
    health = [c for c in calls if not c.startswith("https://hooks.invalid/")]
    assert health, "health gates must be polled"
    assert all(".example.invalid/" in c for c in health)

    # gateway must be healthy before auth's webhook fires.
    assert calls.index("https://gateway-health.example.invalid/healthz") < calls.index(
        "https://hooks.invalid/auth"
    )


def test_deploy_ref_at_other_commit_aborts_before_any_call(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    _set_deploy_ref(stacks_remote, stacks_remote["old"])

    proc, calls = _run(
        workdir,
        base_domain="example.invalid",
        stacks_sha=stacks_remote["trusted"],
        repo_url=stacks_remote["url"],
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert (
        f"refs/heads/deploy is at {stacks_remote['old']}, "
        f"expected {stacks_remote['trusted']}." in proc.stderr
    )
    assert calls == [], "no webhook or health URL may be called on deploy-ref drift"


def test_missing_deploy_ref_aborts_before_any_call(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    proc, calls = _run(
        workdir,
        base_domain="example.invalid",
        stacks_sha=stacks_remote["trusted"],
        repo_url=stacks_remote["url"],
    )

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert (
        f"refs/heads/deploy is at <missing>, expected {stacks_remote['trusted']}."
        in proc.stderr
    )
    assert calls == []


def test_empty_stacks_sha_aborts_before_any_call(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    _set_deploy_ref(stacks_remote, stacks_remote["trusted"])

    proc, calls = _run(workdir, base_domain="example.invalid", repo_url=stacks_remote["url"])

    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "STACKS_SHA is empty" in proc.stderr
    assert calls == []


def test_shadow_mode_exits_before_deploy_ref_check(
    workdir: Path, stacks_remote: dict[str, str]
) -> None:
    _set_deploy_ref(stacks_remote, stacks_remote["old"])

    proc, calls = _run(
        workdir,
        base_domain="example.invalid",
        stacks_sha=stacks_remote["trusted"],
        repo_url=stacks_remote["url"],
        shadow_mode="true",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "SHADOW_MODE=true: skipping webhook trigger mutations." in proc.stdout
    assert calls == []
