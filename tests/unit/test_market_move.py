"""S13/F1：行情现象定义的单测（三类 + 数据不足）。"""

from datetime import UTC, datetime

from aistock_agent.domain.attribution.market_move import build_market_move_profile
from aistock_agent.schemas.market_trace import SourceRecord

_CAPTURED_AT = datetime(2026, 12, 4, 15, 30, tzinfo=UTC)


def _source(source_id: str) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        kind="market_fact",
        provider="test",
        title=source_id,
        content="fact",
        url=None,
        occurred_at=_CAPTURED_AT,
        captured_at=_CAPTURED_AT,
        source_level="market_data",
    )


def _sources(*ids: str) -> dict[str, SourceRecord]:
    return {sid: _source(sid) for sid in ids}


def _a_share(
    *,
    index_pct: float,
    equal_weight_pct: float,
    median_pct: float,
    advance_ratio: float,
    limit_up: int = 44,
    limit_down: int = 104,
    gainer_pct: float | None = None,
    loser_pct: float | None = None,
) -> dict[str, object]:
    sectors: dict[str, object] = {}
    if gainer_pct is not None and loser_pct is not None:
        sectors = {
            "top_gainers": [{"pct_change": gainer_pct}, {"pct_change": gainer_pct - 0.2}],
            "top_losers": [{"pct_change": loser_pct}, {"pct_change": loser_pct + 0.2}],
        }
    return {
        "indexes": {
            "SH000300": {"ts_code": "000300.SH", "change_pct": index_pct},
            "SH000001": {"ts_code": "000001.SH", "change_pct": index_pct + 0.1},
        },
        "breadth": {
            "total_count": 5578,
            "advance_count": int(5578 * advance_ratio),
            "decline_count": 5578 - int(5578 * advance_ratio),
            "flat_count": 0,
            "advance_ratio": advance_ratio,
            "equal_weight_change_pct": equal_weight_pct,
            "median_change_pct": median_pct,
        },
        "limits": {"up_count": limit_up, "down_count": limit_down, "broken_count": 10},
        "sectors": sectors,
        "turnover": {"change_pct": 12.3},
    }


def _sources_all() -> dict[str, SourceRecord]:
    return _sources(
        "INDEX_000300_SH",
        "INDEX_000001_SH",
        "BREADTH_ALL",
        "LIMITS_ALL",
        "SECTORS_ALL",
        "TURNOVER_ALL",
    )


def test_broad_decline_keeps_weight_cushion_out_of_weight_effect() -> None:
    """12-04 复刻：指数 -1.33%、等权 -4.02%，差额 +2.69pp 但下跌是全面的。"""
    profile = build_market_move_profile(
        _a_share(
            index_pct=-1.334,
            equal_weight_pct=-4.022,
            median_pct=-4.335,
            advance_ratio=0.0825,
        ),
        _sources_all(),
        "2026-12-04",
    )

    assert profile.kind == "broad_same_direction"
    assert profile.direction == "down"
    assert profile.confidence == "high"
    assert profile.weight_gap_pct == 2.688
    assert profile.advance_ratio == 0.0825
    assert profile.limit_down_count == 104
    assert "BREADTH_ALL" in profile.evidence_ids


def test_weight_drag_when_index_down_but_equal_weight_up() -> None:
    """12-03 复刻：沪深300 -0.40%、等权 +0.71%，个股普涨但权重拖累指数。"""
    profile = build_market_move_profile(
        _a_share(
            index_pct=-0.397,
            equal_weight_pct=0.708,
            median_pct=0.556,
            advance_ratio=0.63,
        ),
        _sources_all(),
        "2026-12-03",
    )

    assert profile.kind == "weight_effect"
    assert profile.direction == "down"
    assert profile.weight_gap_pct == -1.105
    assert profile.confidence == "medium"
    assert any("权重拖累" in reason for reason in profile.reasons)


def test_broad_rally_when_breadth_extreme() -> None:
    profile = build_market_move_profile(
        _a_share(
            index_pct=1.261,
            equal_weight_pct=3.751,
            median_pct=3.022,
            advance_ratio=0.85,
            limit_up=106,
            limit_down=3,
        ),
        _sources_all(),
        "2026-11-30",
    )

    assert profile.kind == "broad_same_direction"
    assert profile.direction == "up"
    assert profile.confidence == "high"


def test_sector_rotation_when_index_flat_and_dispersion_wide() -> None:
    profile = build_market_move_profile(
        _a_share(
            index_pct=0.05,
            equal_weight_pct=-0.02,
            median_pct=0.0,
            advance_ratio=0.5,
            limit_up=20,
            limit_down=10,
            gainer_pct=2.1,
            loser_pct=-1.9,
        ),
        _sources_all(),
        "2026-12-03",
    )

    assert profile.kind == "sector_rotation"
    assert profile.direction == "flat"
    assert profile.sector_dispersion_pct == 3.8
    assert profile.confidence in {"medium", "high"}


def test_insufficient_data_when_equal_weight_missing() -> None:
    a_share = _a_share(
        index_pct=-1.0,
        equal_weight_pct=0.0,
        median_pct=0.0,
        advance_ratio=0.2,
    )
    del a_share["breadth"]["equal_weight_change_pct"]  # type: ignore[index]

    profile = build_market_move_profile(a_share, _sources_all(), "2026-12-04")

    assert profile.kind == "insufficient_data"
    assert profile.direction == "unknown"
    assert "equal_weight_change_pct" in profile.missing_fields
    assert profile.weight_gap_pct is None
