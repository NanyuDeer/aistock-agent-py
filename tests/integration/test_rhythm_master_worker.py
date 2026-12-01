"""rhythm_master worker 集成测试（三时点语义 + 落盘 + 降级）。"""
import json
import logging
from datetime import date as date_cls
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.agents.workers import rhythm_master as worker_mod
from aistock_agent.agents.workers.rhythm_master import _build_rhythm_card as wm_build
from aistock_agent.agents.workers.rhythm_master import run
from aistock_agent.utils.date import prev_trading_day

_ARCHIVE = "aistock_agent.agents.workers.rhythm_master.sentiment_archive_dir"


@pytest.fixture
def temp_sentiment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(worker_mod, "sentiment_archive_dir", tmp_path)
    (tmp_path / "2026-08-28.json").write_text(
        json.dumps(
            {
                "date": "2026-08-28",
                "score": 40.0,
                "level": "低迷",
                "ice": {"is_ice": False, "consecutive_ice_days": 0},
                "cycle_phase": "warm_up",
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def _kline_rows() -> list[dict]:
    base = 3000.0
    rows = []
    for i in range(130):  # ≥65：ma_breadth 需 MA60（前 101 行日期钳位到 08-01，仅用于 bar 数）
        c = base + i * 1.0 + (i % 3)
        rows.append(
            {
                "trade_date": f"2026-08-{max(1, 28 - (129 - i)):02d}",
                "open": c - 1,
                "high": c + 2,
                "low": c - 2,
                "close": c,
                "pct_chg": 0.1,
                "vol": 100,
                "amount": 120.0,
            }
        )
    return rows


@pytest.fixture
def mock_api(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    api = AsyncMock()
    api.get_index_kline = AsyncMock(return_value=_kline_rows())
    api.get_fear_greed = AsyncMock(
        return_value={
            "index": 55.0,
            "label": "中性",
            "indicators": [],
            "history": {"dates": [], "scores": []},
        }
    )
    api.get_calendar_events = AsyncMock(return_value=[])
    api.get_event_entities = AsyncMock(return_value=[])
    api.get_ths_index_map = AsyncMock(return_value=[])  # 未接线 → 主线 unavailable
    api.get_close_snapshot = AsyncMock(
        return_value={"breadth": {"total_count": 100, "advance_count": 60}}
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    api.get_rhythm_report = AsyncMock(return_value=None)
    # 盘中快照：默认不可用（midday 不得因此改档），且归档目录重定向到不存在路径，
    # 避免本地 docs/agent-outputs/intraday 的真实文件污染断言。
    api.get_intraday_sectors = AsyncMock(return_value=None)
    monkeypatch.setattr(
        worker_mod.intraday_archive, "archive_dir", Path("__no_intraday_archive__")
    )
    monkeypatch.setattr(worker_mod, "node_api", api)
    # load_event_timeline 内部绑定的是 event_timeline 模块的 node_api 引用，
    # 需一并替换，否则会打到真实 NodeApiClient（数据源"未接"语义分叉）。
    from aistock_agent.domain.event import event_calendar as event_calendar_mod
    from aistock_agent.domain.event import event_timeline as event_timeline_mod

    monkeypatch.setattr(event_calendar_mod, "node_api", api)
    monkeypatch.setattr(event_timeline_mod, "node_api", api)
    return api


@pytest.fixture
def mock_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_mod, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(worker_mod, "validate_synthesis", AsyncMock(return_value=False))


@pytest.mark.asyncio
async def test_after_close_full_compose_and_persist(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    assert "final_response" in out
    # 落盘：target_date=下一交易日、refresh_slot=after_close、user_id=refresh_slot
    call = mock_api.save_analysis_report.call_args
    assert call is not None
    kw = call.kwargs or (call.args[0] if call.args else {})
    report_date = kw.get("report_date")
    assert report_date and report_date > "2026-08-28"
    assert kw.get("user_id") == "after_close"
    content = kw["content"]
    assert content["refresh_slot"] == "after_close"
    assert content["target_date"] == report_date
    assert content["basis_date"] == "2026-08-28"
    assert "rhythm_card" in content
    # A1：mock 的 index-map 为空 → 候选全部「代码未命中」，主线不可用须如实留痕
    assert any("主线板块不够用" in m for m in content["rhythm_card"]["data_missing"])
    # I1：无 high 事件时 event_high_hint 为空串（前端 v-if 不渲染）。
    # 冻结：当前无键恒真（Task 2）；Task 10 后恒产键且空仍真，无需再改。
    assert content["rhythm_card"].get("event_high_hint", "") == ""


@pytest.mark.asyncio
async def test_after_close_event_high_hint_present(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """I1（验收 3）：16:05 基准卡存在 high 事件时写入 event_high_hint（与增量同文案）。"""
    mock_api.get_event_entities.return_value = [
        {
            "title": "英伟达财报",
            "event_start_time": "2026-08-31",
            "source_type": "manual",
        },
    ]
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    assert "final_response" in out
    call = mock_api.save_analysis_report.call_args
    assert call is not None
    content = call.kwargs["content"]
    hint = content["rhythm_card"]["event_high_hint"]
    assert isinstance(hint, str) and "英伟达财报" in hint


@pytest.mark.asyncio
async def test_morning_inherits_base_no_recompose(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    base_content = {
        "target_date": "2026-08-31",
        "basis_date": "2026-08-28",
        "refresh_slot": "after_close",
        "evidence": {"stage": "rally", "stage_reason": "收盘基准：主升"},
        "rhythm_card": {
            "score": 60.0,
            "level": "active",
            "position_band": {"text": "6~8 成，顺势持有"},
            "branches": [],
            "data_missing": [],
        },
    }
    mock_api.get_rhythm_report.return_value = {
        "content": base_content,
        "refresh_slot": "after_close",
    }
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "morning", "report_date": "2026-08-31"}
    )
    call = mock_api.save_analysis_report.call_args
    assert call is not None
    content = call.kwargs["content"]
    assert content["refresh_slot"] == "morning"
    # 主档位沿用 16:05 基准 stage（禁止重合成），score 由 STAGE_TO_LEVEL 确定性派生
    assert content["rhythm_card"]["score"] == 60.0
    assert content["target_date"] == "2026-08-31"


@pytest.mark.asyncio
async def test_midday_inherits_basis_position_without_recompute(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """12:30 仓位必须沿用收盘基准，不得用前一交易日 K 线重算（单一真相源）。

    2026-11-04：midday 的档位来自 after_close 基准卡，仓位序号/账本随档位一起继承。
    旧基准卡（本例）无 position_index → 序号为 null（前端灰格），只回放继承文案，
    **不得本地重算**——否则同日三时点各有一套仓位（本用例原断言「d=0 封顶轻仓」
    正是被删除的那套算法）。d=0 封顶语义仍由 after_close 的 derive_position_index 承担。
    §5.7 分支预算（≤3）由技术三档整体占满：事件情景让位，不产出 event_ref 分支，仅留痕。
    """
    mock_api.get_rhythm_report.return_value = {
        "content": {
            "target_date": "2026-08-31",
            "basis_date": "2026-08-28",
            "refresh_slot": "after_close",
            "evidence": {"stage": "rally", "stage_reason": "收盘基准：主升"},
            "rhythm_card": {
                "score": 60.0, "level": "active",
                "position_band": {"text": "建议仓位：七成~八成"},
                "branches": [], "event_window": [],
            },
        }
    }
    mock_api.get_event_entities.return_value = [
        {
            "title": "英伟达财报",
            "event_start_time": "2026-08-31",
            "source_type": "manual",
        },
    ]
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "midday", "report_date": "2026-08-31"}
    )
    call = mock_api.save_analysis_report.call_args
    assert call is not None
    content = call.kwargs["content"]
    assert content["refresh_slot"] == "midday"
    # 主档位沿用收盘基准 stage（rally），score 由 STAGE_TO_LEVEL 确定性派生
    assert content["rhythm_card"]["score"] == 60.0
    rhythm_card = content["rhythm_card"]
    # 旧基准卡无 position_index → 不猜序号，只回放继承文案
    assert rhythm_card["position_index"] is None
    assert rhythm_card["position_ledger"] is None
    # midday 盘中快照不可用（fixture 默认 None）→ 档位不修正，来源如实标注
    assert rhythm_card["position_source"] == "intraday_unavailable"
    assert "盘中数据不可用，仓位这次没有跟着改" in rhythm_card["data_missing"]
    # 因子恒落库（spec §4.4）：不可用时字段存在且为 null
    factors = rhythm_card["phase_evidence"]["intraday_factors"]
    assert factors is not None
    assert factors["intr_close"] is None and factors["intr_pct"] is None
    assert factors["intr_ratio"] is None and factors["intr_ma20"] is None
    assert factors["mainline_pct"] is None and factors["triggered_rules"] == []
    assert factors["threshold_version"]
    assert rhythm_card["position_band"]["text"] == "建议仓位：七成~八成"
    # evidence 与 rhythm_card 同源：档位不可用时 position 也必须为空（不伪造 band）
    assert content["evidence"]["position"] is None
    assert content["evidence"]["position_ledger"] is None
    # 2026-12-01 决策 B：预判块只出事件情景（enum）。旧断言「技术三档占满、事件让位」
    # 已随技术分支下线一并失效——本用例真正要测的是档位继承，分支形态只需确认是事件分支。
    branches = rhythm_card["branches"]
    assert branches and all(b["condition"]["kind"] == "enum" for b in branches)
    assert all("event_ref" in b for b in branches)


@pytest.mark.asyncio
async def test_worker_top_level_degrade(
    temp_sentiment: Path, mock_llm: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """数据全失败 → 仍产降级卡（缺失标注 + 模板叙事），不抛异常（§10/§7.2）。"""
    api = AsyncMock()
    api.get_index_kline = AsyncMock(return_value=None)
    api.get_fear_greed = AsyncMock(return_value=None)
    api.get_calendar_events = AsyncMock(return_value=None)
    api.get_event_entities = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    monkeypatch.setattr(worker_mod, "node_api", api)
    from aistock_agent.domain.event import event_calendar as event_calendar_mod
    from aistock_agent.domain.event import event_timeline as event_timeline_mod

    monkeypatch.setattr(event_calendar_mod, "node_api", api)
    monkeypatch.setattr(event_timeline_mod, "node_api", api)
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    assert "final_response" in out
    call = api.save_analysis_report.call_args
    assert call is not None
    content = call.kwargs["content"]
    missing = content["rhythm_card"]["data_missing"]
    assert "指数K线不足" in missing
    # 事件源缺失由卡片 `event_source_missing` 布尔字段如实承载（日历接口不可用）
    assert content["rhythm_card"]["event_source_missing"] is True


@pytest.mark.asyncio
async def test_after_close_ma_breadth_insufficient_marks_missing(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """detect_breakdown：kline=60 根 < 65 → insufficient → data_missing 标注 + technical 佐证。"""
    mock_api.get_index_kline = AsyncMock(return_value=_kline_rows()[:60])
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    assert "final_response" in out
    call = mock_api.save_analysis_report.call_args
    assert call is not None
    card = call.kwargs["content"]["rhythm_card"]
    assert "MA 技术位数据不足" in card["data_missing"]
    tech = card["phase_evidence"]["technical"]
    assert tech["insufficient"] is True


@pytest.mark.asyncio
async def test_conflict_uses_pre_tech_phase(
    temp_sentiment: Path, mock_api: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C2：conflict 检测器尚未接线，断言未接线的真实行为（恒定 False、无 detail）。"""
    # conflict 检测器尚未接线（spec §1.2 #11 / §7 S6）：卡片 conflict 恒 False，
    # 且不产出 conflict_detail。此处断言「未接线的真实行为」，不得断言未实现字段。
    with (
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
    ):
        card, _, _, _, _, _ = await worker_mod._compose_card("2026-08-28", "after_close")
    out = wm_build(card, type("W", (), {"events": [], "source_missing": False})(), [])
    assert out["conflict"] is False
    assert "conflict_detail" not in out


@pytest.mark.asyncio
async def test_after_close_card_includes_next_event_anchor_when_high_event(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None,
) -> None:
    mock_api.get_event_entities = AsyncMock(return_value=[
        {"title": "FOMC 议息", "event_start_time": "2026-08-31T22:00:00",
         "source_type": "calendar"},
    ])
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    content = json.loads(out["final_response"])
    anchor = content["rhythm_card"]["next_event_anchor"]
    assert anchor is not None
    assert anchor["title"] == "FOMC 议息"
    # D7：08-28 收盘基准卡 target_date=08-31（下一交易日），事件日同为 08-31 → 交易日差 0
    assert anchor["days_until"] == 0
    assert anchor["note"] == "今日"


@pytest.mark.asyncio
async def test_morning_delta_refreshes_anchor(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None,
) -> None:
    mock_api.get_rhythm_report = AsyncMock(return_value={
        "content": {
            "target_date": "2026-08-31", "basis_date": "2026-08-28",
            "refresh_slot": "after_close",
            "rhythm_card": {
                "score": 60.0, "level": "active",
                "position_band": {"text": "6~8 成"},
                "branches": [], "event_window": [],
            },
        }
    })
    mock_api.get_event_entities = AsyncMock(return_value=[
        {"title": "FOMC 议息", "event_start_time": "2026-08-31T22:00:00",
         "source_type": "calendar"},
    ])
    out = await run(
        {"trigger_source": "scheduler", "refresh_slot": "morning", "report_date": "2026-08-31"}
    )
    content = json.loads(out["final_response"])
    anchor = content["rhythm_card"]["next_event_anchor"]
    assert anchor is not None and anchor["title"] == "FOMC 议息"


@pytest.mark.asyncio
async def test_morning_inherits_after_close_main_level(
    temp_sentiment: Path, mock_api: AsyncMock,
) -> None:
    # 基准卡存在且 stage=ice
    mock_api.get_rhythm_report = AsyncMock(return_value={
        "content": {"evidence": {"stage": "ice", "stage_reason": "宽度收缩"},
                    "basis_date": "2026-08-28"}
    })
    with (
        patch.object(worker_mod, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(worker_mod, "validate_synthesis", return_value=False),
    ):
        out = await run(
            {"trigger_source": "scheduler", "refresh_slot": "morning", "report_date": "2026-08-28"}
        )
    content = json.loads(out["final_response"])
    assert content["evidence"]["stage"] == "ice"
    assert content["rhythm_card"]["level"] == "ice"
    assert content["rhythm_card"]["score"] == 0
    assert "沿用收盘判断" in content["evidence"]["stage_reason"]
    # G9：基准卡必须按 (运行日, after_close) 精确读取一次
    mock_api.get_rhythm_report.assert_awaited_once_with("2026-08-28", "after_close")


@pytest.mark.asyncio
async def test_degraded_model_not_polluting_evidence(
    temp_sentiment: Path, mock_api: AsyncMock, caplog: pytest.LogCaptureFixture,
) -> None:
    # synthesis 恒失败 → 断言降级标记不写入 evidence/rhythm_card 的 data_missing
    caplog.set_level(logging.WARNING, logger="aistock_agent.agents.workers.rhythm_master")
    monkey_event = type("W", (), {"events": [], "high_events": [], "source_missing": False})()
    from unittest.mock import patch

    import aistock_agent.agents.workers.rhythm_master as wm

    with patch.object(wm, "load_event_timeline", AsyncMock(return_value=monkey_event)), \
         patch.object(wm, "run_synthesis", AsyncMock(return_value=None)), \
         patch.object(wm, "validate_synthesis", return_value=False):
        out = await run({"trigger_source": "scheduler", "refresh_slot": "after_close",
                         "report_date": "2026-08-28"})
    content = json.loads(out["final_response"])
    assert content["synthesis_available"] is False
    assert "研研判暂不可用" not in content["evidence"]["data_missing"]
    assert "研研判暂不可用" not in content["rhythm_card"]["data_missing"]
    assert "degraded_reasons" not in content
    assert any("rhythm_master.degraded" in r.getMessage() for r in caplog.records)


def _flat_kline_rows() -> list[dict]:
    """横盘 K 线（复现 X2 的「证据中性」条件）。

    横盘时 `_trend_score` 走 `c > ma20` 为假的 `-0.5` 分支；量能比 1.0 → 0；
    情绪序列为空 → 0；fg=55 → 0；宽度 0.6 → +1.0 → score = +0.5：
    rally(≥3) / launch(≥1 且 trend≥0.5) / ice(≤-2) / overheat(需 hot_sentiment)
    / ebb(≤-0.5) **全部不命中** → 落 detect_stage 兜底 2（stage=None）。
    """
    rows = []
    for i in range(130):
        c = 3000.0
        rows.append(
            {
                "trade_date": f"2026-08-{max(1, 28 - (129 - i)):02d}",
                "open": c,
                "high": c + 1,
                "low": c - 1,
                "close": c,
                "pct_chg": 0.0,
                "vol": 100,
                "amount": 120.0,
            }
        )
    return rows


@pytest.mark.asyncio
async def test_after_close_inherits_prev_trading_day_stage_when_neutral(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """X2：证据中性时沿用前一交易日主阶段，热度轴恢复（不再 stage=None）。"""
    mock_api.get_index_kline.return_value = _flat_kline_rows()
    mock_api.get_rhythm_report = AsyncMock(
        return_value={
            "content": {
                "basis_date": "2026-08-27",
                "evidence": {"stage": "ebb", "stage_reason": "温度回落/量能转弱，退潮"},
            }
        }
    )
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    content = mock_api.save_analysis_report.call_args.kwargs["content"]
    # 阶段沿用（detect_stage 兜底 1 生效）
    assert content["evidence"]["stage"] == "ebb"
    assert content["evidence"]["stage_reason"] == "沿用前阶段（证据中性）"
    # 热度轴恢复：score/level 只由 stage 派生（09-18 硬约束 6）
    assert content["rhythm_card"]["phase"] == "ebb"
    assert content["rhythm_card"]["level"] is not None
    assert content["rhythm_card"]["score"] is not None
    # 取的是「前一交易日 + after_close」卡
    assert mock_api.get_rhythm_report.call_count == 1
    assert mock_api.get_rhythm_report.call_args.args[0] == prev_trading_day(
        date_cls.fromisoformat("2026-08-28")
    ).isoformat()
    assert mock_api.get_rhythm_report.call_args.args[1] == "after_close"
    # 成功沿用 → 不写降级留痕
    assert not any("上一交易日的收盘卡" in m for m in content["evidence"]["data_missing"])


@pytest.mark.asyncio
async def test_after_close_notes_fetch_failure_when_prev_card_missing(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """前卡取不到 + 本地无阶段可归 → 留痕且保持现行为（stage 仍 None）。"""
    mock_api.get_index_kline.return_value = _flat_kline_rows()
    mock_api.get_rhythm_report = AsyncMock(return_value=None)
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    content = mock_api.save_analysis_report.call_args.kwargs["content"]
    assert content["evidence"]["stage"] is None
    assert any(
        "上一交易日的收盘卡没读到" in m for m in content["evidence"]["data_missing"]
    )
    assert content["rhythm_card"]["level"] is None  # 观行为不变


@pytest.mark.asyncio
async def test_after_close_notes_invalid_prev_stage(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """前卡存在但主阶段越界 → 越界拒绝（不沿用）+ 与「读取失败」区分留痕（硬约束 12）。"""
    mock_api.get_index_kline.return_value = _flat_kline_rows()
    mock_api.get_rhythm_report = AsyncMock(
        return_value={"content": {"basis_date": "2026-08-27", "evidence": {"stage": "boom"}}}
    )
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    content = mock_api.save_analysis_report.call_args.kwargs["content"]
    assert content["evidence"]["stage"] is None
    assert any(
        "上一交易日的收盘卡没有有效阶段" in m for m in content["evidence"]["data_missing"]
    )


@pytest.mark.asyncio
async def test_after_close_no_note_when_stage_locally_decided(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """本地能定阶段（非中性）→ 不产生「前一交易日基准卡」常驻噪音（09-14 裁决）。"""
    mock_api.get_rhythm_report = AsyncMock(return_value=None)  # 默认 _kline_rows 为上行趋势
    await run(
        {"trigger_source": "scheduler", "refresh_slot": "after_close", "report_date": "2026-08-28"}
    )
    content = mock_api.save_analysis_report.call_args.kwargs["content"]
    assert content["evidence"]["stage"] is not None
    assert not any("上一交易日的收盘卡" in m for m in content["evidence"]["data_missing"])


def test_near_window_end_date_trading_days():
    """event_window_near_end_date（裁决 C4）：工作日内 → 近窗口末日非 None。

    NEAR_HINT_DAYS=5（add_trading_days 不含当日向后推 5 个交易日）；精确值现场核验：
    2026-09-21 起 5 个交易日 = 2026-09-29（09-28 为节假日跳过）。
    """
    from aistock_agent.agents.workers.rhythm_master import _near_window_end_date

    assert _near_window_end_date("2026-09-21") == "2026-09-29"


def test_near_window_end_date_cross_year_null():
    """2026-12-28 起 5 交易日越出 chinese_calendar 覆盖（CALENDAR_MAX_YEAR=2026）→ None。"""
    from aistock_agent.agents.workers.rhythm_master import _near_window_end_date

    assert _near_window_end_date("2026-12-28") is None


@pytest.mark.asyncio
async def test_midday_card_notes_are_not_null(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run() 全链：影子的两条 note 必须非空。

    变异验证：把 `run()` 里 `thermal_limit_down` 改成传 None，本条会红、其余全绿——
    因为 `_market_thermal_note` 对 limit_down 为 None 时返回 None，卡上只剩
    score/band、note 静默消失，不报错也无告警。这是本批唯一给人看的字段。
    """
    monkeypatch.setattr(worker_mod.thermal_archive, "persist_thermal", lambda *a, **k: None)
    monkeypatch.setattr(
        worker_mod.thermal_archive, "load_previous_score", lambda *a, **k: None
    )
    mock_api.get_rhythm_report.return_value = {
        "content": {
            "target_date": "2026-09-01",
            "basis_date": "2026-08-31",
            "refresh_slot": "after_close",
            "evidence": {"stage": "rally", "stage_reason": "收盘基准：主升"},
            "rhythm_card": {
                "score": 60.0, "level": "active",
                "position_band": {"text": "建议仓位：七成~八成"},
                "branches": [], "event_window": [],
            },
        }
    }
    mock_api.get_intraday_sectors.return_value = {
        "indexes": [
            {"code": "000300", "name": "沪深300", "pct_chg": 0.1, "close": 4000.0},
            {"code": "000001", "name": "上证指数", "close": 3300.0, "pct_chg": -0.3},
        ],
        "breadth": {
            "advance_ratio": 0.55,
            "total_count": 100,
            "advance_count": 55,
            "limit_down_count": 18,
        },
        "main_force": {
            "net_yuan": -557.0 * 1e8,
            "history_yuan": [-38.0e8] * 19 + [-90.0e8],
        },
        "availability": {"state": "available"},
    }

    await run(
        {"trigger_source": "scheduler", "refresh_slot": "midday", "report_date": "2026-09-01"}
    )
    content = mock_api.save_analysis_report.call_args.kwargs["content"]
    card = content["rhythm_card"]

    thermal = card["market_thermal"]
    assert thermal is not None
    assert thermal["note"] == "上涨占比 55.0%、跌停 18 家、量价配合 50"
    assert thermal["wired_to_position"] is False
    force = card["force"]
    assert force is not None and force["note"] is not None
    assert "主力 -557 亿" in force["note"]
    assert force["wired_to_position"] is False
