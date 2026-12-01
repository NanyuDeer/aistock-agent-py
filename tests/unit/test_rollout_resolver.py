"""P0：capability resolver 的失败测试。"""

from aistock_agent.agents.manifest import WorkerManifest
from aistock_agent.agents.rollout import resolve_capability, resolve_worker_modes
from aistock_agent.config import Settings

MANIFEST = WorkerManifest.model_validate(
    {
        "id": "morning",
        "owner": "morning-team",
        "entry": "aistock_agent.agents.workers.morning:run",
        "status": "legacy",
        "triggers": [{"type": "cron", "job": "run_morning_job"}],
        "contracts": {"output": "BriefingEnvelope.v1"},
        "capabilities": {
            "briefing_contract": "BRIEFING_CONTRACT_MODE",
            "research_kernel": "RESEARCH_KERNEL_MODE",
        },
        "rollout": {
            "mode_flag": "BRIEFING_CONTRACT_MODE",
            "override_key": "morning",
        },
        "flags": {},
        "research_kernel": "t1",
    }
)


def _settings(**kwargs: object) -> Settings:
    return Settings(_env_file=None, **kwargs)


def test_default_is_off() -> None:
    assert resolve_capability(_settings(), "morning", "briefing_contract", MANIFEST) == "off"


def test_capability_mode_applies() -> None:
    s = _settings(briefing_contract_mode="shadow")
    assert resolve_capability(s, "morning", "briefing_contract", MANIFEST) == "shadow"


def test_global_kill_switch_wins() -> None:
    s = _settings(briefing_contract_mode="active", all_agent_rollout=False)
    assert resolve_capability(s, "morning", "briefing_contract", MANIFEST) == "off"


def test_string_override_applies_to_primary_capability() -> None:
    s = _settings(
        briefing_contract_mode="off",
        agent_overrides_json='{"morning": "active"}',
    )
    assert resolve_capability(s, "morning", "briefing_contract", MANIFEST) == "active"
    assert resolve_capability(s, "morning", "research_kernel", MANIFEST) == "off"


def test_dict_override_is_capability_specific() -> None:
    s = _settings(
        research_kernel_mode="shadow",
        agent_overrides_json='{"morning": {"research_kernel": "active"}}',
    )
    assert resolve_capability(s, "morning", "research_kernel", MANIFEST) == "active"
    assert resolve_capability(s, "morning", "briefing_contract", MANIFEST) == "off"


def test_unknown_capability_is_off() -> None:
    assert resolve_capability(_settings(), "morning", "unknown", MANIFEST) == "off"


def test_invalid_override_value_falls_back_off() -> None:
    s = _settings(agent_overrides_json='{"morning": "bogus"}')
    assert resolve_capability(s, "morning", "briefing_contract", MANIFEST) == "off"


def test_manifest_none_is_off() -> None:
    assert resolve_capability(_settings(briefing_contract_mode="active"), "x", "briefing_contract", None) == "off"


def test_resolve_worker_modes_returns_all_capabilities() -> None:
    s = _settings(briefing_contract_mode="shadow", research_kernel_mode="active")
    modes = resolve_worker_modes(s, MANIFEST)
    assert modes == {
        "briefing_contract": "shadow",
        "research_kernel": "active",
    }
