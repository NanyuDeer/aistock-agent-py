"""EVENT-D1-01：event manifest 必须可加载，且只声明真实 capability 枚举。

规范 §7.3 / §6.3：capabilities 的值必须是 `_CAPABILITY_SETTINGS` 里的枚举名，
否则 `resolve_capability` 静默返回 off（开关看似打开实则不生效）。
"""

from __future__ import annotations

import pytest

from aistock_agent.agents.manifest import load_all_manifests, load_manifest
from aistock_agent.agents.rollout import _CAPABILITY_SETTINGS


def test_event_manifest_loads_with_expected_identity() -> None:
    manifest = load_manifest("event")

    assert manifest.id == "event"
    assert manifest.owner == "徐思云"
    assert manifest.entry == "aistock_agent.agents.workers.event:run"
    assert manifest.status == "legacy"
    assert manifest.research_kernel == "none"


def test_event_capabilities_are_real_enums() -> None:
    """capability 名必须在 resolver 表里，否则开关永远 off。"""
    manifest = load_manifest("event")

    assert manifest.capabilities, "event 必须声明 capability，禁止 worker 级布尔"
    unknown = set(manifest.capabilities) - set(_CAPABILITY_SETTINGS)
    assert not unknown, f"未在 _CAPABILITY_SETTINGS 登记的 capability: {unknown}"


def test_event_rollout_mode_flag_maps_to_declared_capability() -> None:
    """rollout.mode_flag 必须与某个 capability 的 env 名一致（§7.3）。"""
    manifest = load_manifest("event")

    assert manifest.rollout is not None
    assert manifest.rollout.override_key == "event"
    assert manifest.rollout.mode_flag in set(manifest.capabilities.values())


def test_event_declares_report_artifact_contract() -> None:
    manifest = load_manifest("event")

    assert manifest.contracts.output == "ReportArtifact.v1"
    assert manifest.contracts.profile == "event"
    assert manifest.contracts.judgment_profile == "event"


def test_all_manifests_include_event() -> None:
    """CI 全量加载不应因 event manifest 缺失/非法而失败。"""
    manifests = load_all_manifests()

    assert "event" in manifests


@pytest.mark.parametrize(
    "bad_field",
    [{"tier": "1A"}, {"research_kernel": "t2"}],
)
def test_manifest_rejects_unknown_or_invalid_fields(bad_field: dict[str, object]) -> None:
    """extra=forbid 且 research_kernel 只接受 none/t1/a2/full。"""
    from pydantic import ValidationError

    from aistock_agent.agents.manifest import WorkerManifest

    base = {
        "id": "event",
        "owner": "徐思云",
        "entry": "aistock_agent.agents.workers.event:run",
        "status": "legacy",
        "triggers": [{"type": "manual"}],
        "contracts": {"output": "ReportArtifact.v1"},
        "capabilities": {"attribution": "ATTRIBUTION_MODE"},
    }
    base.update(bad_field)

    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(base)
