from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.utils.date import shanghai_today


def _mock_kline(n_rows: int):
    rows = []
    for i in range(n_rows):
        close = 3000.0 + i * 10
        rows.append({
            "trade_date": "20260901",
            "open": close - 5,
            "high": close + 10,
            "low": close - 10,
            "close": close,
            "pct_chg": 0.5,
            "amount": 100.0 + i,
        })
    return rows


@pytest.mark.asyncio
async def test_compose_card_short_kline_forces_stage_none_and_missing():
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    basis = shanghai_today().isoformat()
    with patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_index_kline",
        AsyncMock(return_value=_mock_kline(5)),  # <20 行
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_fear_greed",
        AsyncMock(return_value={"index": 40}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_close_snapshot",
        AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.load_event_timeline",
        AsyncMock(return_value=type("W", (), {"events": [], "high_events": []})()),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.run_synthesis",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.validate_synthesis",
    ) as vs:
        vs.return_value = True
        card, _, _, _, _, _ = await _compose_card(basis, "after_close")
    assert card.evidence.stage is None
    assert "指数K线不足" in card.evidence.data_missing


@pytest.mark.asyncio
async def test_compose_card_passes_historical_kline_params():
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    basis = shanghai_today().isoformat()
    kline_mock = AsyncMock(return_value=_mock_kline(200))
    with patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_index_kline",
        kline_mock,
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_fear_greed",
        AsyncMock(return_value={"index": 40}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_close_snapshot",
        AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.load_event_timeline",
        AsyncMock(return_value=type("W", (), {"events": [], "high_events": []})()),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.run_synthesis",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.validate_synthesis",
    ) as vs:
        vs.return_value = True
        await _compose_card(basis, "after_close")
    _, kwargs = kline_mock.call_args
    assert kwargs["days"] == 200
    assert "start_date" not in kwargs
    assert kwargs["end_date"] == basis.replace("-", "")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (8.0e8, 8000.0),  # Tushare 千元 → 亿元：8e8 千元 = 8000 亿
        (2.0e8, 2000.0),
        (0.0, 0.0),
        (None, 0.0),  # 缺失如实转 0（量能仅 ratio/均量阈值，0 不伪造）
    ],
)
def test_amount_yi_converts_qian_yuan_to_yi(raw, expected):
    from aistock_agent.agents.workers.rhythm_master import _amount_yi

    assert _amount_yi(raw) == pytest.approx(expected)


def _mock_kline_dated(n_rows: int, last_trade_date: str | None):
    rows = _mock_kline(n_rows)
    for r in rows:
        r["trade_date"] = "20260801"
    if rows and last_trade_date is not None:
        rows[-1]["trade_date"] = last_trade_date
    return rows


async def _compose(slot: str, basis: str, kline_value):
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    with patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_index_kline",
        AsyncMock(return_value=kline_value),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_fear_greed",
        AsyncMock(return_value={"index": 40}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_close_snapshot",
        AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.load_event_timeline",
        AsyncMock(return_value=type("W", (), {"events": [], "high_events": []})()),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_rhythm_report",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.run_synthesis",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.validate_synthesis",
    ) as vs:
        vs.return_value = True
        card, rows, _, _, _, _ = await _compose_card(basis, slot)
    return card


_GATE_MSG = "当天没有 K 线数据"


@pytest.mark.asyncio
async def test_after_close_gate_when_last_row_not_basis():
    basis = "2026-09-10"
    card = await _compose("after_close", basis, _mock_kline_dated(200, "20260909"))
    assert card.evidence.stage is None
    assert any(_GATE_MSG in m for m in card.evidence.data_missing)


@pytest.mark.asyncio
async def test_after_close_no_gate_when_last_row_equals_basis():
    basis = "2026-09-10"
    card = await _compose("after_close", basis, _mock_kline_dated(200, "20260910"))
    assert not any(_GATE_MSG in m for m in card.evidence.data_missing)


@pytest.mark.asyncio
async def test_morning_not_gated_when_last_row_older_than_basis():
    basis = "2026-09-10"
    card = await _compose("morning", basis, _mock_kline_dated(200, "20260909"))
    assert not any(_GATE_MSG in m for m in card.evidence.data_missing)


@pytest.mark.asyncio
async def test_empty_kline_short_circuits_without_exception():
    basis = "2026-09-10"
    card = await _compose("after_close", basis, [])
    assert card.evidence.stage is None
    assert any("指数K线不足" in m for m in card.evidence.data_missing)


def test_event_confirm_requires_high_importance():
    from aistock_agent.agents.workers.rhythm_master import _event_confirm

    # medium 事件带 result：不得抬确认
    assert _event_confirm([{"importance": "medium", "result": "超预期"}]) is False
    # low 事件带 result：不得抬确认
    assert _event_confirm([{"importance": "low", "result": "不及预期"}]) is False
    # high 事件带 result：确认
    assert _event_confirm([{"importance": "high", "result": "超预期"}]) is True
    # high 事件但 result 非法 / 缺失：不确认
    assert _event_confirm([{"importance": "high", "result": "符合"}]) is False
    assert _event_confirm([{"importance": "high"}]) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "expected_confirm"),
    [
        ([{"date": "2026-09-11", "importance": "medium", "result": "超预期"}], False),
        ([{"date": "2026-09-11", "importance": "high", "result": "超预期"}], True),
    ],
)
async def test_compose_card_feeds_event_confirm_into_detect_certainty(events, expected_confirm):
    from aistock_agent.agents.workers import rhythm_master as worker_mod

    basis = "2026-09-10"
    captured: list[bool] = []

    def _spy(**kwargs):
        captured.append(kwargs["event_confirm"])
        return ("low", "spy")

    with patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_index_kline",
        AsyncMock(return_value=_mock_kline_dated(200, "20260910")),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_fear_greed",
        AsyncMock(return_value={"index": 40}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.node_api.get_close_snapshot",
        AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.load_event_timeline",
        AsyncMock(return_value=type("W", (), {
            "events": events,
            "high_events": [e for e in events if e.get("importance") == "high"],
            "source_missing": False,
        })()),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.run_synthesis",
        AsyncMock(return_value=None),
    ), patch(
        "aistock_agent.agents.workers.rhythm_master.validate_synthesis",
        return_value=False,
    ), patch.object(worker_mod.ev, "detect_certainty", _spy):
        await worker_mod._compose_card(basis, "after_close")

    assert captured == [expected_confirm]


@pytest.mark.asyncio
async def test_breadth_snapshot_uses_kline_last_date():
    from unittest.mock import AsyncMock, patch

    from aistock_agent.agents.workers import rhythm_master as worker_mod
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    kline = _mock_kline_dated(200, "20260911")  # 末日 = 20260911
    snap = AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 60}})
    win_stub = type("W", (), {"events": [], "high_events": [], "source_missing": False})()
    with (
        patch.object(worker_mod.node_api, "get_index_kline", AsyncMock(return_value=kline)),
        patch.object(worker_mod.node_api, "get_close_snapshot", snap),
        patch.object(worker_mod.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})),
        patch.object(worker_mod, "load_event_timeline", AsyncMock(return_value=win_stub)),
        patch.object(worker_mod.node_api, "get_rhythm_report", AsyncMock(return_value=None)),
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
    ):
        await _compose_card("2026-09-14", "morning")

    snap.assert_awaited_once()
    # 关键：以 K 线末日（证据日）而非「严格早于今天」取快照
    assert snap.await_args.args[0] == "20260911"


_LEDGER_PAYLOAD = {
    "items": [
        {"key": "trend", "value_text": "3000 / ma20 2990", "judgement": "震荡",
         "effect": "base=2", "status": "neutral"},
        {"key": "mainline", "value_text": "无主线数据", "judgement": "数据不可用",
         "effect": "不改档", "status": "missing"},
        {"key": "event", "value_text": "无事件 / d 不可用", "judgement": "数据缺失",
         "effect": "不改档", "status": "missing"},
        {"key": "breadth", "value_text": "上涨占比 50%", "judgement": "中性",
         "effect": "仅参与 certainty，不改档", "status": "neutral"},
    ],
    "base_index": 2,
    "adjust": 0,
    "final_index": 2,
    "gate_hit": False,
    "mainline_breakdown": None,
    "insufficient": False,
    "gate_blocked": False,
    "mainline_state": None,
    "watch_points": [],
    "ledger_version": "1.0",
}


def test_inherit_basis_stage_only_for_intraday_slots():
    from aistock_agent.agents.workers.rhythm_master import _inherit_basis_stage

    # 真实契约：get_rhythm_report 已解包 code==200 信封，content 在顶层
    resp = {"content": {"evidence": {"stage": "ice", "stage_reason": "冰点筑底"},
                        "basis_date": "2026-09-11"}}
    # after_close 不继承
    assert _inherit_basis_stage("after_close", resp) is None
    # morning/midday 继承（后三项为基准卡仓位文案/序号/账本，无 rhythm_card 时均为 None）
    assert _inherit_basis_stage("morning", resp) == (
        "ice", "沿用收盘判断（2026-09-11）：冰点筑底", None, None, None,
    )
    assert _inherit_basis_stage("midday", resp) == (
        "ice", "沿用收盘判断（2026-09-11）：冰点筑底", None, None, None,
    )
    # 基准卡带 position_band（旧卡无序号）→ 文案照搬，但序号/账本为 None（不得按文案反推）
    resp_with_band = {
        "content": {
            "evidence": {"stage": "ebb", "stage_reason": "退潮"},
            "basis_date": "2026-11-02",
            "rhythm_card": {"position_band": {"text": "建议仓位：轻仓~观望"}},
        }
    }
    assert _inherit_basis_stage("morning", resp_with_band) == (
        "ebb", "沿用收盘判断（2026-11-02）：退潮", "建议仓位：轻仓~观望", None, None,
    )
    # 基准卡带 position_index + position_ledger → 一并继承（同日三时点同源）
    resp_with_index = {
        "content": {
            "evidence": {"stage": "ebb", "stage_reason": "退潮"},
            "basis_date": "2026-11-02",
            "rhythm_card": {
                "position_band": {"text": "建议仓位：五成~六成"},
                "position_index": 2,
                "position_ledger": _LEDGER_PAYLOAD,
            },
        }
    }
    inherited = _inherit_basis_stage("midday", resp_with_index)
    assert inherited is not None
    assert inherited[0] == "ebb"
    assert inherited[3] == 2
    assert inherited[4] is not None
    assert inherited[4].final_index == 2
    # 基准缺失 / stage 为空 → None
    assert _inherit_basis_stage("morning", None) is None
    assert _inherit_basis_stage("morning", {"content": {"evidence": {"stage": None}}}) is None


@pytest.mark.asyncio
async def test_card_basis_date_is_evidence_date():
    from aistock_agent.agents.workers import rhythm_master as worker_mod
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    kline = _mock_kline_dated(200, "20260911")
    with (
        patch.object(worker_mod.node_api, "get_index_kline", AsyncMock(return_value=kline)),
        patch.object(
            worker_mod.node_api, "get_close_snapshot",
            AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 60}}),
        ),
        patch.object(worker_mod.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})),
        patch.object(worker_mod.node_api, "get_rhythm_report", AsyncMock(return_value=None)),
        patch.object(
            worker_mod, "load_event_timeline",
            AsyncMock(return_value=type("W", (), {
                "events": [], "high_events": [], "source_missing": False,
            })()),
        ),
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
    ):
        card, _, _, _, _, _ = await _compose_card("2026-09-14", "morning")

    assert card.basis_date == "2026-09-11"   # 证据日（K 线末日）
    assert card.target_date == "2026-09-14"  # 运行日


@pytest.mark.asyncio
async def test_mainline_none_state_is_not_marked_data_missing():
    """A1 fix wave 2：候选齐备但无清晰主线属正常市场态，不得写入 data_missing。

    守 spec §5.5「只有确实降级才写，正常态不写（守 H7）」：`state == "none"`
    表示候选选择完全成功、只是没有清晰主线，非数据降级；该信息已由
    `phase_evidence.reason` 的 `主线：无清晰主线` 承载，删除留痕不丢信息。
    """
    from aistock_agent.agents.workers import rhythm_master as worker_mod
    from aistock_agent.domain.market.mainline_engine import MA20_MIN_BARS

    cands = [
        {"name": "AI 算力", "tag_code": "886050.TI", "aliases": ["算力租赁"]},
        {"name": "AI 应用", "tag_code": "886108.TI", "aliases": []},
        {"name": "半导体", "tag_code": "881121.TI", "aliases": ["芯片"]},
    ]
    index_map = [{"ts_code": c["tag_code"], "name": c["name"]} for c in cands]
    sector_rows = [
        {"trade_date": "20260910", "pct_chg": 1.0} for _ in range(MA20_MIN_BARS)
    ]
    win_stub = type("W", (), {"events": [], "high_events": [], "source_missing": False})()
    with (
        patch.object(
            worker_mod.node_api, "get_index_kline",
            AsyncMock(return_value=_mock_kline_dated(200, "20260910")),
        ),
        patch.object(worker_mod.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})),
        patch.object(
            worker_mod.node_api, "get_close_snapshot",
            AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 60}}),
        ),
        patch.object(worker_mod.node_api, "get_rhythm_report", AsyncMock(return_value=None)),
        patch.object(worker_mod.node_api, "get_ths_index_map", AsyncMock(return_value=index_map)),
        patch.object(
            worker_mod.node_api, "get_ths_daily_range", AsyncMock(return_value=sector_rows)
        ),
        patch.object(worker_mod, "load_mainline_candidates", return_value=(True, cands)),
        patch.object(
            worker_mod, "judge_mainline",
            return_value={
                "state": "none", "name": None, "strength": None, "excess": None,
                "data_date": None, "attention": "候选齐备但无清晰主线",
                "breakdown": None, "nav": None,
            },
        ),
        patch.object(worker_mod, "load_event_timeline", AsyncMock(return_value=win_stub)),
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
    ):
        card, rows, win, _, _, _ = await worker_mod._compose_card("2026-09-10", "after_close")
        rhythm_card = worker_mod._build_rhythm_card(card, win, rows, card.mainline_facts)

    # 前提：候选齐备（未触发不可用降级）且主线判定为 none
    assert card.mainline_facts.get("state") == "none"
    missing = rhythm_card["data_missing"]
    assert not any("无清晰主线" in m for m in missing)
    assert not any("主线" in m for m in missing)
    # 信息仍在：正常态由 phase_evidence.reason 承载，删除留痕不丢信息
    assert rhythm_card["phase_evidence"]["reason"].startswith("主线：无清晰主线")


# ------------------------------------------------ A1 基准日校验（2026-11-30）


def test_is_basis_lagged_detects_t_minus_one_kline():
    """当日 K 线未入库 → lagged；K 线到位 → exact；非 after_close 不设门禁。"""
    from aistock_agent.agents.workers.rhythm_master import _is_basis_lagged

    rows = [{"trade_date": "20261126", "close": 100.0}]
    assert _is_basis_lagged("after_close", "2026-11-27", rows) is True
    assert _is_basis_lagged("after_close", "2026-11-26", rows) is False
    assert _is_basis_lagged("morning", "2026-11-27", rows) is False
    assert _is_basis_lagged("after_close", "2026-11-27", []) is True


@pytest.mark.asyncio
async def test_after_close_lagged_inherits_prev_day_position():
    """11-27 场景：K 线只到 11-26 时，档位沿用上一交易日，不用 T-1 数据重算。

    修复前该场景会用 11-26 的 3476.88 判「破位 127 点」把档位压到 0。
    """
    from aistock_agent.agents.workers import rhythm_master as worker_mod
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    kline = _mock_kline(30)
    for row in kline:
        row["trade_date"] = "20261126"          # 末日 = 11-26（T-1）
    prev_card = {
        "content": {
            "refresh_slot": "after_close",
            "basis_date": "2026-11-26",
            "evidence": {"stage": "ebb", "stage_reason": "宽度收缩+量能萎缩"},
            "rhythm_card": {
                "position_index": 2,
                "position_band": {"text": "半仓（四~六成）"},
                "position_ledger": {
                    "items": [],
                    "base_index": 2,
                    "adjust": 0,
                    "final_index": 2,
                },
            },
        }
    }
    with patch.object(
        worker_mod.node_api, "get_index_kline", AsyncMock(return_value=kline)
    ), patch.object(
        worker_mod.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})
    ), patch.object(
        worker_mod.node_api, "get_close_snapshot",
        AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
    ), patch.object(
        worker_mod, "load_event_timeline",
        AsyncMock(return_value=type("W", (), {"events": [], "high_events": []})()),
    ), patch.object(
        worker_mod, "run_synthesis", AsyncMock(return_value=None)
    ), patch.object(
        worker_mod.node_api, "get_rhythm_report", AsyncMock(return_value=prev_card)
    ):
        card, rows, _, position_source, _, _ = await _compose_card("2026-11-27", "after_close")

    assert rows and rows[-1]["trade_date"] == "20261126"
    assert position_source == "inherited_prev_day"
    assert card.evidence.position.index == 2          # 沿用上一日，不是 0
    assert any("当日 K 线未到位" in m for m in card.evidence.data_missing)


@pytest.mark.asyncio
async def test_after_close_aligns_mainline_to_common_sector_date():
    """板块日线只到 T-1 时，主线和指数都截到 T-1 再算超额（2026-12-10）。

    构造：指数末日 T 大涨 10%，板块末日 T-1 全为 +0.1%——
    错位窗口会把 T 的指数涨幅算进 20 日窗口，把板块超额压成明显负数；
    日期对齐后两边窗口一致 → 超额 0，且留痕「板块日线只到 …」。
    """
    from aistock_agent.agents.workers import rhythm_master as worker_mod
    from aistock_agent.agents.workers.rhythm_master import _compose_card

    index_rows = [
        {
            "trade_date": f"202611{i + 2:02d}" if i < 29 else "20261201",
            "close": 3000.0 + i,
            "pct_chg": 0.1,
            "amount": 100.0,
        }
        for i in range(30)
    ]
    index_rows[-1]["pct_chg"] = 10.0
    sector_rows = [
        {
            "trade_date": f"202611{i + 2:02d}",
            "close": 1000.0 + i,
            "pct_chg": 0.1,
        }
        for i in range(29)
    ]
    cands = [
        {"name": "A", "group": "default", "tag_code": "886001.TI", "aliases": []},
        {"name": "B", "group": "default", "tag_code": "886002.TI", "aliases": []},
        {"name": "C", "group": "default", "tag_code": "886003.TI", "aliases": []},
    ]
    index_map = [{"ts_code": c["tag_code"], "name": c["name"]} for c in cands]
    win_stub = type("W", (), {"events": [], "high_events": [], "source_missing": False})()

    with (
        patch.object(worker_mod.node_api, "get_index_kline", AsyncMock(return_value=index_rows)),
        patch.object(worker_mod.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})),
        patch.object(
            worker_mod.node_api,
            "get_close_snapshot",
            AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
        ),
        patch.object(worker_mod.node_api, "get_rhythm_report", AsyncMock(return_value=None)),
        patch.object(worker_mod, "load_event_timeline", AsyncMock(return_value=win_stub)),
        patch.object(worker_mod, "load_mainline_candidates", return_value=(True, cands)),
        patch.object(worker_mod.node_api, "get_ths_index_map", AsyncMock(return_value=index_map)),
        patch.object(
            worker_mod.node_api, "get_ths_daily_range", AsyncMock(return_value=sector_rows)
        ),
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
        patch.object(worker_mod, "_load_policy_catalyst", AsyncMock(return_value=None)),
    ):
        card, _, _, _, _, _ = await _compose_card("2026-12-01", "after_close")

    assert card.mainline_facts["state"] == "none"
    assert any("板块日线只到 20261130" in m for m in card.evidence.data_missing)

    ledger = card.evidence.position_ledger
    assert ledger is not None
    wp = next(w for w in ledger.watch_points if w.key == "mainline")
    assert wp.candidates and all(abs(c.excess) < 1e-9 for c in wp.candidates)

