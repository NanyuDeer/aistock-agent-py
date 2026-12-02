"""T09：iterate 0 档 manifest 登记（只登记，不改研究内核/行为）。"""

import inspect

from aistock_agent.agents.manifest import load_manifest


def test_iterate_manifest_declares_zero_tier_fields() -> None:
    manifest = load_manifest("iterate")

    assert manifest.id == "iterate"
    assert manifest.owner
    assert manifest.status == "legacy"
    assert manifest.research_kernel == "none"
    assert manifest.contracts.output.startswith("IterateReport")
    assert manifest.contracts.profile == "iterate"
    # 0 档只登记：不声明 rollout/capability 灰度开关
    assert manifest.rollout is None
    assert manifest.flags == {}

    module_path, _, func_name = manifest.entry.partition(":")
    module = __import__(module_path, fromlist=[func_name])
    entry = getattr(module, func_name)
    assert inspect.iscoroutinefunction(entry)


def test_iterate_manifest_triggers_match_registered_jobs() -> None:
    manifest = load_manifest("iterate")

    cron_jobs = {
        trigger.job
        for trigger in manifest.triggers
        if trigger.type == "cron" and trigger.job
    }
    manual = [trigger for trigger in manifest.triggers if trigger.type == "manual"]

    assert cron_jobs == {"iterate_daily"}
    assert manual
