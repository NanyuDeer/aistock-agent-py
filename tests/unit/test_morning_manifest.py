"""MORNING-T1-01：morning worker manifest 登记。

manifest 是 worker 接入的唯一声明源（agents/manifest.py 的 P0 平台）。
本测试只做静态校验，不导入 worker 主链，确保登记齐备且与真实入口一致。
"""

import inspect

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.config import settings


def test_morning_manifest_declares_required_fields() -> None:
    """morning manifest 可解析、字段齐全、entry 指向真实协程入口。"""
    manifest = load_manifest("morning")

    assert manifest.id == "morning"
    assert manifest.owner
    assert manifest.status == "legacy"
    assert manifest.research_kernel == "t1"
    assert manifest.contracts.output.startswith("BriefingEnvelope")
    assert manifest.contracts.judgment_profile == "morning"
    assert "research_kernel" in manifest.capabilities

    module_path, _, func_name = manifest.entry.partition(":")
    module = __import__(module_path, fromlist=[func_name])
    entry = getattr(module, func_name)
    assert inspect.iscoroutinefunction(entry)


def test_morning_manifest_flags_exist_and_default_false() -> None:
    """manifest 声明的两个影子 flag 必须是真实 Settings 布尔字段，且默认关。"""
    manifest = load_manifest("morning")

    assert manifest.flags["shadow"] == "morning_judgment_shadow"
    assert manifest.flags["research_shadow"] == "morning_t1_shadow"

    for field in manifest.flags.values():
        assert isinstance(getattr(settings, str(field)), bool)
        assert getattr(settings, str(field)) is False


def test_morning_manifest_triggers_match_registered_jobs() -> None:
    """cron 触发名必须与 domain/jobs.py 的 morning 注册入口一致。"""
    manifest = load_manifest("morning")
    jobs = {
        trigger.job
        for trigger in manifest.triggers
        if trigger.type == "cron" and trigger.job
    }

    assert jobs == {"morning_briefing"}
