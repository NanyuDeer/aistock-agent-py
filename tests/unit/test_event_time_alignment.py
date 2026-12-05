"""证据入池前的时点两对齐：盘后消息不得解释盘中走势（S12/M5）。

纯函数契约：``filter_sources_by_time`` 只保留「行情启动前已发生」且
「快照前已抓到」的证据；每一条被排除的证据都必须留下人类可读原因，
不做静默丢弃。
"""

from __future__ import annotations

from datetime import UTC, datetime

from aistock_agent.domain.attribution.market_trace_snapshot import filter_sources_by_time
from aistock_agent.schemas.market_trace import SourceRecord

CAPTURED = datetime(2026, 12, 4, 7, 30, tzinfo=UTC)  # 15:30 CST（快照落地）
CLOSE = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)  # 15:00 CST（当日收盘 = 行情启动兜底）


def _src(
    sid: str,
    occurred_at: datetime | None,
    *,
    captured_at: datetime = CAPTURED,
) -> SourceRecord:
    return SourceRecord(
        source_id=sid,
        kind="event_evidence",
        provider="test",
        title=sid,
        content="",
        url="https://example.com/e",
        occurred_at=occurred_at,
        captured_at=captured_at,
        source_level="reporting",
    )


def test_after_close_event_is_dropped_and_reported() -> None:
    """收盘后（20:00 CST）发生的事件不得作为当日归因证据，且必须留 note。"""
    kept, notes = filter_sources_by_time(
        {"E1": _src("E1", datetime(2026, 12, 4, 12, 0, tzinfo=UTC))},
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )

    assert "E1" not in kept
    assert any("E1" in note for note in notes)
    assert any("行情启动之后" in note for note in notes)


def test_in_session_event_is_kept() -> None:
    """盘中（10:00 CST）发生的证据保留，且不产生任何 note。"""
    kept, notes = filter_sources_by_time(
        {"E2": _src("E2", datetime(2026, 12, 4, 2, 0, tzinfo=UTC))},
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )

    assert "E2" in kept
    assert notes == []


def test_missing_occurred_at_fails_closed() -> None:
    """缺首次公开时间 → 无法判定盘中是否已知，保守排除并明确说明原因。"""
    kept, notes = filter_sources_by_time(
        {"E3": _src("E3", None)},
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )

    assert "E3" not in kept
    assert any("首次公开时间" in note for note in notes)


def test_captured_after_snapshot_is_dropped() -> None:
    """抓取时间晚于快照的证据不可用（快照不能被建好之后才抓到的证据改写）。"""
    kept, notes = filter_sources_by_time(
        {
            "E4": _src(
                "E4",
                datetime(2026, 12, 4, 2, 0, tzinfo=UTC),
                captured_at=datetime(2026, 12, 4, 8, 0, tzinfo=UTC),
            )
        },
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )

    assert "E4" not in kept
    assert any("抓取时间晚于快照" in note for note in notes)


def test_filter_is_idempotent_and_order_independent() -> None:
    """同一输入调两次结果一致；dict 插入顺序不影响保留集合与 note 集合。"""
    sources = {
        "E1": _src("E1", datetime(2026, 12, 4, 12, 0, tzinfo=UTC)),
        "E2": _src("E2", datetime(2026, 12, 4, 2, 0, tzinfo=UTC)),
        "E3": _src("E3", None),
    }

    kept_first, notes_first = filter_sources_by_time(
        sources, market_start=CLOSE, snapshot_captured_at=CAPTURED
    )
    kept_second, notes_second = filter_sources_by_time(
        sources, market_start=CLOSE, snapshot_captured_at=CAPTURED
    )
    assert set(kept_first) == set(kept_second) == {"E2"}
    assert notes_first == notes_second

    kept_reversed, notes_reversed = filter_sources_by_time(
        dict(reversed(list(sources.items()))),
        market_start=CLOSE,
        snapshot_captured_at=CAPTURED,
    )
    assert set(kept_reversed) == set(kept_first)
    assert set(notes_reversed) == set(notes_first)
    # 纯函数：不得改写入参
    assert set(sources) == {"E1", "E2", "E3"}
