"""主线日期对齐（2026-12-10）：候选与指数必须截到共同最后交易日再算超额。

背景：收盘定档 17:30 取 Tushare `ths_daily` 时，当日板块日线尚未更新（官方
19:20/21:00 才更新），而指数 K 线已含当日。原实现各取序列末尾 21 根，等于用
错开一天的窗口算超额；生产实测同一张卡「半导体 +0.15」按日期对齐复算为 -3.12。
"""
from aistock_agent.domain.market.mainline_engine import align_candidates_by_common_date


def _cand(
    name: str, dates: list[str], pcts: list[float]
) -> dict[str, object]:
    return {
        "name": name,
        "group": "default",
        "tag_code": "000000.TI",
        "pct_chgs": pcts,
        "trade_dates": dates,
        "last_trade_date": dates[-1] if dates else None,
    }


def test_alignment_trims_lagging_candidate_and_index() -> None:
    """板块只到 12-02、指数到 12-03 → 所有序列截到 12-02。"""
    a = _cand("A", ["20261201", "20261202", "20261203"], [1.0, 2.0, 3.0])
    b = _cand("B", ["20261201", "20261202"], [4.0, 5.0])
    index_rows = [
        {"trade_date": "20261201", "pct_chg": 0.1},
        {"trade_date": "20261202", "pct_chg": 0.2},
        {"trade_date": "20261203", "pct_chg": 0.3},
    ]

    aligned, index_pcts, as_of = align_candidates_by_common_date([a, b], index_rows)

    assert as_of == "20261202"
    assert [c["pct_chgs"] for c in aligned] == [[1.0, 2.0], [4.0, 5.0]]
    assert [c["trade_dates"] for c in aligned] == [
        ["20261201", "20261202"],
        ["20261201", "20261202"],
    ]
    assert [c["last_trade_date"] for c in aligned] == ["20261202", "20261202"]
    assert index_pcts == [0.1, 0.2]


def test_alignment_keeps_all_bars_when_dates_match() -> None:
    """所有序列末日一致 → 不截断，as_of = 共同末日。"""
    a = _cand("A", ["20261201", "20261202"], [1.0, 2.0])
    b = _cand("B", ["20261201", "20261202"], [3.0, 4.0])
    index_rows = [
        {"trade_date": "20261201", "pct_chg": 0.1},
        {"trade_date": "20261202", "pct_chg": 0.2},
    ]

    aligned, index_pcts, as_of = align_candidates_by_common_date([a, b], index_rows)

    assert as_of == "20261202"
    assert [c["pct_chgs"] for c in aligned] == [[1.0, 2.0], [3.0, 4.0]]
    assert index_pcts == [0.1, 0.2]


def test_alignment_returns_none_when_no_common_date() -> None:
    """候选与指数没有共同交易日 → 不猜，返回 None（调用方留痕并判不可用）。"""
    a = _cand("A", ["20261201", "20261202"], [1.0, 2.0])
    index_rows = [
        {"trade_date": "20261203", "pct_chg": 0.3},
        {"trade_date": "20261204", "pct_chg": 0.4},
    ]

    aligned, index_pcts, as_of = align_candidates_by_common_date([a], index_rows)

    assert as_of is None
    assert index_pcts == []
    assert aligned[0]["pct_chgs"] == [1.0, 2.0]


def test_alignment_sorts_dates_and_keeps_pct_pairing() -> None:
    """日期乱序输入也要按日期升序对齐，且 pct 必须跟着日期走（不得错位）。"""
    a = _cand("A", ["20261202", "20261201", "20261203"], [2.0, 1.0, 3.0])
    index_rows = [
        {"trade_date": "20261203", "pct_chg": 0.3},
        {"trade_date": "20261202", "pct_chg": 0.2},
        {"trade_date": "20261201", "pct_chg": 0.1},
    ]

    aligned, index_pcts, as_of = align_candidates_by_common_date([a], index_rows)

    assert as_of == "20261203"
    assert aligned[0]["trade_dates"] == ["20261201", "20261202", "20261203"]
    assert aligned[0]["pct_chgs"] == [1.0, 2.0, 3.0]
    assert index_pcts == [0.1, 0.2, 0.3]


def test_alignment_handles_empty_inputs() -> None:
    """空候选 / 空指数 → as_of None，不抛异常。"""
    assert align_candidates_by_common_date([], [{"trade_date": "20261201", "pct_chg": 1.0}]) == (
        [],
        [],
        None,
    )
    assert align_candidates_by_common_date(
        [_cand("A", ["20261201"], [1.0])], []
    ) == ([_cand("A", ["20261201"], [1.0])], [], None)
