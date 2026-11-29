"""C9：SourceRecord.quality 确定性标注测试。

覆盖：
1. ``SourceRecord`` 加性 quality 字段（默认 None、合法值校验、旧 JSON 兼容）；
2. 快照内来源按「权威性 + captured_at 距 snapshot.captured_at 新鲜度」标注；
3. A2 检索证据登记表 ``to_source_records()`` 同步携带 quality；
4. 阈值读 config，可显式覆盖；标注幂等。
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from aistock_agent.config import settings
from aistock_agent.domain.attribution.market_trace_snapshot import annotate_source_quality
from aistock_agent.memory.facts import derive_quality
from aistock_agent.research.on_demand_search import EvidenceLedger, SearchItem
from aistock_agent.schemas.market_trace import (
    DataReadiness,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
    SourceRecord,
)

_AS_OF = datetime(2026, 7, 17, 15, 30, tzinfo=UTC)


def _source(
    source_id: str,
    source_level: str,
    *,
    captured_at: datetime,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        kind="market_fact" if source_level == "market_data" else "event_evidence",
        provider="test",
        title=source_id,
        content="content",
        url=None,
        occurred_at=captured_at,
        captured_at=captured_at,
        source_level=source_level,  # type: ignore[arg-type]
    )


def _snapshot(sources: dict[str, SourceRecord]) -> MarketTraceSnapshot:
    return MarketTraceSnapshot(
        snapshot_id="trace-test",
        trade_date="2026-07-17",
        captured_at=_AS_OF,
        a_share={},
        sources=sources,
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="no_phenomenon",
            primary=None,
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="missing",
                causal_evidence="not_ready",
            ),
            diagnostics=[],
        ),
    )


# ============================================================================
# 1. SourceRecord 字段契约
# ============================================================================


def test_source_record_quality_defaults_none():
    assert _source("INDEX_1", "market_data", captured_at=_AS_OF).quality is None


def test_source_record_quality_accepts_known_values():
    source = SourceRecord.model_validate(
        {
            "source_id": "INDEX_1",
            "kind": "market_fact",
            "provider": "test",
            "title": "上证指数",
            "content": "close=3200",
            "url": None,
            "occurred_at": _AS_OF,
            "captured_at": _AS_OF,
            "source_level": "market_data",
            "quality": "high",
        }
    )
    assert source.quality == "high"


def test_source_record_quality_rejects_unknown_value():
    with pytest.raises(ValidationError):
        SourceRecord.model_validate(
            {
                "source_id": "INDEX_1",
                "kind": "market_fact",
                "provider": "test",
                "title": "上证指数",
                "content": "close=3200",
                "url": None,
                "occurred_at": _AS_OF,
                "captured_at": _AS_OF,
                "source_level": "market_data",
                "quality": "very-high",
            }
        )


def test_old_source_json_without_quality_is_compatible():
    """旧缓存/旧 facts 缺 quality 时按 None 读入（加性字段，不破坏回放）。"""
    old = {
        "source_id": "INDEX_1",
        "kind": "market_fact",
        "provider": "tushare:index_daily",
        "title": "上证指数",
        "content": "close=3200",
        "url": None,
        "occurred_at": "2026-07-17T07:00:00+00:00",
        "captured_at": "2026-07-17T15:00:00+00:00",
        "source_level": "market_data",
    }

    assert SourceRecord.model_validate(old).quality is None


# ============================================================================
# 2. 快照来源标注矩阵
# ============================================================================


def test_annotate_source_quality_matrix():
    snapshot = _snapshot(
        {
            "INDEX_1": _source("INDEX_1", "market_data", captured_at=_AS_OF),
            "NEWS_1": _source(
                "NEWS_1", "reporting", captured_at=_AS_OF - timedelta(hours=48)
            ),
            "NEWS_2": _source(
                "NEWS_2", "reporting", captured_at=_AS_OF - timedelta(hours=100)
            ),
            "PRIMARY_1": _source(
                "PRIMARY_1", "primary", captured_at=_AS_OF - timedelta(hours=48)
            ),
        }
    )

    annotate_source_quality(snapshot)

    assert snapshot.sources["INDEX_1"].quality == "high"
    assert snapshot.sources["NEWS_1"].quality == "medium"
    assert snapshot.sources["NEWS_2"].quality == "low"
    assert snapshot.sources["PRIMARY_1"].quality == "medium"


def test_annotate_source_quality_is_idempotent():
    snapshot = _snapshot(
        {"NEWS_1": _source("NEWS_1", "reporting", captured_at=_AS_OF - timedelta(hours=48))}
    )

    annotate_source_quality(snapshot)
    first = snapshot.sources["NEWS_1"].quality
    annotate_source_quality(snapshot)

    assert snapshot.sources["NEWS_1"].quality == first == "medium"


def test_annotate_source_quality_uses_config_thresholds(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "fact_quality_fresh_hours", 1)
    monkeypatch.setattr(settings, "fact_quality_stale_hours", 2)
    snapshot = _snapshot(
        {
            "INDEX_1": _source(
                "INDEX_1", "market_data", captured_at=_AS_OF - timedelta(hours=3)
            )
        }
    )

    annotate_source_quality(snapshot)

    assert snapshot.sources["INDEX_1"].quality == "low"


def test_annotate_source_quality_allows_explicit_thresholds():
    snapshot = _snapshot(
        {
            "INDEX_1": _source(
                "INDEX_1", "market_data", captured_at=_AS_OF - timedelta(hours=3)
            )
        }
    )

    annotate_source_quality(snapshot, fresh_hours=12, stale_hours=24)

    assert snapshot.sources["INDEX_1"].quality == "high"


# ============================================================================
# 3. A2 检索证据登记表同步带 quality
# ============================================================================


def _ledger(*, searched_at: datetime = _AS_OF) -> EvidenceLedger:
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="央行降准",
        tool="tavily_finance_search",
        items=[
            SearchItem(
                title="央行宣布降准0.5pct",
                content="正文",
                url="https://example.com/a",
                published_at=datetime(2026, 7, 17, 6, 0, tzinfo=UTC),
            )
        ],
        searched_at=searched_at,
    )
    return ledger


def test_search_source_records_carry_quality():
    record = _ledger().to_source_records()["SEARCH_01_01"]

    assert record.quality == "medium"  # type: ignore[attr-defined]
    assert record.quality == derive_quality(  # type: ignore[attr-defined]
        "reporting",
        captured_at=_AS_OF,
        as_of=_AS_OF,
        fresh_hours=settings.fact_quality_fresh_hours,
        stale_hours=settings.fact_quality_stale_hours,
    )


def test_search_source_record_quality_marks_expired_capture():
    """采集时间距 as_of 超过 stale 阈值 → low（与 FACT 账本同一推导）。"""
    record = _ledger(searched_at=_AS_OF - timedelta(hours=100)).to_source_records()[
        "SEARCH_01_01"
    ]

    assert record.quality == "low"  # type: ignore[attr-defined]
