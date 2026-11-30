"""A3 跨期溯源：历史溯源摘要聚合器单测。

覆盖（spec §4 验收 2 + §5 风险 + 两处口径论证）：
- 窗口口径复用 ``window_dates``（过去 N 个交易日，升序输出供「趋势」阅读）；
- 每日摘要字段来自**归档 review 报告**（``display_report`` + ``market_trace``），不臆造；
- driver_type 复用 ``_extract_driver_for_trace`` 口径（主因类别映射），不另写一套；
- magnitude/direction 来自快照上证涨跌幅（``index_pct_from_snapshot``），缺失保持 None；
- direction 只取涨跌符号（平盘=0.00%，不设幅值带）；
- 缺口（无归档/读取失败/未完成）进 ``missing_dates`` **显式披露**，不静默丢、不拿相邻日顶替；
- 历史报告缺失 / 读取异常不抛错（降级，不阻断预见 agent）。

测试日期 2026-09-17（周四，已核实为交易日）；窗口 3 → 09-15/09-16/09-17。
"""

from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.domain.attribution import historical_trace_summary as hts

D = "2026-09-17"
D_PREV = "2026-09-16"
D_PREV2 = "2026-09-15"


def _trace(
    *,
    category: str = "domestic_macro_policy",
    status: str = "confirmed",
    summary: str | None = "政策利好推动指数上行",
    candidate_status: str = "supported",
    primary: str | None = "c1",
) -> dict[str, object]:
    trace: dict[str, object] = {
        "attribution_status": status,
        "candidates": [
            {"id": "c1", "category": category, "status": candidate_status},
            {"id": "c2", "category": "market_positioning_liquidity", "status": "weak"},
        ],
        "primary_chain_id": primary,
        "confidence": "high",
        "unresolved_questions": [],
    }
    if summary is not None:
        trace["attribution_summary"] = summary
    return trace


def _snapshot(*, pct: float | None = -1.2) -> dict[str, object]:
    index: dict[str, object] = {
        "ts_code": "000001.SH",
        "name": "上证指数",
        "close": 3800.0,
    }
    if pct is not None:
        index["change_pct"] = pct
    return {"a_share": {"indexes": {"SH000001": index}}}


def _report(
    *,
    report_date: str = D,
    status: str = "completed",
    trace: dict[str, object] | None = None,
    snapshot: dict[str, object] | None = None,
    display_summary: str = "",
) -> dict[str, object]:
    return {
        "report_date": report_date,
        "status": status,
        "content": {
            "display_report": {"summary": display_summary},
            "market_trace": {
                "snapshot": snapshot if snapshot is not None else _snapshot(),
                "trace": trace if trace is not None else _trace(),
            },
        },
    }


def _reader(by_date: dict[str, list[dict[str, object]]]) -> AsyncMock:
    return AsyncMock(side_effect=lambda _type, date_str: list(by_date.get(date_str, [])))


class _Patched:
    """替换模块级 node_api.list_analysis_reports（读侧唯一外部依赖）。"""

    def __init__(self, reader: AsyncMock) -> None:
        self._patch = patch.object(hts.node_api, "list_analysis_reports", new=reader)

    def __enter__(self) -> AsyncMock:
        self._patch.start()
        return self._patch.new

    def __exit__(self, *exc: object) -> None:
        self._patch.stop()


@pytest.mark.asyncio
async def test_summary_reads_archived_reports_and_orders_ascending() -> None:
    """窗口 3 天 → 每天一条，按日期升序（oldest→newest）便于读趋势。"""
    reader = _reader({
        D: [_report()],
        D_PREV: [_report(report_date=D_PREV, trace=_trace(category="industry_technology_supply"))],
        D_PREV2: [_report(report_date=D_PREV2, trace=_trace(category="market_positioning_liquidity"))],
    })
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=3)

    assert [item.date for item in history.days] == [D_PREV2, D_PREV, D]
    assert history.missing_dates == []
    latest = history.days[-1]
    # driver_type 复用既有映射口径（domestic_macro_policy → policy_macro）
    assert latest.driver_type == "policy_macro"
    assert latest.driver_summary == "政策利好推动指数上行"
    assert latest.attribution_status == "confirmed"
    assert latest.confidence == "high"
    assert latest.magnitude == -1.2
    assert latest.direction == "bearish"
    # 每天只读一次归档（不重复拉取）
    assert reader.await_count == 3


@pytest.mark.asyncio
async def test_direction_follows_index_sign_and_none_when_missing() -> None:
    """direction = 当日大盘涨跌符号（平盘=0.00%）；快照缺涨跌幅 → None（不伪造 0/neutral）。"""
    reader = _reader({
        D: [_report(snapshot=_snapshot(pct=1.35))],
        D_PREV: [_report(report_date=D_PREV, snapshot=_snapshot(pct=0.0))],
        D_PREV2: [_report(report_date=D_PREV2, snapshot=_snapshot(pct=None))],
    })
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=3)

    # 升序：09-15（缺涨跌幅）→ 09-16（0.00 平盘）→ 09-17（+1.35）
    assert [item.direction for item in history.days] == [None, "neutral", "bullish"]
    assert [item.magnitude for item in history.days] == [None, 0.0, 1.35]
    assert history.days[0].magnitude is None


@pytest.mark.asyncio
async def test_small_move_is_not_downgraded_to_neutral() -> None:
    """微跌 0.05% 仍是 bearish：不做「忽略不计」幅值带（阈值属判断层，不属取数层）。"""
    reader = _reader({D: [_report(snapshot=_snapshot(pct=-0.05))]})
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].direction == "bearish"
    assert history.days[0].magnitude == -0.05


@pytest.mark.asyncio
async def test_driver_summary_falls_back_to_display_report_summary() -> None:
    """trace 无 attribution_summary → 回退 display_report.summary（同一归档内，不另取数）。"""
    reader = _reader({
        D: [_report(trace=_trace(summary=None), display_summary="两市缩量调整，资金转向防御")],
    })
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].driver_summary == "两市缩量调整，资金转向防御"


@pytest.mark.asyncio
async def test_missing_unfinished_and_traceless_reports_are_disclosed() -> None:
    """缺失日 / 非 completed / 无 trace → 计入 missing_dates（缺口可见），其余日照常返回。"""
    reader = _reader({
        D: [_report()],
        D_PREV: [_report(report_date=D_PREV, status="failed")],
        D_PREV2: [{"report_date": D_PREV2, "status": "completed", "content": {"market_trace": {}}}],
    })
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=3)

    assert [item.date for item in history.days] == [D]
    assert history.missing_dates == [D_PREV2, D_PREV]  # 升序，与 days 同序
    assert history.requested == 3


@pytest.mark.asyncio
async def test_read_failure_degrades_without_raising_and_discloses_gap() -> None:
    """归档读取异常（Node 不可用）→ 不抛错；该日进 missing_dates，预见 agent 继续。"""
    reader = AsyncMock(side_effect=RuntimeError("node down"))
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=2)

    assert history.days == []
    assert history.missing_dates == [D_PREV, D]


@pytest.mark.asyncio
async def test_first_completed_report_with_trace_wins_on_duplicate_archive() -> None:
    """同日多份报告（重复归档）→ 取首份 completed 且有 trace 的（与 _driver_type_for_date 同口径）。"""
    reader = _reader({
        D: [
            {"report_date": D, "status": "completed", "content": {"market_trace": {}}},
            _report(trace=_trace(category="industry_technology_supply")),
            _report(trace=_trace(category="market_positioning_liquidity")),
        ],
    })
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].driver_type == "trend_fundamental"


@pytest.mark.asyncio
async def test_non_positive_window_returns_empty_without_reading() -> None:
    """window <= 0 → 空结果且不发起任何归档读取。"""
    reader = AsyncMock(return_value=[])
    with _Patched(reader):
        for window in (0, -3):
            history = await hts.load_trace_history(end_date=D, window=window)
            assert history.days == []
            assert history.missing_dates == []

    assert reader.await_count == 0
