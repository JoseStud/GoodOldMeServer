"""Stage layering and gating of ci_pipeline.__main__.run_pipeline.

dagger.Connection, the Tailscale proxy and every phase function are replaced
with recorders, so no container, network call or subprocess runs. The
assertions follow the ci-pipeline-orchestration "Stage Layering" and "Stage Run
Conditions" scenarios. Only the stages those scenarios name are compared, so a
stage added elsewhere does not change what these scenarios check.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any

import pytest

import ci_pipeline.__main__ as pipeline
from ci_pipeline.phases import ansible, dns, infra, portainer, preflight

DUMMY_SHA = "a" * 40
DISABLED_POLICY = '{"oci_ssh":{"enabled":false,"source_ranges":[]}}'

TOGGLES = (
    "HAS_WORK",
    "RUN_INFRA_APPLY",
    "RUN_ANSIBLE_BOOTSTRAP",
    "RUN_PORTAINER_APPLY",
    "RUN_HOST_SYNC",
    "RUN_CONFIG_SYNC",
    "RUN_HEALTH_REDEPLOY",
)

PREFLIGHTS = frozenset({"stacks-sha-trust", "secret-validation"})

# Stages named by the spec scenarios, in their spec spelling.
SPEC_STAGES = PREFLIGHTS | {
    "cloudflare-dns-sync",
    "ansible-bootstrap",
    "host-sync",
    "post-bootstrap-secret-check",
    "config-sync",
    "portainer-api-preflight",
    "portainer-apply-debug",
    "portainer-apply",
    "health-gated-redeploy",
}


@dataclass
class StageLog:
    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def names(self) -> list[str]:
        return [name for name, _ in self.events]

    def kwargs(self, name: str) -> list[dict[str, Any]]:
        return [kw for n, kw in self.events if n == name]

    def layers(self) -> list[Any]:
        """Spec-named stages in run order; the concurrent preflight pair is one layer."""
        order = [label for label in map(_label, self.events) if label in SPEC_STAGES]
        return [frozenset(order[:2]), *order[2:]]


def _label(event: tuple[str, dict[str, Any]]) -> str:
    name, kwargs = event
    if name == "ansible_run":
        return {
            "sync-configs": "config-sync",
            "phase7_runtime_sync": "host-sync",
        }.get(kwargs.get("ansible_tags", ""), "ansible-bootstrap")
    return name.replace("_", "-")


class _FakeFile:
    async def export(self, path: str) -> str:
        return path


class _FakeClient:
    def host(self) -> "_FakeClient":
        return self

    def directory(self, *args: Any, **kwargs: Any) -> object:
        return object()


class _FakeConnection:
    async def __aenter__(self) -> _FakeClient:
        return _FakeClient()

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest.fixture
def stage_log(monkeypatch: pytest.MonkeyPatch) -> StageLog:
    log = StageLog()

    def recorder(name: str, result: Any = None):
        async def stage(*args: Any, **kwargs: Any) -> Any:
            log.events.append((name, kwargs))
            return result

        return stage

    for module in (preflight, dns, infra, portainer):
        for name, fn in inspect.getmembers(module, inspect.iscoroutinefunction):
            if fn.__module__ != module.__name__:
                continue
            result = _FakeFile() if name == "inventory_handover" else None
            monkeypatch.setattr(module, name, recorder(name, result))

    def ansible_run(**kwargs: Any) -> None:
        log.events.append(("ansible_run", kwargs))

    monkeypatch.setattr(ansible, "ansible_run", ansible_run)
    monkeypatch.setattr(pipeline.dagger, "Connection", _FakeConnection)
    monkeypatch.setattr(pipeline, "TailscaleProxy", lambda client: object())
    return log


def _run(monkeypatch: pytest.MonkeyPatch, *, stacks_sha: str = DUMMY_SHA, **toggles: str) -> None:
    for var in TOGGLES:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("STACKS_SHA", stacks_sha)
    monkeypatch.setenv("ANSIBLE_TAGS", "")
    for var, value in toggles.items():
        monkeypatch.setenv(var, value)
    asyncio.run(pipeline.run_pipeline())


def test_full_run_push(monkeypatch: pytest.MonkeyPatch, stage_log: StageLog, capsys) -> None:
    _run(
        monkeypatch,
        HAS_WORK="true",
        RUN_INFRA_APPLY="true",
        RUN_ANSIBLE_BOOTSTRAP="true",
        RUN_PORTAINER_APPLY="true",
    )

    assert stage_log.layers() == [
        PREFLIGHTS,
        "cloudflare-dns-sync",
        "ansible-bootstrap",
        "post-bootstrap-secret-check",
        "portainer-api-preflight",
        "portainer-apply-debug",
        "portainer-apply",
    ]
    out = capsys.readouterr().out
    assert "pipeline: complete" in out
    assert "network-policy" not in out


def test_stacks_sha_bump(monkeypatch: pytest.MonkeyPatch, stage_log: StageLog, capsys) -> None:
    _run(
        monkeypatch,
        HAS_WORK="true",
        RUN_PORTAINER_APPLY="true",
        RUN_HOST_SYNC="true",
        RUN_CONFIG_SYNC="true",
        RUN_HEALTH_REDEPLOY="true",
    )

    assert stage_log.layers() == [
        PREFLIGHTS,
        "cloudflare-dns-sync",
        "host-sync",
        "post-bootstrap-secret-check",
        "config-sync",
        "portainer-api-preflight",
        "portainer-apply-debug",
        "portainer-apply",
        "health-gated-redeploy",
    ]
    out = capsys.readouterr().out
    assert "network-policy-sync" not in out
    assert "network-policy-revoke-ssh" not in out


def test_narrow_portainer_retry(monkeypatch: pytest.MonkeyPatch, stage_log: StageLog) -> None:
    _run(monkeypatch, HAS_WORK="true", RUN_PORTAINER_APPLY="true")

    assert stage_log.layers() == [
        PREFLIGHTS,
        "cloudflare-dns-sync",
        "post-bootstrap-secret-check",
        "portainer-api-preflight",
        "portainer-apply-debug",
        "portainer-apply",
    ]
    names = stage_log.names()
    assert "inventory_handover" not in names
    assert "ansible_run" not in names
    assert "health_gated_redeploy" not in names


@pytest.mark.parametrize(
    "toggles",
    [
        {"RUN_PORTAINER_APPLY": "true"},
        {"RUN_HEALTH_REDEPLOY": "true"},
        {"RUN_INFRA_APPLY": "true", "RUN_ANSIBLE_BOOTSTRAP": "true", "RUN_PORTAINER_APPLY": "true"},
        {"RUN_INFRA_APPLY": "true", "RUN_HEALTH_REDEPLOY": "true"},
    ],
    ids=["portainer", "health", "full-run", "infra-and-health"],
)
def test_preflight_always_gets_disabled_policy(
    monkeypatch: pytest.MonkeyPatch, stage_log: StageLog, toggles: dict[str, str]
) -> None:
    _run(monkeypatch, HAS_WORK="true", **toggles)

    calls = stage_log.kwargs("portainer_api_preflight")
    assert len(calls) == 1
    assert calls[0]["network_access_policy_json"] == DISABLED_POLICY


@pytest.mark.parametrize(
    "toggles",
    [
        {"RUN_INFRA_APPLY": "true"},
        {"RUN_ANSIBLE_BOOTSTRAP": "true"},
        {"RUN_INFRA_APPLY": "true", "RUN_ANSIBLE_BOOTSTRAP": "true"},
    ],
    ids=["infra", "bootstrap", "infra-and-bootstrap"],
)
def test_infra_or_bootstrap_starts_no_network_policy_stage(
    monkeypatch: pytest.MonkeyPatch, stage_log: StageLog, capsys, toggles: dict[str, str]
) -> None:
    _run(monkeypatch, HAS_WORK="true", **toggles)

    assert not [name for name in stage_log.names() if "network_policy" in name]
    assert "network-policy" not in capsys.readouterr().out


def test_network_policy_stages_removed() -> None:
    assert not hasattr(preflight, "network_policy_sync")
    assert not hasattr(preflight, "network_policy_revoke_ssh")


@pytest.mark.parametrize("value", [None, "", "false", "yes", "1"])
def test_has_work_not_true_runs_nothing(
    monkeypatch: pytest.MonkeyPatch, stage_log: StageLog, capsys, value: str | None
) -> None:
    for var in TOGGLES:
        monkeypatch.delenv(var, raising=False)
    if value is not None:
        monkeypatch.setenv("HAS_WORK", value)
    monkeypatch.setenv("RUN_PORTAINER_APPLY", "true")

    asyncio.run(pipeline.run_pipeline())

    assert stage_log.events == []
    assert "pipeline: no work to do (HAS_WORK=false)" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", True), ("TRUE", True), ("True", True), ("1", False), ("yes", False), ("", False)],
)
def test_toggle_parsing(monkeypatch: pytest.MonkeyPatch, value: str, expected: bool) -> None:
    monkeypatch.setenv("RUN_HOST_SYNC", value)
    assert pipeline._bool("RUN_HOST_SYNC") is expected


def test_toggle_unset_is_false(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUN_HOST_SYNC", raising=False)
    assert pipeline._bool("RUN_HOST_SYNC") is False


def test_skipped_preflight_logging(capsys) -> None:
    # Both stages return before touching the Dagger client when their gate is off.
    asyncio.run(preflight.stacks_sha_trust(None, stacks_sha="", source_dir=None))
    asyncio.run(
        preflight.secret_validation(
            None,
            run_infra=False,
            run_ansible=False,
            run_portainer=False,
            run_host_sync=False,
            run_health=False,
            source_dir=None,
        )
    )

    out = capsys.readouterr().out
    assert "stacks-sha-trust: skipped (no stacks_sha)" in out
    assert "secret-validation: skipped (no stages enabled)" in out
