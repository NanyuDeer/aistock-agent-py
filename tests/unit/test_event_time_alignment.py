"""证据入池前的时间准入：盘后消息不得解释盘中走势（S12/M5 → S13/F2）。

纯函数契约 ``filter_sources_by_time``：

- ``event_evidence`` 用**首次公开时间**（``published_at``）判断市场是否已知；
  缺 ``published_at`` 一律排除，不用 ``occurred_at`` / ``captured_at`` 顶替；
- ``market_fact`` 等非事件证据维持原有语义（``occurred_at`` 是数据时点）；
- 每条被排除的证据都必须留下人类可读原因，不做静默丢弃。

``captured_at`` 只回答「该证据有没有进本次冻结快照」，不参与「市场是否已知」，
所以收盘后抓取当日盘中已公开的消息仍应保留。
"""

from __future__ import annotations

from datetime import UTC, datetime

from aistock_agent.domain.attribution.market_trace_snapshot import filter_sources_by_time
from aistock_agent.schemas.market_trace import SourceRecord

CAPTURED = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)  # 15:30 CST（快照落地）
CLOSE = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)  # 15:00 CST（当日收盘 = 行情启动兜底）
INTRADAY = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)  # 10:00 CST
AFTER_CLOSE = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)  # 20:00 CST


def _src(
    sid: str,
    occurred_at: datetime | None,
    *,
    published_at: datetime | None = None,
    captured_at: datetime = CAPTURED,
    kind: str = "event_evidence",
) -> SourceRecord:
    return SourceRecord(
        source_id=sid,
        kind=kind,  # type: ignore[arg-type]
        provider="test",
        title=sid,
        content="",
        url="https://example.com/e",
        occurred_at=occurred_at,
        captured_at=captured_at,
        published_at=published_at,
        source_level="reporting" if kind == "event_evidence" else "market_data",
    )


def _filter(*records: SourceRecord) -> tuple[dict[str, SourceRecord], list[str]]:
    return filter_sources_by_time(
        {record.source_id: record for record in records},
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )


# ---------------- event_evidence：按首次公开时间判 ----------------


def test_intraday_published_event_is_kept() -> None:
    """盘中（10:00 CST）公开、盘中抓到：保留，无 note。"""
    kept, notes = _filter(_src("E1", INTRADAY, published_at=INTRADAY))

    assert set(kept) == {"E1"}
    assert notes == []


def test_after_close_published_event_is_dropped_and_reported() -> None:
    """收盘后（20:00 CST）才公开：不得作为当日归因证据，且必须留 note。"""
    kept, notes = _filter(_src("E2", AFTER_CLOSE, published_at=AFTER_CLOSE))

    assert "E2" not in kept
    assert any("E2" in note for note in notes)
    assert any("晚于行情启动" in note for note in notes)


def test_published_before_close_but_captured_after_close_is_kept() -> None:
    """早发布（10:00）、晚抓取（15:30，晚于收盘但早于快照时刻）：保留。

    公开时间决定市场是否已知；抓取时间只证明该数据进了冻结快照。
    """
    kept, notes = _filter(_src("E3", INTRADAY, published_at=INTRADAY, captured_at=CAPTURED))

    assert set(kept) == {"E3"}
    assert notes == []


def test_late_published_beats_early_occurred_at() -> None:
    """occurred_at 早于行情启动，但 published_at 晚于行情启动：必须排除。"""
    kept, notes = _filter(_src("E4", INTRADAY, published_at=AFTER_CLOSE))

    assert "E4" not in kept
    assert any("首次公开时间晚于行情启动" in note for note in notes)


def test_missing_published_at_is_dropped_even_if_occurred_at_is_early() -> None:
    """缺 published_at：即使 occurred_at 早于行情启动也排除（occurred_at 可能是抓取时间）。"""
    kept, notes = _filter(_src("E5", INTRADAY, published_at=None))

    assert "E5" not in kept
    assert any("缺首次公开时间" in note for note in notes)


def test_missing_published_at_without_occurred_at_is_dropped() -> None:
    kept, notes = _filter(_src("E6", None, published_at=None))

    assert "E6" not in kept
    assert any("首次公开时间" in note for note in notes)


def test_captured_after_snapshot_is_dropped() -> None:
    """抓取时间晚于快照：该数据没进本次快照，必须排除。"""
    kept, notes = _filter(
        _src(
            "E7",
            INTRADAY,
            published_at=INTRADAY,
            captured_at=datetime(2026, 12, 4, 8, 0, tzinfo=UTC),
        )
    )

    assert "E7" not in kept
    assert any("抓取时间晚于快照" in note for note in notes)


# ---------------- 非事件证据：语义不变 ----------------


def test_market_fact_uses_occurred_at_as_before() -> None:
    """market_fact 不看 published_at：occurred_at 是数据时点，早于收盘即保留。"""
    kept, notes = _filter(_src("F1", INTRADAY, published_at=None, kind="market_fact"))

    assert set(kept) == {"F1"}
    assert notes == []


def test_market_fact_after_market_start_is_dropped_as_before() -> None:
    kept, notes = _filter(_src("F2", AFTER_CLOSE, kind="market_fact"))

    assert "F2" not in kept
    assert any("发生于行情启动之后" in note for note in notes)


def test_market_fact_with_published_at_still_uses_occurred_at() -> None:
    """即使 market_fact 带了 published_at，也仍走 occurred_at 口径（不改旧语义）。"""
    kept, _ = _filter(_src("F3", INTRADAY, published_at=AFTER_CLOSE, kind="market_fact"))

    assert set(kept) == {"F3"}


# ---------------- 纯函数性质 ----------------


def test_filter_is_idempotent_and_order_independent() -> None:
    """同一输入调两次结果一致；dict 插入顺序不影响保留集合与 note 集合。"""
    sources = {
        "E1": _src("E1", INTRADAY, published_at=AFTER_CLOSE),
        "E2": _src("E2", INTRADAY, published_at=INTRADAY),
        "E3": _src("E3", None, published_at=None),
        "F1": _src("F1", INTRADAY, kind="market_fact"),
    }

    kept_first, notes_first = filter_sources_by_time(
        dict(sources), market_start=CLOSE, snapshot_captured_at=CAPTURED
    )
    kept_second, notes_second = filter_sources_by_time(
        dict(sources), market_start=CLOSE, snapshot_captured_at=CAPTURED
    )
    assert set(kept_first) == set(kept_second) == {"E2", "F1"}
    assert notes_first == notes_second

    kept_reversed, notes_reversed = filter_sources_by_time(
        dict(reversed(list(sources.items()))),
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )
    assert set(kept_reversed) == set(kept_first)
    assert set(notes_reversed) == set(notes_first)
    # 纯函数：不得改写入参
    assert set(sources) == {"E1", "E2", "E3", "F1"}
