"""Tests for .github/scripts/ansible/check_tag_scoping.py.

Covers the parts that need no Ansible install: reading ROLE_PHASE_MAP with
`ast`, the unmapped-role check and the evaluation of `--list-tasks`
listings. Validate Ansible runs the script itself against the playbook.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from ci_pipeline.context import ROLE_PHASE_MAP

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "ansible" / "check_tag_scoping.py"


@pytest.fixture(scope="module")
def check():
    spec = importlib.util.spec_from_file_location("check_tag_scoping", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Abridged `ansible-playbook --list-tasks --tags ...` output.
INCLUDE_LISTING = """\
playbook: ansible/playbooks/provision.yml

  play #3 (all): Provision clustered services\tTAGS: []
    tasks:
      Verify clustered nodes remain reachable\tTAGS: [always]
      Run runtime_sync role\tTAGS: [phase7_runtime_sync]
"""

IMPORT_LISTING = """\
playbook: ansible/playbooks/provision.yml

  play #3 (all): Provision clustered services\tTAGS: []
    tasks:
      Verify clustered nodes remain reachable\tTAGS: [always]
      runtime_sync : Validate runtime sync controller secrets\tTAGS: [phase7_runtime_sync]
      runtime_sync : Install runtime sync packages\tTAGS: [phase7_runtime_sync]
"""

SYNC_LISTING = """\
  play #3 (all): Provision clustered services\tTAGS: []
    tasks:
      Verify clustered nodes remain reachable\tTAGS: [always]
      glusterfs : Sync Authelia configuration to GlusterFS\tTAGS: [phase4_glusterfs, sync-configs]
      glusterfs : Sync Prometheus configuration to GlusterFS\tTAGS: [phase4_glusterfs, sync-configs]
"""


def test_map_read_with_ast_matches_package(check):
    assert check.load_role_phase_map() == ROLE_PHASE_MAP


def test_every_repo_role_is_mapped(check):
    assert check.unmapped_roles(ROLE_PHASE_MAP) == []


def test_unmapped_role_is_named(check, tmp_path):
    for name in ("system_user", "dummy"):
        (tmp_path / name / "tasks").mkdir(parents=True)
    role_map = {"ansible/roles/system_user/": "phase1_base"}
    assert check.unmapped_roles(role_map, roles_dir=tmp_path) == ["dummy"]


def test_roles_grouped_by_tag(check):
    grouped = check.roles_by_tag(ROLE_PHASE_MAP)
    assert grouped["phase1_base"] == ["system_user", "storage", "infisical_cli"]
    assert grouped["phase7_runtime_sync"] == ["runtime_sync"]


def test_malformed_map_key_rejected(check):
    with pytest.raises(ValueError):
        check.role_name("ansible/roles/storage")


def test_tag_reaching_only_the_include_stub_fails(check):
    listed = check.parse_listing(INCLUDE_LISTING)
    assert listed == []
    errors = check.check_phase_tag("phase7_runtime_sync", ["runtime_sync"], listed)
    assert errors == ["tag phase7_runtime_sync: no task listed for role(s) runtime_sync"]


def test_tag_reaching_role_tasks_passes(check):
    listed = check.parse_listing(IMPORT_LISTING)
    assert listed == [
        ("runtime_sync", "Validate runtime sync controller secrets"),
        ("runtime_sync", "Install runtime sync packages"),
    ]
    assert check.check_phase_tag("phase7_runtime_sync", ["runtime_sync"], listed) == []


def test_tag_listing_other_roles_fails(check):
    listed = [("runtime_sync", "x"), ("glusterfs", "y")]
    errors = check.check_phase_tag("phase7_runtime_sync", ["runtime_sync"], listed)
    assert errors == ["tag phase7_runtime_sync: lists tasks of role(s) not mapped to it: glusterfs"]


def test_sync_configs_listing_passes(check):
    assert check.check_sync_configs(check.parse_listing(SYNC_LISTING)) == []


def test_sync_configs_without_sync_tasks_fails(check):
    errors = check.check_sync_configs([])
    assert errors == ["tag sync-configs: missing task 'glusterfs : Sync Authelia configuration to GlusterFS'"]


def test_sync_configs_with_main_role_task_fails(check):
    listed = check.parse_listing(SYNC_LISTING) + [("glusterfs", "Install GlusterFS server")]
    errors = check.check_sync_configs(listed)
    assert errors == ["tag sync-configs: lists glusterfs main-role task 'glusterfs : Install GlusterFS server'"]
