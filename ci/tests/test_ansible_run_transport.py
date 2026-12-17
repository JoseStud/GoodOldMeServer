"""Tests for the SSH transport selection in the Ansible run stage.

Runs .github/scripts/stages/ansible_run.sh against stub `infisical`,
`tailscale`, `ssh-keygen`, `ansible-galaxy`, `ansible-playbook` and `sleep`
binaries, so no network, real secrets or hosts are touched. The stub
ansible-playbook keeps a copy of the inventory it was given.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

# Same shape as .github/scripts/tfc/render_inventory_from_tfc_outputs.sh output.
RENDERED_INVENTORY = """\
all:
  hosts:
    oci-node-1:
      ansible_host: "203.0.113.11"
      ansible_user: "ubuntu"
    oci-node-2:
      ansible_host: "203.0.113.12"
      ansible_user: "ubuntu"
    gcp-witness:
      ansible_host: "swarm-witness"
      ansible_user: "debian"
  children:
    oci_nodes:
      hosts:
        oci-node-1:
        oci-node-2:
    gcp_witness:
      hosts:
        gcp-witness:
"""

# Tailnet peers: workers enrolled by first-boot cloud-init are named app-worker-N.
PEERS = {
    "app-worker-1": "100.64.0.1",
    "app-worker-2": "100.64.0.2",
    "swarm-witness": "100.64.0.3",
}

STUB_INFISICAL = """\
#!/usr/bin/env bash
# `infisical run --path=X -- cmd...`: run cmd with a dummy secret for path X.
path=""
while [[ $# -gt 0 && "$1" != "--" ]]; do
  case "$1" in --path=*) path="${1#--path=}" ;; esac
  shift
done
shift
[[ "${path}" == "/security" ]] && export SSH_CA_PRIVATE_KEY="dummy-ca-key"
exec "$@"
"""

STUB_TAILSCALE = """\
#!/usr/bin/env bash
# `tailscale ip [-4] <peer>` answers from STUB_PEERS ("name=ip name=ip ...").
case "$1" in
  ip)
    shift
    [[ "${1:-}" == "-4" ]] && shift
    for entry in ${STUB_PEERS}; do
      if [[ "${entry%%=*}" == "$1" ]]; then
        echo "${entry#*=}"
        exit 0
      fi
    done
    echo "no such peer: $1" >&2
    exit 1 ;;
  *) exit 0 ;;
esac
"""

STUB_ANSIBLE_PLAYBOOK = """\
#!/usr/bin/env bash
while [[ $# -gt 0 ]]; do
  if [[ "$1" == "-i" ]]; then cp "$2" "${STUB_INVENTORY_COPY}"; fi
  shift
done
"""


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    """A checkout-shaped dir: real .github scripts plus a rendered inventory."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".github").symlink_to(REPO_ROOT / ".github")
    (work / "ansible").mkdir()
    (work / "ansible/requirements.yml").write_text("collections: []\n")
    (work / "inventory-ci.yml").write_text(RENDERED_INVENTORY)
    (tmp_path / "home").mkdir()

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in {
        "infisical": STUB_INFISICAL,
        "tailscale": STUB_TAILSCALE,
        "ansible-playbook": STUB_ANSIBLE_PLAYBOOK,
        "ansible-galaxy": "#!/bin/sh\nexit 0\n",
        "ssh-keygen": "#!/bin/sh\nexit 0\n",
        "sleep": "#!/bin/sh\nexit 0\n",
    }.items():
        stub = stubs / name
        stub.write_text(body)
        stub.chmod(0o755)
    return work


def _run(
    workdir: Path, peers: dict[str, str], **extra_env: str | None
) -> tuple[subprocess.CompletedProcess, Path]:
    tmp = workdir.parent
    copy = tmp / "inventory-used.yml"

    env = {
        k: v for k, v in os.environ.items()
        if k not in {
            "STACKS_SHA", "SHADOW_MODE", "ANSIBLE_TAGS",
            "RUN_INFRA_APPLY", "PREFER_TAILSCALE_SSH",
        }
    }
    env.update(
        PATH=f"{tmp / 'stubs'}:{env.get('PATH', '')}",
        HOME=str(tmp / "home"),
        INFISICAL_PROJECT_ID="test-project",
        INFISICAL_TOKEN="test-token",
        INVENTORY_FILE="inventory-ci.yml",
        SSH_CERT_PRINCIPALS="ubuntu,debian",
        TAILSCALE_PEER_WAIT_SECONDS="30",
        TAILSCALE_PEER_POLL_INTERVAL="15",
        STUB_PEERS=" ".join(f"{name}={ip}" for name, ip in peers.items()),
        STUB_INVENTORY_COPY=str(copy),
    )
    env.update({k: v for k, v in extra_env.items() if v is not None})

    proc = subprocess.run(
        ["bash", ".github/scripts/stages/ansible_run.sh"],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc, copy


def _ansible_hosts(inventory: str) -> dict[str, str]:
    return dict(re.findall(r'^    (\S+):\n      ansible_host: "([^"]+)"', inventory, re.M))


@pytest.mark.parametrize(
    ("run_infra_apply", "prefer_tailscale_ssh"),
    [
        (None, None),
        ("false", None),
        ("true", None),
        ("true", "false"),
        ("true", "true"),
    ],
    ids=["unset", "no-infra", "infra", "infra-prefer-false", "infra-prefer-true"],
)
def test_every_host_goes_over_tailscale(
    workdir: Path, run_infra_apply: str | None, prefer_tailscale_ssh: str | None
) -> None:
    proc, used = _run(
        workdir,
        PEERS,
        RUN_INFRA_APPLY=run_infra_apply,
        PREFER_TAILSCALE_SSH=prefer_tailscale_ssh,
    )

    assert proc.returncode == 0, proc.stderr
    assert _ansible_hosts(used.read_text()) == {
        "oci-node-1": "100.64.0.1",
        "oci-node-2": "100.64.0.2",
        "gcp-witness": "100.64.0.3",
    }
    assert "Resolved oci-node-1 -> 100.64.0.1" in proc.stdout


def test_legacy_oci_node_name_still_resolves(workdir: Path) -> None:
    peers = {**PEERS, "oci-node-2": "100.64.0.22"}
    del peers["app-worker-2"]

    proc, used = _run(workdir, peers, RUN_INFRA_APPLY="true")

    assert proc.returncode == 0, proc.stderr
    assert _ansible_hosts(used.read_text())["oci-node-2"] == "100.64.0.22"


def test_missing_peer_fails_without_public_ip_fallback(workdir: Path) -> None:
    peers = dict(PEERS)
    del peers["app-worker-2"]

    proc, used = _run(workdir, peers, RUN_INFRA_APPLY="true")

    assert proc.returncode != 0
    assert "Tailscale peer 'oci-node-2' not found" in proc.stderr
    assert "no public-IPv4 SSH fallback" in proc.stderr
    assert not used.exists(), "ansible-playbook must not run against public IPv4"
