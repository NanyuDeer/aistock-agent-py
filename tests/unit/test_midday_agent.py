"""盘中报 worker 核心逻辑测试（MVP：quick_think + 晨报上下文 + midday 落库）。"""
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.agents.workers import midday as midday_agent
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope


@pytest.fixture
def base_state() -> AgentState:
    return {
        "messages": [],
        "session_id": "test_midday",
        "user_id": None,
        "favorites": [],
        "intent": "midday",
        "symbol": None,
        "tag_code": None,
        "analysis_reports": {},
        "report_date": "2026-08-24",
        "final_response": None,
    }


def _fake_report_dict() -> dict[str, object]:
    return {
        "display_report": {
            "summary": "上午指数分化，午后关注量能",
            "details": "沪深主要指数上午涨跌互现，" + ("数据" * 60),
            "stocks": [],
            "risks": ["量能不足"],
        },
        "podcast_brief": "上午盘面回顾示意。",
        "schema_version": "2.0",
    }


@pytest.mark.asyncio
async def test_run_persists_midday(base_state):
    # 缓存空 → 库读晨报上下文失败 → mock 掉（规范8：测试不依赖真实外部服务）
    agent_run_mock = AsyncMock(return_value=_fake_report_dict())
    persist_mock = AsyncMock(return_value=True)
    with (
        patch.object(midday_agent, "_invoke_agent", agent_run_mock),
        patch.object(midday_agent, "persist_midday_report", persist_mock),
        patch.object(
            midday_agent,
            "_resolve_morning_context",
            AsyncMock(return_value="今日晨报结论示例"),
        ),
    ):
        result = await midday_agent.run(base_state)
    assert "final_response" in result
    parsed = json.loads(result["final_response"])
    assert parsed["schema_version"] == "2.0"
    assert parsed["display_report"]["stocks"] == []
    assert result["analysis_reports"]["midday_generated"] is True
    assert result["analysis_reports"]["midday_persisted"] is True
    persist_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_degraded_does_not_persist(base_state):
    degraded = {
        "display_report": {"summary": "", "details": "x", "stocks": [], "risks": []},
        "podcast_brief": "",
        "schema_version": "1.0",
    }
    persist_mock = AsyncMock(return_value=False)
    with (
        patch.object(midday_agent, "_invoke_agent", AsyncMock(return_value=degraded)),
        patch.object(midday_agent, "persist_midday_report", persist_mock),
        patch.object(
            midday_agent,
            "_resolve_morning_context",
            AsyncMock(return_value="今日晨报结论示例"),
        ),
    ):
        result = await midday_agent.run(base_state)
    assert result["analysis_reports"]["midday_persisted"] is False
    persist_mock.assert_not_awaited()


# ── MIDDAY-01：契约影子归档 ───────────────────────────────────


def _shadow_report() -> dict[str, object]:
    report = _fake_report_dict()
    report["midday_judgment"] = {
        "confidence": "medium",
        "extra": {"key_drivers": ["量能回升"]},
        "lineage": {
            "judgment_id": "midday:2026-08-24",
            "parent_judgment_ids": ["morning:2026-08-24"],
            "parent_status": "ok",
            "relation": "carry_forward",
        },
    }
    return report


def _enable_shadow(monkeypatch) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "briefing_contract_mode", "shadow")


def test_attach_midday_judgment_uses_relation_selector(monkeypatch):
    """父存在时 worker 必须委托 select_relation(intent=carry_forward)，不自写 relation。"""
    from aistock_agent.research.relation_selector import RelationDecision

    calls: dict[str, object] = {}

    def fake_select_relation(**kwargs: object) -> RelationDecision:
        calls.update(kwargs)
        return RelationDecision(parent_status="ok", relation="verify", reason="test")

    monkeypatch.setattr(midday_agent, "select_relation", fake_select_relation)
    report = midday_agent._attach_midday_judgment(
        _fake_report_dict(),
        None,
        "2026-08-24",
        parent_judgment_ids=["morning:2026-08-24"],
        parent_status="ok",
    )

    assert calls["intent"] == "carry_forward"
    assert report["midday_judgment"]["lineage"]["relation"] == "verify"


@pytest.mark.asyncio
async def test_shadow_mode_off_skips_archive(base_state, monkeypatch):
    """capability off（默认）→ 不写影子档案，旧链输出不变。"""
    monkeypatch.setattr(settings, "briefing_contract_mode", "off")
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(midday_agent, "_invoke_agent", AsyncMock(return_value=_shadow_report())),
        patch.object(midday_agent, "persist_midday_report", AsyncMock(return_value=True)),
        patch.object(
            midday_agent, "_resolve_morning_context", AsyncMock(return_value="晨报结论")
        ),
        patch.object(midday_agent, "write_run_archive", writer),
    ):
        result = await midday_agent.run(base_state)

    writer.assert_not_called()
    assert json.loads(result["final_response"])["schema_version"] == "2.0"


@pytest.mark.asyncio
async def test_shadow_archives_briefing_envelope(base_state, monkeypatch):
    """shadow → 写统一影子信封，候选为 BriefingEnvelope(briefing_v1)。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(midday_agent, "_invoke_agent", AsyncMock(return_value=_shadow_report())),
        patch.object(midday_agent, "persist_midday_report", AsyncMock(return_value=True)),
        patch.object(
            midday_agent, "_resolve_morning_context", AsyncMock(return_value="晨报结论")
        ),
        patch.object(midday_agent, "write_run_archive", writer),
    ):
        result = await midday_agent.run(base_state)

    writer.assert_called_once()
    kwargs = writer.call_args.kwargs
    assert kwargs["profile"] == "midday"
    assert kwargs["report_date"] == "2026-08-24"
    assert kwargs["run_id"].startswith("midday:2026-08-24:")

    envelope = ShadowComparisonEnvelope.model_validate(kwargs["payload"])
    assert envelope.feature_id == "midday"
    assert envelope.slot == "mid"
    assert envelope.baseline.content_type == "json"
    assert envelope.candidate.content_type == "briefing_v1"
    assert envelope.candidate.status == "valid"
    assert envelope.candidate.content["briefing_id"] == "briefing_midday:2026-08-24"
    assert json.loads(result["final_response"])["schema_version"] == "2.0"


@pytest.mark.asyncio
async def test_shadow_marks_insufficient_for_degraded_report(base_state, monkeypatch):
    """降级报告没有可信结论 → 候选标 insufficient，content 留空。"""
    _enable_shadow(monkeypatch)
    degraded = {
        "display_report": {"summary": "", "details": "x", "stocks": [], "risks": []},
        "podcast_brief": "",
        "schema_version": "1.0",
    }
    writer = MagicMock(return_value=Path("a.json"))
    with (
        patch.object(midday_agent, "_invoke_agent", AsyncMock(return_value=degraded)),
        patch.object(midday_agent, "persist_midday_report", AsyncMock(return_value=False)),
        patch.object(
            midday_agent, "_resolve_morning_context", AsyncMock(return_value="晨报结论")
        ),
        patch.object(midday_agent, "write_run_archive", writer),
    ):
        await midday_agent.run(base_state)

    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.status == "insufficient"
    assert envelope.candidate.content is None
    assert envelope.evidence_count == 0


@pytest.mark.asyncio
async def test_shadow_writer_exception_does_not_break_run(base_state, monkeypatch):
    """归档异常只告警：午报照常返回、照常落库。"""
    _enable_shadow(monkeypatch)
    persist_mock = AsyncMock(return_value=True)
    with (
        patch.object(midday_agent, "_invoke_agent", AsyncMock(return_value=_shadow_report())),
        patch.object(midday_agent, "persist_midday_report", persist_mock),
        patch.object(
            midday_agent, "_resolve_morning_context", AsyncMock(return_value="晨报结论")
        ),
        patch.object(
            midday_agent, "write_run_archive", MagicMock(side_effect=RuntimeError("boom"))
        ),
    ):
        result = await midday_agent.run(base_state)

    assert result["analysis_reports"]["midday_persisted"] is True
    persist_mock.assert_awaited_once()
