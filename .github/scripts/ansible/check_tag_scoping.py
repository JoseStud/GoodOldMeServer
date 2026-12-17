#!/usr/bin/env python3
"""Check that every phase tag of provision.yml reaches its role tasks.

Hostless regression check for Validate Ansible. For each phase tag in
ROLE_PHASE_MAP (ci/src/ci_pipeline/context.py) and for `sync-configs`, it
runs `ansible-playbook --list-tasks --tags <tag>` against a localhost
inventory and fails when:

- a role mapped to the tag lists no task under it (for example, a tagged
  dynamic include without `apply` tags reaches no role task);
- the listing contains tasks of a role that is not mapped to the tag;
- the `sync-configs` listing lacks the glusterfs sync tasks or contains a
  glusterfs main-role task;
- a directory under ansible/roles/ has no ROLE_PHASE_MAP entry.

It contacts no host and reads no secret, and prints only tag, role and task
names. Standard library only: the map is read with `ast`, so the ci package
does not need to be installed.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
CONTEXT_PY = REPO_ROOT / "ci" / "src" / "ci_pipeline" / "context.py"
ROLES_DIR = REPO_ROOT / "ansible" / "roles"
PLAYBOOK = "ansible/playbooks/provision.yml"
DEFAULT_INVENTORY = "/tmp/ansible-syntax.ini"

ROLE_KEY_PREFIX = "ansible/roles/"
SYNC_TAG = "sync-configs"
SYNC_ROLE = "glusterfs"
SYNC_REQUIRED_TASK = "Sync Authelia configuration to GlusterFS"
SYNC_FORBIDDEN_TASK = "Install GlusterFS server"

# `--list-tasks` prints role tasks as "      <role> : <task>\tTAGS: [...]".
_LISTED_ROLE_TASK = re.compile(r"^\s+(?P<role>[\w.-]+) : (?P<task>.+?)\s+TAGS: \[.*\]\s*$")


def load_role_phase_map(context_py: Path = CONTEXT_PY) -> dict[str, str]:
    """Return ROLE_PHASE_MAP from context.py without importing it."""
    tree = ast.parse(context_py.read_text(encoding="utf-8"), filename=str(context_py))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign):
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "ROLE_PHASE_MAP" and value is not None:
            role_map = ast.literal_eval(value)
            if not isinstance(role_map, dict):
                raise ValueError(f"ROLE_PHASE_MAP in {context_py} is not a dict literal")
            return {str(k): str(v) for k, v in role_map.items()}
    raise ValueError(f"ROLE_PHASE_MAP not found in {context_py}")


def role_name(key: str) -> str:
    """Map an `ansible/roles/<name>/` key to `<name>`."""
    if not key.startswith(ROLE_KEY_PREFIX) or not key.endswith("/"):
        raise ValueError(f"ROLE_PHASE_MAP key {key!r} is not of the form ansible/roles/<name>/")
    name = key[len(ROLE_KEY_PREFIX):-1]
    if not name or "/" in name:
        raise ValueError(f"ROLE_PHASE_MAP key {key!r} is not of the form ansible/roles/<name>/")
    return name


def roles_by_tag(role_map: dict[str, str]) -> dict[str, list[str]]:
    """Group mapped role names by phase tag, in map order."""
    grouped: dict[str, list[str]] = {}
    for key, tag in role_map.items():
        grouped.setdefault(tag, []).append(role_name(key))
    return grouped


def unmapped_roles(role_map: dict[str, str], roles_dir: Path = ROLES_DIR) -> list[str]:
    """Return role directories that have no ROLE_PHASE_MAP entry."""
    mapped = {role_name(key) for key in role_map}
    return sorted(p.name for p in roles_dir.iterdir() if p.is_dir() and p.name not in mapped)


def parse_listing(text: str) -> list[tuple[str, str]]:
    """Return (role, task) pairs from `ansible-playbook --list-tasks` output."""
    pairs = []
    for line in text.splitlines():
        match = _LISTED_ROLE_TASK.match(line)
        if match:
            pairs.append((match.group("role"), match.group("task")))
    return pairs


def check_phase_tag(tag: str, expected_roles: list[str], listed: list[tuple[str, str]]) -> list[str]:
    """Errors for a phase tag: missing mapped roles and tasks of other roles."""
    listed_roles = {role for role, _ in listed}
    errors = []
    missing = [role for role in expected_roles if role not in listed_roles]
    if missing:
        errors.append(f"tag {tag}: no task listed for role(s) {', '.join(missing)}")
    extra = sorted(listed_roles - set(expected_roles))
    if extra:
        errors.append(f"tag {tag}: lists tasks of role(s) not mapped to it: {', '.join(extra)}")
    return errors


def check_sync_configs(listed: list[tuple[str, str]]) -> list[str]:
    """Errors for the sync-configs listing: sync tasks only, no main-role task."""
    errors = []
    if (SYNC_ROLE, SYNC_REQUIRED_TASK) not in listed:
        errors.append(f"tag {SYNC_TAG}: missing task '{SYNC_ROLE} : {SYNC_REQUIRED_TASK}'")
    if (SYNC_ROLE, SYNC_FORBIDDEN_TASK) in listed:
        errors.append(f"tag {SYNC_TAG}: lists glusterfs main-role task '{SYNC_ROLE} : {SYNC_FORBIDDEN_TASK}'")
    extra = sorted({role for role, _ in listed} - {SYNC_ROLE})
    if extra:
        errors.append(f"tag {SYNC_TAG}: lists tasks of role(s) other than {SYNC_ROLE}: {', '.join(extra)}")
    return errors


def list_tasks(tag: str, inventory: str, playbook: str) -> list[tuple[str, str]]:
    """Run `ansible-playbook --list-tasks --tags <tag>` and parse its listing."""
    env = dict(os.environ)
    env.setdefault("ANSIBLE_ROLES_PATH", str(ROLES_DIR))
    result = subprocess.run(
        ["ansible-playbook", "-i", inventory, "--list-tasks", "--tags", tag, playbook],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stderr)
        raise RuntimeError(f"ansible-playbook --list-tasks --tags {tag} exited with {result.returncode}")
    return parse_listing(result.stdout)


def summarize(listed: list[tuple[str, str]]) -> str:
    counts: dict[str, int] = {}
    for role, _ in listed:
        counts[role] = counts.get(role, 0) + 1
    return ", ".join(f"{role} ({count})" for role, count in counts.items()) or "no role tasks"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--inventory", default=DEFAULT_INVENTORY, help="localhost inventory (default: %(default)s)")
    parser.add_argument("--playbook", default=PLAYBOOK, help="playbook, relative to the repo root (default: %(default)s)")
    args = parser.parse_args(argv)

    role_map = load_role_phase_map()
    errors = [f"role {role}: no ansible/roles/{role}/ entry in ROLE_PHASE_MAP" for role in unmapped_roles(role_map)]

    for tag, roles in roles_by_tag(role_map).items():
        listed = list_tasks(tag, args.inventory, args.playbook)
        print(f"{tag}: {summarize(listed)}")
        errors.extend(check_phase_tag(tag, roles, listed))

    listed = list_tasks(SYNC_TAG, args.inventory, args.playbook)
    print(f"{SYNC_TAG}: {summarize(listed)}")
    for role, task in listed:
        print(f"  {role} : {task}")
    errors.extend(check_sync_configs(listed))

    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print("Phase tag scoping check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
