"""Tests for deploy-path container pinning in ci_pipeline.containers."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ci_pipeline.containers import (
    container_from_profile,
    load_tool_versions,
    terraform_container,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCK_PATH = REPO_ROOT / ".github/ci/tool-versions.lock"
ORCHESTRATOR = REPO_ROOT / ".github/workflows/orchestrator.yml"
PYPROJECT = REPO_ROOT / "ci/pyproject.toml"

_EXACT_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


class FakeContainer:
    """Records the base image and exec calls; every builder returns self."""

    def __init__(self) -> None:
        self.base_image: str | None = None
        self.execs: list[list[str]] = []

    def from_(self, ref: str) -> "FakeContainer":
        self.base_image = ref
        return self

    def with_exec(self, args: list[str]) -> "FakeContainer":
        self.execs.append(list(args))
        return self


class FakeClient:
    def __init__(self) -> None:
        self.containers: list[FakeContainer] = []

    def container(self) -> FakeContainer:
        ctr = FakeContainer()
        self.containers.append(ctr)
        return ctr


def test_lock_pins_exact_terraform_version() -> None:
    versions = load_tool_versions(str(LOCK_PATH))
    assert _EXACT_SEMVER.fullmatch(versions.get("TERRAFORM_VERSION", "")), (
        "TERRAFORM_VERSION in tool-versions.lock must be an exact x.y.z pin"
    )


def test_terraform_profile_uses_pinned_image() -> None:
    client = FakeClient()
    ctr = container_from_profile(client, "terraform", lock_path=str(LOCK_PATH))

    expected = load_tool_versions(str(LOCK_PATH))["TERRAFORM_VERSION"]
    assert ctr.base_image == f"hashicorp/terraform:{expected}"


def test_terraform_container_refuses_floating_image() -> None:
    with pytest.raises(ValueError, match="TERRAFORM_VERSION must be pinned"):
        terraform_container(FakeClient())


def test_terraform_profile_fails_without_lock(tmp_path: Path) -> None:
    missing = tmp_path / "missing.lock"
    with pytest.raises(ValueError, match="TERRAFORM_VERSION must be pinned"):
        container_from_profile(FakeClient(), "terraform", lock_path=str(missing))


def test_no_deploy_image_uses_latest_tag() -> None:
    for profile in ("base", "network", "infisical", "terraform", "webhook"):
        client = FakeClient()
        container_from_profile(client, profile, lock_path=str(LOCK_PATH))
        for ctr in client.containers:
            assert ctr.base_image is not None
            assert not ctr.base_image.endswith(":latest"), (
                f"profile {profile!r} uses floating image {ctr.base_image}"
            )


def test_webhook_gomplate_download_fails_on_http_error() -> None:
    client = FakeClient()
    ctr = container_from_profile(client, "webhook", lock_path=str(LOCK_PATH))
    gomplate_steps = [" ".join(e) for e in ctr.execs if "gomplate" in " ".join(e)]
    assert gomplate_steps, "webhook profile must install gomplate"
    assert all("curl -fsSL" in step for step in gomplate_steps)


def test_orchestrator_pins_dagger_cli() -> None:
    workflow = ORCHESTRATOR.read_text()
    start = workflow.find("uses: dagger/dagger-for-github@")
    assert start != -1, "Install Dagger step not found in orchestrator.yml"
    next_step = workflow.find("\n      - name:", start)
    body = workflow[start : next_step if next_step != -1 else None]
    pin = re.search(r'^\s+version:\s*"?(?P<v>[^"\s]+)"?\s*$', body, re.M)
    assert pin, "dagger-for-github must set an explicit `version:`"
    assert _EXACT_SEMVER.fullmatch(pin["v"]), (
        f"Dagger CLI pin must be exact x.y.z, got {pin['v']!r}"
    )

    # The SDK must be bounded too, or a pip resolve could jump it past the CLI.
    assert re.search(r'"dagger-io>=[^,"]+,<[^"]+"', PYPROJECT.read_text()), (
        "dagger-io must have an upper bound in ci/pyproject.toml"
    )
