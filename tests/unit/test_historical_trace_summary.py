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

import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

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


# ============================================================================
# TTL 兜底：DB 报告被清理后读本地归档 run + facts 快照
# ============================================================================


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _write_run_archive(
    root: Path,
    date_str: str,
    *,
    trace: dict[str, object] | None,
    filename: str = "review_20261214_a.json",
    candidate_trace: dict[str, object] | None = None,
) -> Path:
    baseline_content: dict[str, object] = {"markdown": "# md"}
    if trace is not None:
        baseline_content["trace"] = trace
    payload: dict[str, object] = {
        "feature_id": "review",
        "report_date": date_str,
        "baseline": {"content": baseline_content},
    }
    if candidate_trace is not None:
        payload["candidate"] = {"content": {"trace": candidate_trace}}
    path = root / "docs" / "agent-outputs" / "runs" / date_str / "review" / filename
    _write_json(path, payload)
    return path


def _write_snapshot(
    root: Path,
    date_str: str,
    *,
    quick: bool = False,
    pct: float | None = -1.2,
    captured_at: str = "2026-12-14T07:30:00+00:00",
    trade_date: str | None = None,
    filename: str | None = None,
) -> Path:
    compact = date_str.replace("-", "")
    default_name = (
        f"trace-{'quick-' if quick else ''}{compact}-20261214T073000Z-facts.json"
    )
    index: dict[str, object] = {
        "ts_code": "000001.SH",
        "name": "上证指数",
        "close": 3800.0,
    }
    if pct is not None:
        index["change_pct"] = pct
    data = {
        "snapshot_id": f"trace-{'quick-' if quick else ''}{compact}",
        "trade_date": trade_date if trade_date is not None else date_str,
        "captured_at": captured_at,
        "a_share": {"indexes": {"SH000001": index}},
    }
    path = root / "docs" / "agent-outputs" / "review" / (filename or default_name)
    _write_json(path, data)
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "db_reports",
    [
        [],
        None,  # 读取异常分支（下面单独用 reader side_effect 覆盖）
        [{"report_date": D, "status": "completed", "content": {"market_trace": {}}}],
    ],
)
async def test_db_missing_or_traceless_falls_back_to_archived_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    db_reports: list[dict[str, object]] | None,
) -> None:
    """DB 被 TTL 清理 / 无 trace → 读本地归档 run + facts，摘要字段正确且不缺日。"""
    monkeypatch.chdir(tmp_path)
    _write_run_archive(tmp_path, D, trace=_trace())
    _write_snapshot(tmp_path, D, pct=-1.2)

    if db_reports is None:
        reader = AsyncMock(side_effect=RuntimeError("node down"))
    else:
        reader = AsyncMock(return_value=db_reports)
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.missing_dates == []
    assert len(history.days) == 1
    day = history.days[0]
    assert day.date == D
    assert day.driver_type == "policy_macro"
    assert day.attribution_status == "confirmed"
    assert day.driver_summary == "政策利好推动指数上行"
    assert day.magnitude == -1.2
    assert day.direction == "bearish"


@pytest.mark.asyncio
async def test_db_report_wins_and_archive_fallback_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB 有可用报告时优先 DB，不触碰归档 fallback。"""
    monkeypatch.chdir(tmp_path)
    _write_run_archive(
        tmp_path,
        D,
        trace=_trace(category="domestic_macro_policy", summary="归档摘要"),
    )
    _write_snapshot(tmp_path, D, pct=9.9)
    reader = _reader({D: [_report(trace=_trace(category="industry_technology_supply"))]})
    fallback = Mock(side_effect=AssertionError("DB 正常时不得读归档"))

    with _Patched(reader), patch.object(hts, "_load_archived_run_report", fallback):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].driver_type == "trend_fundamental"
    assert history.days[0].magnitude == -1.2  # 来自 DB 报告的快照（-1.2）
    fallback.assert_not_called()


@pytest.mark.asyncio
async def test_archive_missing_corrupt_or_trade_date_mismatch_goes_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """归档缺失 / JSON 损坏 / trade_date 不一致 → 进 missing_dates，不抛异常。"""
    monkeypatch.chdir(tmp_path)
    reader = _reader({})

    # 1) 归档完全缺失
    with _Patched(reader):
        missing = await hts.load_trace_history(end_date=D, window=1)
    assert missing.days == []
    assert missing.missing_dates == [D]

    # 2) run JSON 损坏
    corrupt_path = _write_run_archive(tmp_path, D, trace=_trace())
    corrupt_path.write_text("{not-json", encoding="utf-8")
    _write_snapshot(tmp_path, D)
    with _Patched(reader):
        corrupt = await hts.load_trace_history(end_date=D, window=1)
    assert corrupt.days == []
    assert corrupt.missing_dates == [D]

    # 3) 快照 trade_date 不一致
    _write_run_archive(tmp_path, D, trace=_trace())
    _write_snapshot(tmp_path, D, trade_date="2026-12-13")
    with _Patched(reader):
        mismatch = await hts.load_trace_history(end_date=D, window=1)
    assert mismatch.days == []
    assert mismatch.missing_dates == [D]


@pytest.mark.asyncio
async def test_archive_fallback_orders_all_days_oldest_to_newest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部日期走 fallback 时仍按 oldest→newest 返回，且无 missing。"""
    from aistock_agent.domain.attribution.attribution_feedback import window_dates

    monkeypatch.chdir(tmp_path)
    ordered = sorted(window_dates("2026-12-16", 3))
    assert len(ordered) == 3
    for index, date_str in enumerate(ordered):
        _write_run_archive(tmp_path, date_str, trace=_trace())
        _write_snapshot(tmp_path, date_str, pct=float(index - 1))
    reader = _reader({})
    with _Patched(reader):
        history = await hts.load_trace_history(end_date="2026-12-16", window=3)

    assert [item.date for item in history.days] == ordered
    assert history.missing_dates == []
    assert [item.magnitude for item in history.days] == [-1.0, 0.0, 1.0]


@pytest.mark.asyncio
async def test_archive_snapshot_prefers_full_and_latest_captured_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照优先非 quick（文件名不含 quick），再取 captured_at 最新。"""
    monkeypatch.chdir(tmp_path)
    _write_run_archive(tmp_path, D, trace=_trace())
    # quick 更新但应让位于 full
    _write_snapshot(
        tmp_path,
        D,
        quick=True,
        pct=9.9,
        captured_at="2026-12-14T23:00:00+00:00",
    )
    _write_snapshot(
        tmp_path,
        D,
        quick=False,
        pct=-2.5,
        captured_at="2026-12-14T08:00:00+00:00",
        filename=f"trace-{D.replace('-', '')}-20261214T075500Z-facts.json",
    )
    _write_snapshot(
        tmp_path,
        D,
        quick=False,
        pct=1.5,
        captured_at="2026-12-14T10:00:00+00:00",
        filename=f"trace-{D.replace('-', '')}-20261214T100000Z-facts.json",
    )
    reader = _reader({})
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].magnitude == 1.5


@pytest.mark.asyncio
async def test_archive_run_uses_candidate_trace_when_baseline_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """归档 run 的 baseline 无 trace 时回退 candidate.content.trace。"""
    monkeypatch.chdir(tmp_path)
    _write_run_archive(
        tmp_path,
        D,
        trace=None,
        candidate_trace=_trace(category="industry_technology_supply"),
    )
    _write_snapshot(tmp_path, D, pct=0.8)
    reader = _reader({})
    with _Patched(reader):
        history = await hts.load_trace_history(end_date=D, window=1)

    assert history.days[0].driver_type == "trend_fundamental"
    assert history.days[0].magnitude == 0.8
