"""review 接线：① 异动闸门（assess_anomaly）② FACT 历史事实召回。

两个能力都由既有 flag 控制且默认关闭，关闭时必须逐字节保持改造前行为：
- ``review_anomaly_gate_enabled``：no_phenomenon 前先做异动三态判定，
  未分类异动要继续归因而不是短路成 not_applicable；
- ``review_facts_context_enabled``：研究上下文注入上一交易日 high/medium 质量 FACT。

测试复用 ``tests/integration/test_review_agent.py`` 的 mock 模式（fixture 快照 +
AsyncMock LLM + 缓存/归档打桩）。
"""

import copy
import json
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.domain.attribution.phenomenon_discovery import discover_market_phenomenon
from aistock_agent.memory.facts import FactEntry
from aistock_agent.utils.date import prev_trading_day
from tests.integration.test_review_agent import (
    _A_SHARE,
    _CAPTURED_AT,
    _SOURCES,
    SCHEDULER_STATE,
    TRACE_SNAPSHOT,
    VALID_TRACE_JSON,
)

# ============================================================================
# 异动闸门：构造「现象分类判 no_phenomenon、但确定性地动过」的快照
# ============================================================================


def _no_phenomenon_anomalous_snapshot():
    """指数单点 +1.6%（越过 anomaly 价格阈值 1.5），其余 0.5%、广度 0.5。

    - 现象规则：普涨不足 4 个指数达标、非全线 >=1.5、风格差 1.1pp < 2.0pp、
      涨跌停与板块都不极端 → status=no_phenomenon（11-05 事故同构：动了但桶不认识）；
    - 异动检测：max|return|=1.6 → price 异常、matched_phenomenon=False
      → gate=unclassified_anomaly。
    """
    a_share = copy.deepcopy(_A_SHARE)
    indexes = a_share["indexes"]
    assert isinstance(indexes, dict)
    for item in indexes.values():
        assert isinstance(item, dict)
        item["pct_chg"] = 0.5
    indexes["SH000300"]["pct_chg"] = 1.6
    a_share["breadth"] = {
        "advance_ratio": 0.5,
        "total_count": 5000,
        "decline_count": 2500,
    }
    a_share["turnover"] = {"change_pct": 5.0}
    a_share["limits"] = {
        "up_count": 10,
        "down_count": 8,
        "broken_count": 1,
        "highest_board": 2,
    }
    discovery = discover_market_phenomenon(a_share, _SOURCES, _CAPTURED_AT, [])
    assert discovery.status == "no_phenomenon"
    return TRACE_SNAPSHOT.model_copy(
        update={"a_share": a_share, "phenomenon_discovery": discovery}
    )


def _patch_review_run(mocker, snapshot):
    """复用集成测试的打桩方式：快照/归档/缓存全 mock，返回（llm, cache_set）。"""
    mocker.patch.object(review_module, "get_cached_review", new=AsyncMock(return_value=None))
    mocker.patch.object(
        review_module, "build_market_trace_snapshot", new=AsyncMock(return_value=snapshot)
    )
    mocker.patch.object(review_module, "archive_market_trace_snapshot")
    mocker.patch.object(review_module, "archive_review", return_value=True)
    cache_set = mocker.patch.object(
        review_module, "set_cached_review", new=AsyncMock(return_value=True)
    )
    llm = AsyncMock()
    llm.ainvoke.return_value = AIMessage(content=VALID_TRACE_JSON)
    mocker.patch.object(review_module, "get_deep_think", return_value=llm)
    return llm, cache_set


@pytest.mark.asyncio
async def test_gate_off_keeps_no_phenomenon_short_circuit(mocker, monkeypatch):
    """flag 关闭：即使当日确有异动，no_phenomenon 仍短路且不调模型。"""
    monkeypatch.setattr(settings, "review_anomaly_gate_enabled", False)
    snapshot = _no_phenomenon_anomalous_snapshot()
    llm, cache_set = _patch_review_run(mocker, snapshot)

    result = await review_module.run(SCHEDULER_STATE)

    assert "行情完整，未发现显著市场现象" in result["final_response"]
    llm.ainvoke.assert_not_awaited()
    artifact = cache_set.await_args.args[1]
    assert artifact["trace"]["attribution_status"] == "not_applicable"
    assert artifact["trace"]["unresolved_questions"] == ["未检测到明确的市场主导现象"]


@pytest.mark.asyncio
async def test_gate_on_unclassified_anomaly_continues_attribution_with_diagnostics(
    mocker, monkeypatch
):
    """flag 开启 + 未分类异动：不短路，模型可见异动诊断，未解问题带确定性标注。"""
    monkeypatch.setattr(settings, "review_anomaly_gate_enabled", True)
    snapshot = _no_phenomenon_anomalous_snapshot()
    llm, cache_set = _patch_review_run(mocker, snapshot)

    await review_module.run(SCHEDULER_STATE)

    llm.ainvoke.assert_awaited()
    messages = llm.ainvoke.await_args.args[0]
    prompt_text = "\n".join(
        message.content for message in messages if isinstance(message.content, str)
    )
    assert "未分类异动" in prompt_text
    assert "price" in prompt_text

    artifact = cache_set.await_args.args[1]
    questions = artifact["trace"]["unresolved_questions"]
    assert any(question.startswith("未分类异动") for question in questions)
    assert any("price" in question for question in questions)


# ============================================================================
# FACT 历史事实召回：研究上下文注入
# ============================================================================


def _fact(
    fact_id: str,
    *,
    quality: str,
    captured_at: datetime,
    content: str,
) -> FactEntry:
    return FactEntry(
        fact_id=fact_id,
        source_id=f"SOURCE_{fact_id}",
        provider="cls",
        source_level="reporting",
        occurred_at=captured_at,
        captured_at=captured_at,
        quality=quality,  # type: ignore[arg-type]
        content=content,
    )


def _capture_research_content(monkeypatch) -> dict[str, object]:
    """打桩 run_research_loop，捕获研究阶段 human_content。"""
    from aistock_agent.research.on_demand_search import EvidenceLedger

    captured: dict[str, object] = {}

    async def fake_loop(llm, *, human_content, as_of, **kwargs):  # noqa: ARG001
        captured["content"] = human_content
        return "", EvidenceLedger(as_of)

    monkeypatch.setattr(review_module, "run_research_loop", fake_loop)
    return captured


@pytest.mark.asyncio
async def test_fact_recall_off_injects_nothing(monkeypatch):
    """flag 关闭：上下文逐字节保持 research_view，且不读 FACT 账本。"""
    monkeypatch.setattr(settings, "review_facts_context_enabled", False)

    def boom(_date: str) -> list[FactEntry]:
        raise AssertionError("flag 关闭时不得读取 FACT 账本")

    monkeypatch.setattr(review_module, "list_facts", boom)
    captured = _capture_research_content(monkeypatch)

    await review_module._run_review_research(object(), TRACE_SNAPSHOT)

    expected = json.dumps(TRACE_SNAPSHOT.research_view(), ensure_ascii=False, indent=2)
    assert captured["content"] == expected


@pytest.mark.asyncio
async def test_fact_recall_on_injects_high_medium_facts(monkeypatch):
    """flag 开启：注入上一交易日 high/medium 质量 FACT，丢弃 low。

    PIT 上界由「只读上一交易日账本文件」保证（``list_facts(prev)``）；本测试的
    FUTURE 项只是同一文件内的伪造记录，生产不按 ``captured_at`` 二次过滤。
    """
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)
    prev_date = prev_trading_day(date(2026, 7, 17)).isoformat()
    called: dict[str, str] = {}

    def fake_list_facts(fact_date: str) -> list[FactEntry]:
        called["date"] = fact_date
        return [
            _fact(
                "HIGH",
                quality="high",
                captured_at=datetime(2026, 7, 16, 10, 0, tzinfo=UTC),
                content="央行公开市场净投放 2000 亿元",
            ),
            _fact(
                "MED",
                quality="medium",
                captured_at=datetime(2026, 7, 16, 11, 0, tzinfo=UTC),
                content="半导体板块午后走强",
            ),
            _fact(
                "LOW",
                quality="low",
                captured_at=datetime(2026, 7, 16, 12, 0, tzinfo=UTC),
                content="低质量传闻不应注入",
            ),
            _fact(
                "FUTURE",
                quality="high",
                captured_at=datetime(2026, 7, 17, 23, 0, tzinfo=UTC),
                content="晚于 as_of 的事实不应注入",
            ),
        ]

    monkeypatch.setattr(review_module, "list_facts", fake_list_facts)
    captured = _capture_research_content(monkeypatch)

    await review_module._run_review_research(object(), TRACE_SNAPSHOT)

    assert called["date"] == prev_date
    content = captured["content"]
    assert isinstance(content, str)
    assert "长期事实账本" in content
    assert "央行公开市场净投放 2000 亿元" in content
    assert "半导体板块午后走强" in content
    assert "低质量传闻不应注入" not in content


@pytest.mark.asyncio
async def test_fact_recall_error_degrades_to_zero_injection(monkeypatch):
    """读账本异常：降级为零注入，绝不阻断研究阶段。"""
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)

    def boom(_date: str) -> list[FactEntry]:
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(review_module, "list_facts", boom)
    captured = _capture_research_content(monkeypatch)

    await review_module._run_review_research(object(), TRACE_SNAPSHOT)

    expected = json.dumps(TRACE_SNAPSHOT.research_view(), ensure_ascii=False, indent=2)
    assert captured["content"] == expected
