"""REVIEW-01：review worker manifest 登记。

manifest 是 worker 接入的唯一声明源（agents/manifest.py 的 P0 平台）。
本测试只做静态校验，不导入 worker 主链，确保登记齐备且与真实入口一致。
"""

import inspect

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.config import settings


def test_review_manifest_declares_required_fields() -> None:
    """review manifest 可解析、字段齐全、entry 指向真实协程入口。"""
    manifest = load_manifest("review")

    assert manifest.id == "review"
    assert manifest.owner
    assert manifest.status == "legacy"
    assert manifest.research_kernel == "full"
    assert manifest.contracts.output.startswith("MarketTraceResult")
    assert "research_kernel" in manifest.capabilities

    module_path, _, func_name = manifest.entry.partition(":")
    module = __import__(module_path, fromlist=[func_name])
    entry = getattr(module, func_name)
    assert inspect.iscoroutinefunction(entry)


def test_review_manifest_flags_exist_and_default_false() -> None:
    """manifest 声明的 flag 必须是真实 Settings 布尔字段，且默认关。"""
    manifest = load_manifest("review")

    assert manifest.flags["enabled"] == "review_on_demand_search"
    assert manifest.flags["shadow"] == "review_research_shadow"
    assert manifest.flags["shadow_full_report"] == "review_shadow_full_report"

    for field in manifest.flags.values():
        assert isinstance(getattr(settings, str(field)), bool)
        assert getattr(settings, str(field)) is False


def test_review_manifest_triggers_match_registered_jobs() -> None:
    """cron 触发名必须与 domain/jobs.py 的 review 注册入口一致。"""
    manifest = load_manifest("review")
    jobs = {
        trigger.job
        for trigger in manifest.triggers
        if trigger.type == "cron" and trigger.job
    }

    assert jobs == {"review_quick", "review_full"}
