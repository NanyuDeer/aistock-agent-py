"""EVENING-ENVELOPE-01：evening adapter manifest 登记（1 档-A，契约/投影）。"""

import inspect

from aistock_agent.agents.manifest import load_manifest


def test_evening_manifest_declares_required_fields() -> None:
    manifest = load_manifest("evening")

    assert manifest.id == "evening"
    assert manifest.owner
    assert manifest.status == "legacy"
    assert manifest.research_kernel == "none"
    assert manifest.contracts.output.startswith("BriefingEnvelope")
    assert manifest.contracts.profile == "briefing_evening"
    assert manifest.contracts.judgment_profile == "evening"
    assert manifest.capabilities["briefing_contract"] == "BRIEFING_CONTRACT_MODE"
    assert manifest.rollout is not None
    assert manifest.rollout.override_key == "evening"
    assert manifest.rollout.mode_flag == "BRIEFING_CONTRACT_MODE"

    module_path, _, func_name = manifest.entry.partition(":")
    module = __import__(module_path, fromlist=[func_name])
    entry = getattr(module, func_name)
    assert inspect.iscoroutinefunction(entry)


def test_evening_manifest_triggers_match_real_callers() -> None:
    manifest = load_manifest("evening")

    cron_jobs = {
        trigger.job for trigger in manifest.triggers if trigger.type == "cron" and trigger.job
    }
    events = {
        trigger.event
        for trigger in manifest.triggers
        if trigger.type == "event" and trigger.event
    }
    manual = [trigger for trigger in manifest.triggers if trigger.type == "manual"]

    assert cron_jobs == {"_run_evening_chain_task"}
    assert events == {"broadcast"}
    assert manual


def test_evening_manifest_does_not_enable_research_kernel() -> None:
    """evening 是 review 的投影/契约适配，不得声明研究内核。"""
    manifest = load_manifest("evening")

    assert manifest.research_kernel == "none"
    assert "research_kernel" not in manifest.capabilities
    assert manifest.legacy is not None
    assert manifest.legacy.adapter == "legacy_evening_brief"
