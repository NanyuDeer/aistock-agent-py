"""锁定 _build_rhythm_card 的 high/low 缺失真实路径守卫（Fix 1）。

回归：Task 2 的 build_technical_branches 守卫会过滤 None 并在无有效值时返回空
branches + data_missing 留痕；本测试锁定"缺失行直传 None（而非 0.0）"不会被
引擎误当有效点位，从而不伪造支撑/压力。
"""
import inspect

import pytest

from aistock_agent.agents.workers.rhythm_master import _build_rhythm_card
from aistock_agent.schemas.rhythm_master import MasterRhythmCard, RhythmEvidence


def _win():
    return type("W", (), {
        "events": [], "high_events": [], "source_missing": False,
        "calendar_uncovered": False,
    })()


def _card():
    evidence = RhythmEvidence(stage="rally")
    return MasterRhythmCard(
        basis_date="2026-09-04", target_date="2026-09-05",
        refresh_slot="after_close", evidence=evidence,
    )


def _rows(n: int, *, high, low):
    return [
        {"close": 3000.0, "amount": 100.0, "high": high, "low": low}
        for _ in range(n)
    ]


def test_build_rhythm_card_missing_high_low_returns_empty_and_trace():
    """high/low 全缺失：branches 为空，data_missing 含技术支撑/压力留痕。"""
    card = _build_rhythm_card(_card(), _win(), _rows(60, high=None, low=None))
    assert card["branches"] == []
    assert any("技术支撑/压力" in m for m in card["data_missing"])


def test_build_rhythm_card_normal_high_low_returns_branches():
    """high/low 有效：branches 非空（引擎正常生成技术点位）。"""
    card = _build_rhythm_card(_card(), _win(), _rows(60, high=3010.0, low=2990.0))
    assert isinstance(card["branches"], list)
    assert card["branches"]


def test_build_rhythm_card_includes_basis_data_date():
    rows = _rows(60, high=3010.0, low=2990.0)
    for r in rows:
        r["trade_date"] = "20260909"
    card = _build_rhythm_card(_card(), _win(), rows)
    assert card["basis_data_date"] == "20260909"


def test_build_rhythm_card_position_band_has_no_min_max():
    card = _build_rhythm_card(_card(), _win(), _rows(60, high=3010.0, low=2990.0))
    assert set(card["position_band"].keys()) == {"text"}
    assert card["conflict"] is False


def test_build_technical_branches_zero_amounts_falls_back_to_index_point():
    """amounts 全 0 → 成交额三档不可用，退化为指数点位三档并留痕（不产"放量（>0亿）"伪分支）。"""
    from aistock_agent.domain.rhythm.rhythm_engine import build_technical_branches

    missing: list[str] = []
    branches = build_technical_branches(
        closes=[3000.0 + i for i in range(30)],
        highs=[3100.0] * 30,
        lows=[2900.0] * 30,
        amounts=[0.0] * 30,
        data_missing=missing,
    )
    assert branches
    assert all(b["condition"]["indicator"] == "上证指数点位" for b in branches)
    assert any("成交额数据不可用" in m for m in missing)


def test_dead_fields_are_empty_and_documented_without_polluting_gaps():
    """已知空置字段：显式空 + 代码文档标注，但**不写入**对用户可见的缺失清单。

    两个字段的数据源均已接入（温度序列←sentiment 归档、事件窗口←事件日历），
    缺口在「字段未接线」（S4/S5）；该属架构说明，混进 data_missing 会让健康卡
    常驻一条无关提示，也与「降级信息不污染证据清单」的口径冲突。
    """
    from aistock_agent.agents.workers import rhythm_master as wm
    from aistock_agent.schemas.rhythm_master import MasterRhythmCard, RhythmEvidence

    card = MasterRhythmCard(
        basis_date="2026-09-11", target_date="2026-09-14", refresh_slot="after_close",
        evidence=RhythmEvidence(stage="ice", certainty="low"), synthesis=None,
        synthesis_available=False,
    )
    win = type("W", (), {"events": [], "source_missing": False,
                         "calendar_uncovered": False})()
    out = wm._build_rhythm_card(card, win, [])
    # 未接线的两个字段：显式空（不得静默渲染假数据）
    assert out["temperature_series"] == []
    assert out["event_window"] == []
    # 但不写进缺失清单：健康日不得因这两个字段出现常驻提示（G4 精神）
    assert not any("温度序列" in m or "事件窗口" in m for m in out["data_missing"])
    # 「已知空置」仍保留在代码文档中（G7）
    assert "temperature_series" in (wm._build_rhythm_card.__doc__ or "")


def test_next_event_anchor_counts_from_target_date_not_basis_date():
    """锚点「距今天数」以**目标交易日**为原点（该卡描述的那一天）。

    `basis_date` 自 2026-09-14 起表示证据日（K 线末日）；若仍用它作原点，
    盘前 / 午间档（证据日 = 上一交易日）的展示值会相对当天偏大。本用例锁定原点。
    """
    rows = _rows(60, high=3010.0, low=2990.0)
    for r in rows:
        r["trade_date"] = "20260911"  # 证据日（K 线末日）
    win = _win()
    win.events = [
        {"date": "2026-09-16", "title": "FOMC 议息", "importance": "high", "source": "L3"}
    ]
    card = MasterRhythmCard(
        basis_date="2026-09-11", target_date="2026-09-14",
        refresh_slot="morning", evidence=RhythmEvidence(stage="ebb"),
    )
    out = _build_rhythm_card(card, win, rows)
    anchor = out["next_event_anchor"]
    assert anchor is not None
    # 09-16 − 目标日 09-14 = 2 天；若误用证据日 09-11 则为 5 天
    assert anchor["days_until"] == 2
    assert anchor["note"] == "2 天后"


def _card_at(target_date: str, stage: str | None = "ebb") -> MasterRhythmCard:
    return MasterRhythmCard(
        basis_date="2026-09-16", target_date=target_date, refresh_slot="after_close",
        evidence=RhythmEvidence(stage=stage),  # type: ignore[arg-type]
    )


def test_card_event_window_and_hint_open_to_medium() -> None:
    """§5.1/§5.2：交割日（medium）必须进入 event_window 并可产出提示。"""
    win = _win()
    win.events = [{"date": "2026-09-18", "type": "delivery",
                   "title": "2026-09 股指期货交割日", "importance": "medium",
                   "source": "L1"}]
    out = _build_rhythm_card(_card_at("2026-09-17"), win, _rows(60, high=3010.0, low=2990.0))
    assert out["next_event_anchor"] is not None
    assert out["next_event_anchor"]["importance"] == "medium"
    assert out["next_event_anchor"]["note"] == "明日"
    assert out["event_window"] == [{"date": "2026-09-18", "type": "delivery",
                                    "title": "2026-09 股指期货交割日",
                                    "importance": "medium"}]
    assert "不改仓位倾向" in out["event_high_hint"]


def test_medium_event_does_not_change_position_text() -> None:
    """验收 3：只被看见不改数值——仅中级事件时仓位文案与"无事件"基线逐字相同。"""
    rows = _rows(60, high=3010.0, low=2990.0)
    baseline = _build_rhythm_card(_card_at("2026-09-17"), _win(), rows)
    win = _win()
    win.events = [{"date": "2026-09-18", "type": "delivery",
                   "title": "2026-09 股指期货交割日", "importance": "medium",
                   "source": "L1"}]
    out = _build_rhythm_card(_card_at("2026-09-17"), win, rows)
    assert out["position_band"]["text"] == baseline["position_band"]["text"]


def test_card_uncovered_calendar_reports_event_source_missing() -> None:
    """日历未覆盖目标日期时不得显示为"窗口内无事件"。

    该路径 EventWindow 恒为 events=[] 且 source_missing=False（见 event_calendar
    的年份越界 fail-close）。若只透出 source_missing，前端三态会落到第三态
    「未来 5 个交易日暂无已登记事件」——对同一天作出与日历网格相反的**事实断言**，
    而实际情况是"该维度数据不可得"。故须复用既有的 event_source_missing 布尔，
    使其如实为 True（不新增第四态）。
    """
    win = _win()
    win.calendar_uncovered = True
    assert win.source_missing is False and win.events == []
    out = _build_rhythm_card(_card_at("2027-01-04"), win, _rows(60, high=3010.0, low=2990.0))
    assert out["event_window"] == []
    assert out["event_source_missing"] is True


def test_card_exposes_phase_from_stage() -> None:
    """§5.6：卡片必须产出 phase（前端情绪周期块 v-if 依赖它）。"""
    rows = _rows(60, high=3010.0, low=2990.0)
    for stage in ("ice", "launch", "rally", "overheat", "ebb"):
        out = _build_rhythm_card(_card_at("2026-09-17", stage), _win(), rows)
        assert out["phase"] == stage


def test_card_phase_none_when_stage_missing() -> None:
    rows = _rows(60, high=3010.0, low=2990.0)
    out = _build_rhythm_card(_card_at("2026-09-17", None), _win(), rows)
    assert out["phase"] is None


def _win_with_highs(*dates: str):
    win = _win()
    highs = [{"date": d, "title": f"事件{d}", "importance": "high", "source": "L3"}
             for d in dates]
    win.events = list(highs)
    win.high_events = list(highs)
    return win


def test_branches_never_exceed_three_with_two_high_events() -> None:
    """§5.7：两个 high 事件不得产出 3(技术)+3+3=9 条分支。"""
    win = _win_with_highs("2026-09-18", "2026-09-21")
    out = _build_rhythm_card(_card_at("2026-09-17"), win, _rows(60, high=3010.0, low=2990.0))
    assert len(out["branches"]) <= 3


def test_branches_defer_event_node_without_user_facing_trace() -> None:
    """§5.7：技术分档优先占满条数上限时，事件节点让位不再向用户暴露实现细节。"""
    win = _win_with_highs("2026-09-18")
    out = _build_rhythm_card(_card_at("2026-09-17"), win, _rows(60, high=3010.0, low=2990.0))
    assert len(out["branches"]) == 3
    assert all(b["condition"]["kind"] == "interval" for b in out["branches"])
    assert not any("事件节点因分支预算" in m for m in out["data_missing"])


def test_branches_no_deferral_trace_when_event_out_of_branch_window() -> None:
    """终审 I2：首个高级事件超出事件分支窗口（交易日差 > 上限）时本就无分支产出，
    不得把它归因为"因分支预算未展示"（对外可见的错误归因）。"""
    from datetime import date as _date

    from aistock_agent.domain.rhythm.rhythm_engine import EVENT_BRANCH_MAX_D
    from aistock_agent.utils.date import trading_days_between

    target, event_date = "2026-09-14", "2026-09-18"
    d = trading_days_between(_date.fromisoformat(target), _date.fromisoformat(event_date))
    # 前置：该事件确实落在事件分支窗口之外（防 fixture 因节假日漂移而失去判别力）
    assert d is not None and d > EVENT_BRANCH_MAX_D
    win = _win_with_highs(event_date)
    out = _build_rhythm_card(_card_at(target), win, _rows(60, high=3010.0, low=2990.0))
    assert len(out["branches"]) == 3
    assert all(b["condition"]["kind"] == "interval" for b in out["branches"])
    assert not any("事件节点因分支预算" in m for m in out["data_missing"])


def test_branches_empty_normal_path_records_degradation_once() -> None:
    """§5.7：两个来源皆不可得（正常路径）→ branches=[] 且留痕，且只写一次。"""
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(), _rows(60, high=None, low=None))
    assert out["branches"] == []
    assert out["data_missing"].count("这次没有生成情景分支") == 1


def test_branches_event_only_source_used_when_technical_unavailable() -> None:
    """§5.7：技术分档不可用时才让位给事件三情景——两来源互斥，不并存。"""
    win = _win_with_highs("2026-09-18")
    out = _build_rhythm_card(_card_at("2026-09-17"), win, _rows(60, high=None, low=None))
    assert 0 < len(out["branches"]) <= 3
    assert all(b["condition"]["kind"] == "enum" for b in out["branches"])
    assert not any("事件节点因分支预算" in m for m in out["data_missing"])


def test_branches_exception_path_records_degradation_once(monkeypatch) -> None:
    """§5.7：分支生成异常 → branches=[] + 留痕，且不与正常路径重复写同一条。"""
    from aistock_agent.domain.rhythm import rhythm_engine

    def _boom(**_kwargs: object) -> list[dict[str, object]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(rhythm_engine, "build_technical_branches", _boom)
    out = _build_rhythm_card(_card_at("2026-09-17"), _win_with_highs("2026-09-18"),
                             _rows(60, high=3010.0, low=2990.0))
    assert out["branches"] == []
    assert out["data_missing"].count("这次没有生成情景分支") == 1


def test_reason_carries_mainline_strength_within_limit() -> None:
    """§5.10.4：溯源行须含板块名 + 强弱标记 + 超额 + 数据日，且整串不超 72 字上限。"""
    facts = {"state": "established", "name": "半导体", "strength": "strong",
             "excess": 6.12, "data_date": "2026-09-16", "attention": "ai_tech",
             "breakdown": None, "nav": None}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    reason = out["phase_evidence"]["reason"]
    assert "半导体" in reason and "·强" in reason and "+6.12pct" in reason
    assert "2026-09-16" in reason
    assert len(reason) <= 72


def test_reason_keeps_technical_conclusion_at_widened_cap() -> None:
    """§5.10.4 回归护栏：60 字上限会吃掉技术结论，72 字才容得下完整一句。

    长板块名（17 字）把整串推到 63 字，正好落在 (60, 72] 区间——这是唯一能区分
    "上限是 72 还是 60" 的构造。`assert len(reason) > 60` 是反回退护栏：一旦上限被
    改回 60，本串必被截短、尾部结论随之丢失，两条断言同时变红。
    """
    facts = {"state": "established",
             "name": "半导体设备材料与人工智能算力产业链", "strength": "strong",
             "excess": 6.12, "data_date": "2026-09-16", "attention": "ai_tech",
             "breakdown": None, "nav": None}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    reason = out["phase_evidence"]["reason"]
    assert len(reason) > 60
    assert reason.endswith("｜技术位数据不足")
    assert len(reason) <= 72


def test_reason_marks_weak_mainline() -> None:
    facts = {"state": "established", "name": "创新药", "strength": "weak",
             "excess": 1.2, "data_date": "2026-09-16", "attention": "all",
             "breakdown": None, "nav": None}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    assert "·弱" in out["phase_evidence"]["reason"]


def test_reason_marks_weak_when_strength_absent() -> None:
    """strength 缺失/未知 → 按 `·弱` 渲染：只有字面 "strong" 才标强。"""
    facts = {"state": "established", "name": "创新药", "excess": 1.2,
             "data_date": "2026-09-16", "attention": "all",
             "breakdown": None, "nav": None}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    assert "·弱" in out["phase_evidence"]["reason"]


def test_reason_prefixes_mainline_label() -> None:
    """溯源行 head 加方向标签前缀：`主线：AI硬件·液冷服务器（…）`。"""
    facts = {"state": "established", "name": "液冷服务器", "strength": "strong",
             "excess": 5.2, "data_date": "2026-09-16", "attention": "all",
             "breakdown": None, "nav": None, "mainline_label": "AI硬件"}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    reason = out["phase_evidence"]["reason"]
    assert reason.startswith("主线：AI硬件·液冷服务器（主线成立·强，")
    assert "+5.2pct" in reason and "2026-09-16" in reason
    assert len(reason) <= 72


def test_reason_dedupes_label_equal_to_name() -> None:
    """label 等于 name 时去重：不得出现 `半导体·半导体`。"""
    facts = {"state": "established", "name": "半导体", "strength": "strong",
             "excess": 6.12, "data_date": "2026-09-16", "attention": "all",
             "breakdown": None, "nav": None, "mainline_label": "半导体"}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    reason = out["phase_evidence"]["reason"]
    assert reason.startswith("主线：半导体（主线成立·")
    assert "半导体·半导体" not in reason


def test_reason_longest_label_plus_board_within_cap() -> None:
    """最坏组合（长板块名 + 方向标签）仍在 72 字上限内。"""
    facts = {"state": "established", "name": "通信网络设备及器件", "strength": "strong",
             "excess": 3.4, "data_date": "2026-09-16", "attention": "all",
             "breakdown": None, "nav": None, "mainline_label": "AI硬件"}
    out = _build_rhythm_card(_card_at("2026-09-17"), _win(),
                             _rows(60, high=3010.0, low=2990.0), facts)
    reason = out["phase_evidence"]["reason"]
    assert reason.startswith("主线：AI硬件·通信网络设备及器件（主线成立·强，")
    assert len(reason) <= 72


def _card_with_position(index: int, gate_blocked: bool) -> MasterRhythmCard:
    """构造带档位与账本的卡（分支接档位 spec §7 的输入面）。"""
    from aistock_agent.schemas.rhythm_master import LedgerItem, PositionBand, PositionLedger

    items = [
        LedgerItem(key=k, value_text="-", judgement="-", effect="-", status="missing")
        for k in ("trend", "mainline", "event", "breadth")
    ]
    ledger = PositionLedger(items=items, final_index=index, gate_blocked=gate_blocked)
    position = PositionBand(text="空仓观望", action="hold", direction="neutral", index=index)
    return MasterRhythmCard(
        basis_date="2026-09-16", target_date="2026-09-17", refresh_slot="after_close",
        evidence=RhythmEvidence(stage="ebb", position=position, position_ledger=ledger),
    )


def test_worker_passes_position_index_and_gate_to_branches() -> None:
    """H10 接线：worker 必须把 from_index / gate_blocked 传给分支构造。

    0 档 + 闸门命中时 bullish 分支不得写「加仓」——这是「分支承诺系统自身
    不会执行的动作」的回归防线（因果输出 spec §7.2）。
    """
    out = _build_rhythm_card(
        _card_with_position(0, True), _win(), _rows(60, high=3010.0, low=2990.0)
    )
    actions = [b["position_action"] for b in out["branches"]]
    assert actions
    bulls = [a for a in actions if a["direction"] == "add"]
    assert bulls and all(a["blocked_by_gate"] is True for a in bulls)
    assert all(a["from_index"] == 0 for a in actions)
    assert all("成" not in a["change"] for a in actions)


def test_worker_passes_position_index_without_gate() -> None:
    """无闸门时同理：分支从 2 档出发，bullish 走到 4 档而不是静态「+2 成」。"""
    out = _build_rhythm_card(
        _card_with_position(2, False), _win(), _rows(60, high=3010.0, low=2990.0)
    )
    bulls = [
        b["position_action"] for b in out["branches"]
        if b["position_action"]["direction"] == "add"
    ]
    assert bulls and all(a["from_index"] == 2 and a["to_index"] == 4 for a in bulls)
    assert all(a["change"] == "+2 档" for a in bulls)


def test_no_budget_jargon_in_data_missing():
    """分支预算属实现细节，不得作为 data_missing 上屏（spec §11-5）。"""
    from aistock_agent.agents.workers import rhythm_master as rm

    source = inspect.getsource(rm)
    assert "分支预算" not in source


def test_dense_band_wired_into_branches_when_enabled(monkeypatch):
    """flag=True：清洗后的 dense_band 结果作为 dense_support/dense_pressure 传入
    build_technical_branches，并被引擎用于生成支撑/压力分支（端到端接入，不再走旧极值法）。"""
    from aistock_agent.agents.workers import rhythm_master as wm
    from aistock_agent.config import settings
    from aistock_agent.domain.rhythm import rhythm_engine

    monkeypatch.setattr(settings, "rhythm_dense_band_enabled", True)
    monkeypatch.setattr(wm, "dense_band", lambda *a, **k: (2900.0, 3100.0, 5, False))

    captured: dict[str, object] = {}
    real = rhythm_engine.build_technical_branches

    def _spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(rhythm_engine, "build_technical_branches", _spy)

    # amount=0 → 成交额不可用 → 走点位 fallback 分支，neutral 区间直接反映支撑/压力
    rows = _rows(60, high=3010.0, low=2990.0)
    for r in rows:
        r["amount"] = 0.0
    out = _build_rhythm_card(_card(), _win(), rows)

    assert captured["dense_support"] == 2900.0
    assert captured["dense_pressure"] == 3100.0
    by_dir = {b["conclusion"]["direction"]: b for b in out["branches"]}
    assert by_dir["neutral"]["conclusion"]["range"] == "2900.00-3100.00"


def test_dense_band_not_called_and_none_passed_when_disabled(monkeypatch):
    """flag=False：零回归——不调用 dense_band，且 dense_support/dense_pressure 均为 None
    （引擎回退旧极值法，行为与历史一致）。"""
    from aistock_agent.agents.workers import rhythm_master as wm
    from aistock_agent.config import settings
    from aistock_agent.domain.rhythm import rhythm_engine

    monkeypatch.setattr(settings, "rhythm_dense_band_enabled", False)

    def _boom(*_a, **_k):
        raise AssertionError("dense_band 在 flag=False 时不应被调用")

    monkeypatch.setattr(wm, "dense_band", _boom)

    captured: dict[str, object] = {}
    real = rhythm_engine.build_technical_branches

    def _spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(rhythm_engine, "build_technical_branches", _spy)
    _build_rhythm_card(_card(), _win(), _rows(60, high=3010.0, low=2990.0))

    assert captured.get("dense_support") is None
    assert captured.get("dense_pressure") is None


def test_dense_band_insufficient_falls_back_to_none(monkeypatch):
    """flag=True 但 dense_band 返回 insufficient=True：不传带值，回退旧极值法（不产伪带）。"""
    from aistock_agent.agents.workers import rhythm_master as wm
    from aistock_agent.config import settings
    from aistock_agent.domain.rhythm import rhythm_engine

    monkeypatch.setattr(settings, "rhythm_dense_band_enabled", True)
    monkeypatch.setattr(wm, "dense_band", lambda *a, **k: (None, None, 0, True))

    captured: dict[str, object] = {}
    real = rhythm_engine.build_technical_branches

    def _spy(**kwargs):
        captured.update(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(rhythm_engine, "build_technical_branches", _spy)
    _build_rhythm_card(_card(), _win(), _rows(60, high=3010.0, low=2990.0))

    assert captured.get("dense_support") is None
    assert captured.get("dense_pressure") is None


def test_dense_band_receives_none_free_aligned_arrays(monkeypatch):
    """flag=True：high/low 的 None 行按 index 剔除，传给 dense_band 的
    closes/highs/lows 等长且不含 None（满足 list[float] 契约）。"""
    from aistock_agent.agents.workers import rhythm_master as wm
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "rhythm_dense_band_enabled", True)
    captured: dict[str, list] = {}

    def _fake(*args, **kwargs):
        captured["closes"], captured["highs"], captured["lows"] = args[0], args[1], args[2]
        return (None, None, 0, True)

    monkeypatch.setattr(wm, "dense_band", _fake)
    rows = _rows(60, high=3010.0, low=2990.0)
    rows[0]["high"] = None
    rows[1]["low"] = None
    _build_rhythm_card(_card(), _win(), rows)

    assert all(h is not None for h in captured["highs"])
    assert all(v is not None for v in captured["lows"])
    assert len(captured["closes"]) == len(captured["highs"]) == len(captured["lows"]) == 58


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
