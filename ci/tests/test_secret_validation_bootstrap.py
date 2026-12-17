"""Tests for the bootstrap part of the secret preflight stage.

Runs .github/scripts/stages/secret_validation.sh against a stub `infisical`
binary, so no network or real secrets are touched. The stub answers every
`infisical run --path=X` lookup with a dummy non-placeholder value unless the
test marks that secret as missing or as a placeholder, and records each
lookup it serves.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

STUB_INFISICAL = """\
#!/usr/bin/env bash
# `infisical run --path=X -- cmd...`: export $SECRET_NAME for path X, run cmd.
path=""
while [[ $# -gt 0 && "$1" != "--" ]]; do
  case "$1" in --path=*) path="${1#--path=}" ;; esac
  shift
done
shift
key="${path}:${SECRET_NAME:-}"
echo "${key}" >> "${STUB_LOG}"
if [[ " ${STUB_MISSING:-} " == *" ${key} "* ]]; then
  :
elif [[ " ${STUB_PLACEHOLDER:-} " == *" ${key} "* ]]; then
  export "${SECRET_NAME}=your_secret_here"
elif [[ "${SECRET_NAME:-}" == *_URL ]]; then
  export "${SECRET_NAME}=https://hooks.invalid/${SECRET_NAME}"
elif [[ -n "${SECRET_NAME:-}" ]]; then
  export "${SECRET_NAME}=stub-value-${RANDOM}"
fi
exec "$@"
"""


@pytest.fixture
def stub_dir(tmp_path: Path) -> Path:
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    stub = stubs / "infisical"
    stub.write_text(STUB_INFISICAL)
    stub.chmod(0o755)
    return stubs


def _run(
    stub_dir: Path,
    *,
    run_ansible: bool,
    run_host_sync: bool = False,
    missing: tuple[str, ...] = (),
    placeholder: tuple[str, ...] = (),
) -> tuple[subprocess.CompletedProcess, list[str]]:
    log = stub_dir.parent / "lookups.log"
    log.write_text("")

    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("RUN_", "INFISICAL_", "STUB_"))
    }
    env.update(
        PATH=f"{stub_dir}:{env.get('PATH', '')}",
        INFISICAL_PROJECT_ID="test-project",
        INFISICAL_TOKEN="test-token",
        INFISICAL_AGENT_CLIENT_ID="test-client-id",
        INFISICAL_AGENT_CLIENT_SECRET="test-client-secret",
        RUN_INFRA="false",
        RUN_ANSIBLE="true" if run_ansible else "false",
        RUN_PORTAINER="false",
        RUN_HOST_SYNC="true" if run_host_sync else "false",
        RUN_HEALTH="false",
        STUB_LOG=str(log),
        STUB_MISSING=" ".join(missing),
        STUB_PLACEHOLDER=" ".join(placeholder),
    )

    proc = subprocess.run(
        ["bash", ".github/scripts/stages/secret_validation.sh"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc, [line for line in log.read_text().splitlines() if line]


def test_ansible_run_validates_homarr_db_pass(stub_dir: Path) -> None:
    proc, lookups = _run(stub_dir, run_ansible=True)

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "/stacks/management:HOMARR_DB_PASS" in lookups
    assert "/stacks/management:HOMARR_SECRET_KEY" in lookups
    assert "/stacks/management:PORTAINER_ADMIN_PASSWORD" in lookups


def test_missing_homarr_db_pass_fails_preflight(stub_dir: Path) -> None:
    proc, _ = _run(stub_dir, run_ansible=True, missing=("/stacks/management:HOMARR_DB_PASS",))

    assert proc.returncode != 0
    assert "Missing required secret(s) in /stacks/management: HOMARR_DB_PASS" in proc.stderr


def test_placeholder_homarr_db_pass_fails_preflight(stub_dir: Path) -> None:
    proc, _ = _run(stub_dir, run_ansible=True, placeholder=("/stacks/management:HOMARR_DB_PASS",))

    assert proc.returncode != 0
    assert "HOMARR_DB_PASS contains a placeholder value" in proc.stderr


def test_host_sync_without_bootstrap_skips_management_secrets(stub_dir: Path) -> None:
    proc, lookups = _run(
        stub_dir,
        run_ansible=False,
        run_host_sync=True,
        missing=("/stacks/management:HOMARR_DB_PASS",),
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "/security:SSH_CA_PRIVATE_KEY" in lookups
    assert not [entry for entry in lookups if entry.startswith("/stacks/management:")]
    assert "/infrastructure:TAILSCALE_AUTH_KEY" not in lookups
