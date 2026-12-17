"""Pipeline wiring for the stacks-deploy-ref stage.

Covers the stack-deployment "Portainer Pipeline Stage Order" requirement:
stacks-deploy-ref runs after portainer-api-preflight and before
portainer-apply-debug, under RUN_PORTAINER_APPLY or RUN_HEALTH_REDEPLOY, and
a failure there stops every later Portainer stage. Every phase function is
replaced by a recorder, so no Dagger engine, container or network is used.
Order assertions look only at the Portainer layer, so they hold whatever
runs in the earlier layers.

Also checks the Dagger wiring of portainer.stacks_deploy_ref and that the
Terraform container no longer passes TF_VAR_stacks_sha.
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

import ci_pipeline.__main__ as pipeline_main
from ci_pipeline.phases import ansible, dns, infra, portainer, preflight

from .conftest import DUMMY_SHA

PORTAINER_LAYER = [
    "post_bootstrap_secret_check",
    "ansible_run[sync-configs]",
    "portainer_api_preflight",
    "stacks_deploy_ref",
    "portainer_apply_debug",
    "portainer_apply",
    "health_gated_redeploy",
]

TOGGLES = (
    "RUN_INFRA_APPLY",
    "RUN_ANSIBLE_BOOTSTRAP",
    "RUN_PORTAINER_APPLY",
    "RUN_HOST_SYNC",
    "RUN_CONFIG_SYNC",
    "RUN_HEALTH_REDEPLOY",
)


# ── Pipeline order ─────────────────────────────────────────────────────────


class _FakeFile:
    async def export(self, path: str) -> None:
        return None


class _FakeHost:
    def directory(self, *args, **kwargs) -> object:
        return object()


class _FakeClient:
    def host(self) -> _FakeHost:
        return _FakeHost()


class _FakeConnection:
    async def __aenter__(self) -> _FakeClient:
        return _FakeClient()

    async def __aexit__(self, *exc) -> bool:
        return False


# Values the pipeline unpacks or awaits; every other phase returns None.
_RETURNS = {
    "network_policy_sync": ('{"oci_ssh":{"enabled":false,"source_ranges":[]}}', ""),
    "inventory_handover": _FakeFile(),
}


def _run_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    calls: list[str],
    *,
    enabled: set[str],
    fail: str | None = None,
) -> None:
    """Run run_pipeline() with every phase recorded into `calls`."""

    def recorder(name: str):
        async def record(*args, **kwargs):
            calls.append(name)
            if name == fail:
                raise RuntimeError(f"{name} failed")
            return _RETURNS.get(name)

        return record

    for module in (preflight, dns, infra, portainer):
        for name, fn in list(vars(module).items()):
            if inspect.iscoroutinefunction(fn) and fn.__module__ == module.__name__:
                monkeypatch.setattr(module, name, recorder(name))

    def record_ansible(**kwargs) -> None:
        calls.append(f"ansible_run[{kwargs.get('ansible_tags', '')}]")

    def no_tailscale_proxy(client):
        raise RuntimeError("no tailscale proxy in tests")

    monkeypatch.setattr(ansible, "ansible_run", record_ansible)
    monkeypatch.setattr(pipeline_main.dagger, "Connection", lambda *a, **k: _FakeConnection())
    monkeypatch.setattr(pipeline_main, "TailscaleProxy", no_tailscale_proxy)

    monkeypatch.setenv("HAS_WORK", "true")
    for toggle in TOGGLES:
        monkeypatch.setenv(toggle, "true" if toggle in enabled else "false")
    monkeypatch.setenv("STACKS_SHA", DUMMY_SHA)
    monkeypatch.setenv("ANSIBLE_TAGS", "")
    monkeypatch.setenv("REASON", "test")

    asyncio.run(pipeline_main.run_pipeline())


def _portainer_layer(calls: list[str]) -> list[str]:
    return [c for c in calls if c in PORTAINER_LAYER]


def test_stacks_sha_bump_order(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _run_pipeline(
        monkeypatch,
        calls,
        enabled={"RUN_PORTAINER_APPLY", "RUN_HOST_SYNC", "RUN_CONFIG_SYNC", "RUN_HEALTH_REDEPLOY"},
    )

    assert _portainer_layer(calls) == PORTAINER_LAYER
    # The ref moves only after trust and after the hosts are on STACKS_SHA.
    deploy_ref = calls.index("stacks_deploy_ref")
    assert calls.index("stacks_sha_trust") < deploy_ref
    assert calls.index("ansible_run[phase7_runtime_sync]") < deploy_ref


def test_full_run_without_health_redeploy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _run_pipeline(
        monkeypatch,
        calls,
        enabled={"RUN_INFRA_APPLY", "RUN_ANSIBLE_BOOTSTRAP", "RUN_PORTAINER_APPLY"},
    )

    assert _portainer_layer(calls) == [
        "post_bootstrap_secret_check",
        "portainer_api_preflight",
        "stacks_deploy_ref",
        "portainer_apply_debug",
        "portainer_apply",
    ]


def test_health_redeploy_alone_still_advances_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _run_pipeline(monkeypatch, calls, enabled={"RUN_HEALTH_REDEPLOY"})

    assert _portainer_layer(calls) == [
        "portainer_api_preflight",
        "stacks_deploy_ref",
        "health_gated_redeploy",
    ]


def test_not_run_without_portainer_or_health(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    _run_pipeline(monkeypatch, calls, enabled={"RUN_HOST_SYNC"})

    assert "stacks_deploy_ref" not in calls


def test_failure_stops_every_later_portainer_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    with pytest.raises(RuntimeError, match="stacks_deploy_ref failed"):
        _run_pipeline(
            monkeypatch,
            calls,
            enabled={"RUN_PORTAINER_APPLY", "RUN_CONFIG_SYNC", "RUN_HEALTH_REDEPLOY"},
            fail="stacks_deploy_ref",
        )

    assert calls[-1] == "stacks_deploy_ref"
    for later in ("portainer_apply_debug", "portainer_apply", "health_gated_redeploy"):
        assert later not in calls


# ── Dagger wiring ──────────────────────────────────────────────────────────


class _RecordingContainer:
    def __init__(self, profile: str) -> None:
        self.profile = profile
        self.env: dict[str, str] = {}
        self.secrets: set[str] = set()
        self.execs: list[list[str]] = []
        self.workdir: str | None = None
        self.mounts: list[str] = []
        self.proxied = False

    def with_mounted_directory(self, path: str, directory: object) -> "_RecordingContainer":
        self.mounts.append(path)
        return self

    def with_workdir(self, path: str) -> "_RecordingContainer":
        self.workdir = path
        return self

    def with_env_variable(self, name: str, value: str) -> "_RecordingContainer":
        self.env[name] = value
        return self

    def with_secret_variable(self, name: str, secret: object) -> "_RecordingContainer":
        self.secrets.add(name)
        return self

    def with_exec(self, args: list[str]) -> "_RecordingContainer":
        self.execs.append(list(args))
        return self

    async def stdout(self) -> str:
        return "refs/heads/deploy is already at <sha>.\n"


class _SecretClient:
    def set_secret(self, name: str, value: str) -> object:
        return object()


class _FakeProxy:
    def bind(self, ctr: _RecordingContainer) -> _RecordingContainer:
        ctr.proxied = True
        return ctr


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> list[_RecordingContainer]:
    created: list[_RecordingContainer] = []

    def fake_profile(client, profile: str, *args, **kwargs) -> _RecordingContainer:
        ctr = _RecordingContainer(profile)
        created.append(ctr)
        return ctr

    monkeypatch.setattr(portainer, "container_from_profile", fake_profile)
    return created


def test_skips_without_stacks_sha(containers, capsys) -> None:
    asyncio.run(portainer.stacks_deploy_ref(_SecretClient(), source_dir=object(), stacks_sha=""))

    assert "stacks-deploy-ref: skipped (no stacks_sha)" in capsys.readouterr().out
    assert containers == []


def test_runs_script_in_infisical_container(
    containers, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("SHADOW_MODE", "true")
    monkeypatch.setenv("INFISICAL_TOKEN", "not-a-real-token")
    monkeypatch.setenv("INFISICAL_PROJECT_ID", "test-project")

    asyncio.run(
        portainer.stacks_deploy_ref(
            _SecretClient(), source_dir=object(), stacks_sha=DUMMY_SHA, proxy=_FakeProxy()
        )
    )

    (ctr,) = containers
    assert ctr.profile == "infisical"
    assert ctr.mounts == ["/work"] and ctr.workdir == "/work"
    assert ctr.env["SHADOW_MODE"] == "true"
    assert ctr.env["INFISICAL_PROJECT_ID"] == "test-project"
    assert "INFISICAL_TOKEN" in ctr.secrets and "INFISICAL_TOKEN" not in ctr.env
    assert ctr.proxied
    assert ctr.execs == [
        ["apk", "add", "--no-cache", "openssl"],
        ["bash", ".github/scripts/stacks/advance_stacks_deploy_ref.sh", DUMMY_SHA],
    ]
    assert "stacks-deploy-ref: refs/heads/deploy is already at" in capsys.readouterr().out


def test_terraform_container_pins_by_checkout_not_tf_var(containers) -> None:
    ctr = portainer._portainer_terraform_container(
        _SecretClient(), source_dir=object(), stacks_sha=DUMMY_SHA
    )

    assert ctr.env["STACKS_SHA"] == DUMMY_SHA
    assert "TF_VAR_stacks_sha" not in ctr.env
