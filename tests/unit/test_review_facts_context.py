"""P2 Task 2：review 研究上下文读取 L3 facts（默认关，逐字不变）。

纯函数测试：不触网、不调 LLM/DB；flag 关闭时研究内容与快照视图完全一致。
"""

from __future__ import annotations

import json
from datetime import datetime
from unittest.mock import patch

import pytest

from aistock_agent.agents.workers import review
from aistock_agent.config import settings
from aistock_agent.memory.facts import FactEntry
from aistock_agent.research.on_demand_search import as_of_date
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    DataReadiness,
    MarketTraceResult,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
)
from aistock_agent.utils.date import prev_trading_day

_CAPTURED_AT = datetime.fromisoformat("2026-07-17T15:30:00+08:00")
_PREV = prev_trading_day(as_of_date(_CAPTURED_AT)).isoformat()


def _snapshot() -> MarketTraceSnapshot:
    """最小可序列化快照：只验证 research_view 输出，不触发现象发现。"""
    return MarketTraceSnapshot(
        snapshot_id="snap-2026-07-17",
        trade_date="2026-07-17",
        captured_at=_CAPTURED_AT,
        a_share={},
        sources={},
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="no_phenomenon",
            primary=None,
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="complete",
                causal_evidence="ready",
            ),
            diagnostics=[],
        ),
    )


def _fact(
    fact_id: str,
    *,
    quality: str = "high",
    occurred_at: str = "2026-07-16T10:00:00+08:00",
    content: str = "央行宣布降准0.5个百分点",
) -> FactEntry:
    occurred = datetime.fromisoformat(occurred_at)
    return FactEntry(
        fact_id=fact_id,
        source_id="SEARCH_01_01",
        provider="search:tavily_finance_search",
        source_level="reporting",
        occurred_at=occurred,
        captured_at=occurred,
        quality=quality,  # type: ignore[arg-type]
        content=content,
    )


def test_format_facts_context_filters_quality_and_sorts() -> None:
    facts = [
        _fact("F1", quality="low", occurred_at="2026-07-16T12:00:00+08:00"),
        _fact("F2", quality="high", occurred_at="2026-07-15T10:00:00+08:00"),
        _fact("F3", quality="medium", occurred_at="2026-07-16T09:00:00+08:00"),
    ]

    block = review.format_facts_context(facts)
    lines = block.splitlines()

    assert len(lines) == 2
    assert lines[0].startswith(
        "- [medium] 2026-07-16T09:00:00+08:00 search:tavily_finance_search｜"
    )
    assert lines[1].startswith("- [high] 2026-07-15T10:00:00+08:00 search:tavily_finance_search｜")


def test_format_facts_context_caps_max_facts() -> None:
    facts = [
        _fact(f"F{index}", occurred_at=f"2026-07-{10 + index:02d}T10:00:00+08:00")
        for index in range(3)
    ]

    block = review.format_facts_context(facts, max_facts=2)

    assert len(block.splitlines()) == 2


def _trace_with_source(source_id: str) -> MarketTraceResult:
    """最小 trace：一个候选引用指定证据 id，用于跨期回查。"""
    return MarketTraceResult.model_construct(
        candidates=[
            CandidateExplanation.model_construct(
                id="c1",
                category="domestic_macro_policy",
                verdict="降准支撑银行",
                status="supported",
                supporting_evidence_ids=[source_id],
                counter_evidence_ids=[],
                chain=None,
            )
        ]
    )


def test_cross_period_fact_sources_fills_missing_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)
    fact = _fact("F1")
    with patch.object(review, "list_facts_by_source", return_value=[fact]) as lookup:
        out = review._cross_period_fact_sources(_trace_with_source("SEARCH_01_01"), _snapshot(), {})

    lookup.assert_called_once_with("SEARCH_01_01")
    assert out["SEARCH_01_01"].provider == fact.provider
    assert out["SEARCH_01_01"].content == fact.content


def test_cross_period_fact_sources_respects_pit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)
    future = _fact("F2", occurred_at="2026-07-18T10:00:00+08:00")
    with patch.object(review, "list_facts_by_source", return_value=[future]):
        out = review._cross_period_fact_sources(_trace_with_source("SEARCH_01_01"), _snapshot(), {})

    assert out == {}


def test_cross_period_fact_sources_flag_off_skips_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", False)
    with patch.object(review, "list_facts_by_source") as lookup:
        out = review._cross_period_fact_sources(_trace_with_source("SEARCH_01_01"), _snapshot(), {})

    assert out == {}
    lookup.assert_not_called()


def test_build_research_content_flag_off_is_byte_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", False)
    snapshot = _snapshot()
    expected = json.dumps(snapshot.research_view(), ensure_ascii=False, indent=2)

    assert review._build_research_content(snapshot, None) == expected
    assert review._build_research_content(snapshot, "自定义研究提示") == "自定义研究提示"


def test_build_research_content_injects_prev_day_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)
    snapshot = _snapshot()
    fact = _fact("F1")

    with patch.object(review, "list_facts", return_value=[fact]) as list_facts:
        content = review._build_research_content(snapshot, None)

    list_facts.assert_called_once_with(_PREV)
    assert f"[长期事实账本 {_PREV}]" in content
    assert (
        "- [high] 2026-07-16T10:00:00+08:00 search:tavily_finance_search｜央行宣布降准0.5个百分点"
    ) in content
    assert content.startswith(json.dumps(snapshot.research_view(), ensure_ascii=False, indent=2))


def test_build_research_content_list_facts_failure_returns_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "review_facts_context_enabled", True)
    snapshot = _snapshot()
    base = json.dumps(snapshot.research_view(), ensure_ascii=False, indent=2)

    with patch.object(review, "list_facts", side_effect=RuntimeError("ledger boom")):
        content = review._build_research_content(snapshot, None)

    assert content == base
