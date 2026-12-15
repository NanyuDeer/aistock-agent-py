"""V1-M3 A7：morning 解释性引用不改变任何仓位产物。

三块：
1. `judgment_ref` 的准入/校验拒绝矩阵（strict 正例 + 五种拒绝）
2. 引擎 36 组矩阵：同一输入两次调用逐字段相同（引用不进引擎入参）
3. `rhythm_master.run` 双跑：morning 的「正常继承」与「缺基准重算」两条路径，
   只切换研判引用，比较 position_index / position_band.text / 完整 position_ledger
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from aistock_agent.agents.workers import rhythm_master as worker_mod
from aistock_agent.agents.workers.rhythm_master import run
from aistock_agent.domain.rhythm import rhythm_engine as engine
from aistock_agent.domain.rhythm.judgment_ref import (
    EXPLANATION_REF_SCHEMA,
    build_explanation_ref,
)
from aistock_agent.domain.top_level.market_insight_shadow import (
    ReadabilityProof,
    StateFacts,
    row_version,
    run_shadow,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

V1M2 = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"


# ---------------- 引用拒绝矩阵 ----------------


def _v1m2_raw() -> dict[str, Any]:
    return json.loads((V1M2 / "state_daily.json").read_text(encoding="utf-8"))


def _v1m2_case() -> CaseEnvelope:
    return CaseEnvelope.model_validate(json.loads((V1M2 / "case.json").read_text(encoding="utf-8")))


def _v1m2_slot(name: str) -> SlotEnvelope:
    return SlotEnvelope.model_validate(json.loads((V1M2 / name).read_text(encoding="utf-8")))


def _exported() -> datetime:
    meta = json.loads((V1M2 / "fixture_meta.json").read_text(encoding="utf-8"))
    return datetime.fromisoformat(meta["exported_at"])


def _strict_snapshot() -> dict[str, Any]:
    """构造一个 strict 快照（synthetic）：行 15:55 算出，15:58 有可读证明。"""
    row = copy.deepcopy(_v1m2_raw())
    row["computed_at"] = "2026-12-09T15:55:00+08:00"
    facts = StateFacts.from_payload(row)
    assert facts is not None
    proof = ReadabilityProof(
        row_version_id=row_version(facts),
        readable_at=datetime.fromisoformat("2026-12-09T15:58:00+08:00"),
        source="synthetic-archive",
    )
    run = run_shadow(
        row,
        case=_v1m2_case(),
        slot=_v1m2_slot("slot_strict_1600.json"),
        exported_at=_exported(),
        readability_proof=proof,
        fixture_kind="synthetic",
    )
    assert run.mode == "strict"
    return json.loads(json.dumps(run.replay.snapshot.model_dump(mode="json")))


def _payload() -> dict[str, Any]:
    return _strict_snapshot()


def _morning_ctx(target: str = "2026-12-10", anchor: str = "2026-12-09",
                 run_date: str | None = None, horizon: str = "1d") -> dict[str, Any]:
    """冻结的 morning 消费截面：D 的 daily_chain 研判，D+1 的 morning 读它。"""
    run_date = run_date or target
    return {
        "morning_case": {
            "case_id": f"case_{anchor.replace('-', '')}_rhythm_master_market_ALL_{horizon}",
            "profile": "rhythm_master",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": anchor, "horizon": horizon,
            "baseline": "前一交易日收盘", "trigger": "scheduled_review",
            "created_at": f"{anchor}T18:30:00+08:00",
        },
        "morning_slot": {
            "case_id": f"case_{anchor.replace('-', '')}_rhythm_master_market_ALL_{horizon}",
            "slot": "morning", "run_date": run_date, "target_date": target,
            "as_of": f"{run_date}T09:05:00+08:00",
            "started_at": f"{run_date}T09:05:30+08:00", "backfilled": True,
            "data_cutoff": f"{run_date}T09:05:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": f"{run_date}T09:30:00+08:00",
            "expected_judgment_refs": [], "available_judgments": [],
            "judgment_reads": [], "rerun_count": 0,
        },
    }


def _morning_ctx(target: str = "2026-12-10", anchor: str = "2026-12-09",
                 run_date: str | None = None, horizon: str = "1d") -> dict[str, Any]:
    """冻结的 morning 消费截面：D 的 daily_chain 研判，D+1 的 morning 读它。"""
    run_date = run_date or target
    return {
        "morning_case": {
            "case_id": f"case_{anchor.replace('-', '')}_rhythm_master_market_ALL_{horizon}",
            "profile": "rhythm_master",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": anchor, "horizon": horizon,
            "baseline": "前一交易日收盘", "trigger": "scheduled_review",
            "created_at": f"{anchor}T18:30:00+08:00",
        },
        "morning_slot": {
            "case_id": f"case_{anchor.replace('-', '')}_rhythm_master_market_ALL_{horizon}",
            "slot": "morning", "run_date": run_date, "target_date": target,
            "as_of": f"{run_date}T09:05:00+08:00",
            "started_at": f"{run_date}T09:05:30+08:00", "backfilled": True,
            "data_cutoff": f"{run_date}T09:05:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": f"{run_date}T09:30:00+08:00",
            "expected_judgment_refs": [], "available_judgments": [],
            "judgment_reads": [], "rerun_count": 0,
        },
    }


def test_strict_synthetic_snapshot_is_accepted() -> None:
    ref, audit = build_explanation_ref(_payload(), **_morning_ctx())
    assert audit["status"] == "ok"
    assert ref is not None
    assert ref["schema"] == EXPLANATION_REF_SCHEMA
    assert ref["replay_mode"] == "strict"
    assert ref["row_version"].startswith("state_daily_row:2026-12-09@v1#")
    assert ref["q1_state_claims"] == ["claim_20261209_state_cn_delever_selloff"]
    assert ref["judgment_id"].endswith("@" + ref["artifact_id"])


def test_reconstructed_snapshot_is_refused() -> None:
    """12-09 真实样本是事后重建（无行版本证明）→ 不得上卡。"""
    raw = _v1m2_raw()
    run = run_shadow(
        raw, case=_v1m2_case(), slot=_v1m2_slot("slot.json"), exported_at=_exported()
    )
    ref, audit = build_explanation_ref(
        run.replay.snapshot.model_dump(mode="json"), **_morning_ctx()
    )
    assert ref is None
    assert audit["reason"] == "not_admitted"
    assert "reconstructed_post_hoc" in audit["detail"]


def test_blocked_snapshot_is_refused() -> None:
    run = run_shadow(
        _v1m2_raw(),
        case=_v1m2_case(),
        slot=_v1m2_slot("slot_strict_1600.json"),
        exported_at=_exported(),
    )
    ref, audit = build_explanation_ref(
        run.replay.snapshot.model_dump(mode="json"), **_morning_ctx()
    )
    assert ref is None and audit["reason"] == "not_admitted"
    assert "blocked" in audit["detail"]


def test_artifact_mismatch_is_refused() -> None:
    payload = copy.deepcopy(_payload())
    payload["judgment"]["judgment_id"] = "judgment_20261209_market_ALL_1d@m2_forged"
    ref, audit = build_explanation_ref(payload, **_morning_ctx())
    assert ref is None and audit["reason"] == "artifact_id_mismatch"


def test_target_date_mismatch_is_refused() -> None:
    # 目标日改成 12-11：valid_for(12-10) 先不覆盖 → valid_for_mismatch
    ref, audit = build_explanation_ref(_payload(), **_morning_ctx(target="2026-12-11"))
    assert ref is None and audit["reason"] == "valid_for_mismatch"

    # verify_at 与目标日不符（valid_for 仍匹配）
    payload = copy.deepcopy(_payload())
    payload["judgment"]["verify_at"] = "2026-12-11"
    ref, audit = build_explanation_ref(payload, **_morning_ctx())
    assert ref is None and audit["reason"] in {"target_date_mismatch", "valid_for_mismatch"}

    # anchor 错配：judgment 锚定 12-08，morning 的 run_date=12-10 → 前一交易日是 12-09
    mismatched = copy.deepcopy(_payload())
    mismatched["judgment"]["case_id"] = "case_20261208_market_insight_market_ALL_1d"
    mismatched["judgment"]["data_cutoff"] = "2026-12-08T19:00:00+08:00"
    mismatched["judgment"]["as_of"] = "2026-12-08T19:00:00+08:00"
    mismatched["provenance"]["computed_at"] = "2026-12-08T15:55:00+08:00"
    mismatched["provenance"]["available_at"] = "2026-12-08T15:58:00+08:00"
    ref, audit = build_explanation_ref(mismatched, **_morning_ctx())
    assert ref is None and audit["reason"] == "anchor_mismatch"

    # 严格快照缺可读证明时间
    no_proof = copy.deepcopy(_payload())
    no_proof["provenance"]["available_at"] = None
    ref, audit = build_explanation_ref(no_proof, **_morning_ctx())
    assert ref is None and audit["reason"] == "readability_proof_missing"


def test_cutoff_date_mismatch_is_refused() -> None:
    payload = copy.deepcopy(_payload())
    payload["judgment"]["data_cutoff"] = "2026-12-08T19:00:00+08:00"
    # cutoff 挪到证明时间之前：先被「证明区间」拦住（等价语义，更靠前）
    ref, audit = build_explanation_ref(payload, **_morning_ctx())
    assert ref is None and audit["reason"] in {"cutoff_date_mismatch", "proof_time_out_of_range"}


def test_non_morning_slot_is_refused() -> None:
    ref, audit = build_explanation_ref(_payload(), **_morning_ctx(), slot="after_close")
    assert ref is None and audit["reason"] == "not_morning_slot"


def test_missing_snapshot_is_refused() -> None:
    ref, audit = build_explanation_ref(None, **_morning_ctx())
    assert ref is None and audit["reason"] == "no_snapshot"


# ---------------- 引擎 36 组矩阵 ----------------


BULL = [3000.0 + i * 5 for i in range(25)]
OSC = [float(3000 + (i % 7)) for i in range(30)]
BEAR = [3400.0 - i * 5 for i in range(25)]
MAINLINES = {
    "strong": {"state": "established", "name": "AI 算力", "strength": "strong",
               "excess": 4.4, "breakdown": False},
    "weak": {"state": "established", "name": "AI 算力", "strength": "weak",
             "excess": 1.0, "breakdown": False},
    "none": {"state": "none", "name": None, "strength": None, "excess": 0.8},
    "unavailable": {"state": "unavailable", "name": None, "strength": None},
}
EVENTS = {"no_event": (None, None), "d0_published": (0, "超预期"), "d0_unlanded": (0, None)}


@pytest.mark.parametrize("closes", [BULL, OSC, BEAR], ids=["bull", "osc", "bear"])
@pytest.mark.parametrize("ml", list(MAINLINES), ids=list(MAINLINES))
@pytest.mark.parametrize("ev", list(EVENTS), ids=list(EVENTS))
def test_engine_matrix_is_stable_across_two_runs(closes: list[float], ml: str, ev: str) -> None:
    """36 组：同一入参两次调用，序号与账本逐字段相同（引用不参与引擎）。"""
    d, result = EVENTS[ev]
    first_idx, first_ledger = engine.derive_position_index(
        index_closes=closes, mainline=MAINLINES[ml], event_d=d, event_result=result,
    )
    second_idx, second_ledger = engine.derive_position_index(
        index_closes=closes, mainline=MAINLINES[ml], event_d=d, event_result=result,
    )
    assert first_idx == second_idx
    assert first_ledger.model_dump() == second_ledger.model_dump()


# ---------------- run 双跑：morning 两条路径 ----------------


def _kline_rows() -> list[dict[str, Any]]:
    rows = []
    for i in range(130):
        c = 3000.0 + i * 1.0 + (i % 3)
        rows.append(
            {
                "trade_date": f"2026-08-{max(1, 28 - (129 - i)):02d}",
                "open": c - 1, "high": c + 2, "low": c - 2, "close": c,
                "pct_chg": 0.1, "vol": 100, "amount": 120.0,
            }
        )
    return rows


@pytest.fixture
def temp_sentiment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(worker_mod, "sentiment_archive_dir", tmp_path)
    (tmp_path / "2026-08-28.json").write_text(
        json.dumps(
            {
                "date": "2026-08-28", "score": 40.0, "level": "低迷",
                "ice": {"is_ice": False, "consecutive_ice_days": 0},
                "cycle_phase": "warm_up",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        worker_mod.intraday_archive, "archive_dir", Path("__no_intraday_archive__")
    )
    return tmp_path


@pytest.fixture
def mock_api(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    api = AsyncMock()
    api.get_index_kline = AsyncMock(return_value=_kline_rows())
    api.get_fear_greed = AsyncMock(
        return_value={"index": 55.0, "label": "中性", "indicators": [],
                      "history": {"dates": [], "scores": []}}
    )
    api.get_calendar_events = AsyncMock(return_value=[])
    api.get_event_entities = AsyncMock(return_value=[])
    api.get_ths_index_map = AsyncMock(return_value=[])
    api.get_close_snapshot = AsyncMock(
        return_value={"breadth": {"total_count": 100, "advance_count": 60}}
    )
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    api.get_rhythm_report = AsyncMock(return_value=None)
    api.get_intraday_sectors = AsyncMock(return_value=None)
    monkeypatch.setattr(worker_mod, "node_api", api)
    from aistock_agent.domain.event import event_calendar as event_calendar_mod
    from aistock_agent.domain.event import event_timeline as event_timeline_mod

    monkeypatch.setattr(event_calendar_mod, "node_api", api)
    monkeypatch.setattr(event_timeline_mod, "node_api", api)
    return api


@pytest.fixture
def mock_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker_mod, "run_synthesis", AsyncMock(return_value=None))
    monkeypatch.setattr(worker_mod, "validate_synthesis", AsyncMock(return_value=False))


_BASIS_IDX, _BASIS_LEDGER = engine.derive_position_index(
    index_closes=BULL, mainline=None, event_d=None, event_result=None
)

_BASE_CONTENT = {
    "target_date": "2026-08-31",
    "basis_date": "2026-08-28",
    "refresh_slot": "after_close",
    "evidence": {"stage": "rally", "stage_reason": "收盘基准：主升"},
    "rhythm_card": {
        "score": 60.0, "level": "active",
        "position_index": _BASIS_IDX,
        "position_ledger": _BASIS_LEDGER.model_dump(),
        "position_band": {"text": "6~8 成，顺势持有"},
        "branches": [], "data_missing": [],
    },
}


def _snapshot_for_20260831() -> dict[str, Any]:
    """构造 morning 目标日 2026-08-31 可用的 strict 快照（synthetic）。"""
    row = copy.deepcopy(_v1m2_raw())
    row.update(trade_date="2026-08-28", computed_at="2026-08-28T15:55:00+08:00")
    row.pop("observation_date", None)
    facts = StateFacts.from_payload(row)
    assert facts is not None
    proof = ReadabilityProof(
        row_version_id=row_version(facts),
        readable_at=datetime.fromisoformat("2026-08-28T15:58:00+08:00"),
        source="synthetic-archive",
    )
    case = CaseEnvelope.model_validate(
        {
            "case_id": "case_20260828_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": "2026-08-28",
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": "2026-08-28T16:00:00+08:00",
        }
    )
    slot = SlotEnvelope.model_validate(
        {
            "case_id": "case_20260828_market_insight_market_ALL_1d",
            "slot": "daily_chain",
            "run_date": "2026-08-28",
            "target_date": "2026-08-31",
            "as_of": "2026-08-28T16:00:30+08:00",
            "started_at": "2026-08-28T16:01:00+08:00",
            "backfilled": True,
            "data_cutoff": "2026-08-28T16:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": "2026-08-28T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )
    run = run_shadow(
        row,
        case=case,
        slot=slot,
        exported_at=_exported(),
        readability_proof=proof,
        fixture_kind="synthetic",
    )
    assert run.mode == "strict", run.availability.note if run.availability else ""
    assert run.replay.snapshot.verify_at.isoformat() == "2026-08-31"
    return json.loads(json.dumps(run.replay.snapshot.model_dump(mode="json")))


async def _frozen_responses_with_basis(api: AsyncMock) -> dict[str, Any]:
    """用录制的 Live 源拿到真实 response_key，再把 after_close 基准卡塞进对的那个键。"""
    from aistock_agent.agents.workers.rhythm_source import LiveRhythmSource

    live = LiveRhythmSource(client=api, record=True)
    await run(
        {
            "trigger_source": "scheduler",
            "refresh_slot": "morning",
            "report_date": "2026-08-31",
            "rhythm_source": live,
        }
    )
    responses = dict(live.responses)
    basis_key = next(k for k in responses if k.startswith("get_rhythm_report|"))
    responses[basis_key] = {"content": copy.deepcopy(_BASE_CONTENT), "refresh_slot": "after_close"}
    return responses


def _card(out: dict[str, Any]) -> dict[str, Any]:
    return out["analysis_reports"]["rhythm_master"]["rhythm_card"]


async def _run_morning(
    state_extra: dict[str, Any], responses: dict[str, Any] | None = None
) -> dict[str, Any]:
    return await run(
        {
            "trigger_source": "scheduler",
            "refresh_slot": "morning",
            "report_date": "2026-08-31",
            "rhythm_responses": responses if responses is not None else {},
            "judgment_context": {"case": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_case"],
                              "slot": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_slot"]},
            **state_extra,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_basis", [True, False], ids=["inherit", "recompute"])
async def test_morning_with_ref_keeps_position_outputs_identical(
    temp_sentiment: Path,
    mock_api: AsyncMock,
    mock_llm: None,
    has_basis: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两条路径各跑两遍（不带 / 带引用），三个仓位产物必须逐字段相同。"""
    responses = await _frozen_responses_with_basis(mock_api) if has_basis else {}

    calls: list[int] = []
    original = engine.derive_position_index

    def _counted(*args: Any, **kwargs: Any):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(worker_mod.engine, "derive_position_index", _counted)

    before_calls = len(calls)
    baseline = await _run_morning({}, responses)
    baseline_calls = len(calls) - before_calls

    before_calls = len(calls)
    with_ref = await _run_morning({"judgment_snapshot": _snapshot_for_20260831()}, responses)
    with_ref_calls = len(calls) - before_calls

    base_card, ref_card = _card(baseline), _card(with_ref)
    assert "explanation_ref" not in base_card
    ref = ref_card["explanation_ref"]
    assert ref["schema"] == EXPLANATION_REF_SCHEMA
    assert ref["replay_mode"] == "strict" and ref["verify_at"] == "2026-08-31"

    assert ref_card["position_index"] == base_card["position_index"]
    assert ref_card["position_band"]["text"] == base_card["position_band"]["text"]
    assert ref_card["position_ledger"] == base_card["position_ledger"]
    # 任务 5：四态/上限字段同样不受解释引用开关影响（逐字段）
    for key in (
        "market_state",
        "market_state_evidence",
        "raw_position_index",
        "raw_position_text",
        "final_position_index",
        "final_position_text",
        "state_cap_index",
        "capped_by_state",
        "cap_note",
        "break_signals",
        "break_signals_gap",
    ):
        assert ref_card.get(key) == base_card.get(key)
    # 引擎调用行为一致（次数相同、入参不含研判）
    assert with_ref_calls == baseline_calls
    assert with_ref_calls == baseline_calls
    if has_basis:
        # 基准卡被真实读取 → 仓位判定处不重算
        assert ref_card["position_index"] == _BASIS_IDX  # 沿用 after_close 的档位
        assert ref_card["position_ledger"] == _BASIS_LEDGER.model_dump()
        assert baseline_calls == 0 and with_ref_calls == 0
    else:
        # 缺基准：两次都走既有重算路径
        assert baseline_calls == 1 and with_ref_calls == 1
    assert with_ref["judgment_ref"]["status"] == "ok"
    assert baseline["judgment_ref"]["reason"] == "no_snapshot"


@pytest.mark.asyncio
async def test_live_source_with_frozen_responses_gets_no_ref(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """同时传冻结响应与注入的 Live 源：实际选中的是 Live → 保存内容不得有 explanation_ref。"""
    from aistock_agent.agents.workers.rhythm_source import LiveRhythmSource

    live = LiveRhythmSource(client=mock_api)  # 注入的 Live 源（非 ReplayRhythmSource）
    out = await run(
        {
            "trigger_source": "scheduler",
            "refresh_slot": "morning",
            "report_date": "2026-08-31",
            "rhythm_responses": {},
            "rhythm_source": live,
            "judgment_context": {
                "case": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_case"],
                "slot": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_slot"],
            },
            "judgment_snapshot": _snapshot_for_20260831(),
        }
    )
    assert "explanation_ref" not in _card(out)
    saved = mock_api.save_analysis_report.call_args.kwargs["content"]
    assert "explanation_ref" not in saved["rhythm_card"]
    assert out["judgment_ref"]["reason"] == "not_replay"


@pytest.mark.asyncio
async def test_morning_rejects_reconstructed_snapshot(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """事后重建的产品不得上卡：字段省略，回放记录原因。"""
    out = await _run_morning(
        {"judgment_snapshot": {"provenance": {"replay_mode": "reconstructed_post_hoc"}}}
    )
    assert "explanation_ref" not in _card(out)
    assert out["judgment_ref"]["reason"] == "snapshot_unparsable"


@pytest.mark.asyncio
async def test_morning_omits_ref_for_non_morning_slot(
    temp_sentiment: Path, mock_api: AsyncMock, mock_llm: None
) -> None:
    """after_close 沿用既有输出：不挂引用，记录 not_morning_slot。"""
    out = await run(
        {
            "trigger_source": "scheduler",
            "refresh_slot": "after_close",
            "report_date": "2026-08-28",
            "rhythm_responses": {},
            "judgment_context": {"case": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_case"],
                              "slot": _morning_ctx(target="2026-08-31", anchor="2026-08-28")["morning_slot"]},
            "judgment_snapshot": _snapshot_for_20260831(),
        }
    )
    assert "explanation_ref" not in _card(out)
    assert out["judgment_ref"]["reason"] == "not_morning_slot"


# ---------------- 反转启动 / 试探仓结算 / 已公布事件分支 ----------------


def test_reversal_start_branch_actually_changes_position() -> None:
    """反转启动：step2.5 解封 0 档（分支必须真的命中）。"""
    from aistock_agent.schemas.rhythm_master import ProbeState, ReversalFacts

    # 用震荡段（无硬闸门）+ 无主线：无主线强制 0 档，反转确认后解封
    base_idx, _ = engine.derive_position_index(
        index_closes=OSC, mainline=MAINLINES["none"], event_d=None, event_result=None
    )
    rev_idx, rev_ledger = engine.derive_position_index(
        index_closes=OSC, mainline=MAINLINES["none"], event_d=None, event_result=None,
        reversal=ReversalFacts(confirmed=True), probe_before=ProbeState(),
    )
    assert rev_idx != base_idx, "反转启动分支未命中"
    again_idx, again_ledger = engine.derive_position_index(
        index_closes=OSC, mainline=MAINLINES["none"], event_d=None, event_result=None,
        reversal=ReversalFacts(confirmed=True), probe_before=ProbeState(),
    )
    assert (rev_idx, rev_ledger.model_dump()) == (again_idx, again_ledger.model_dump())


def test_existing_probe_settlement_branch_keeps_active() -> None:
    """已有试探仓结算：active 仓在 ma20 上方继续持有（分支命中，档位不被压回 0）。"""
    from aistock_agent.schemas.rhythm_master import ProbeState, ReversalFacts

    active = ProbeState(state="active", entered_date="2026-11-27", break_days=0)
    idx_active, ledger_active = engine.derive_position_index(
        index_closes=BULL, mainline=MAINLINES["none"], event_d=None, event_result=None,
        reversal=ReversalFacts(confirmed=False), probe_before=active,
    )
    base_idx, _ = engine.derive_position_index(
        index_closes=BULL, mainline=MAINLINES["none"], event_d=None, event_result=None
    )
    assert idx_active != base_idx, "试探仓结算分支未命中"
    again_idx, again_ledger = engine.derive_position_index(
        index_closes=BULL, mainline=MAINLINES["none"], event_d=None, event_result=None,
        reversal=ReversalFacts(confirmed=False), probe_before=active,
    )
    assert (idx_active, ledger_active.model_dump()) == (again_idx, again_ledger.model_dump())


def test_published_event_branch_is_hit_by_d0_surprise() -> None:
    """d=0 且结果「超预期」：至少一个适用样本上，已公布事件分支确实改变了档位。"""
    hits = []
    for closes in (BULL, OSC, BEAR):
        for name, ml in MAINLINES.items():
            base, _ = engine.derive_position_index(
                index_closes=closes, mainline=ml, event_d=None, event_result=None
            )
            hit, _ = engine.derive_position_index(
                index_closes=closes, mainline=ml, event_d=0, event_result="超预期"
            )
            if hit != base:
                hits.append((name, base, hit))
    assert hits, "已公布事件分支在所有样本上都未命中"


@pytest.mark.asyncio
async def test_a7_market_state_enabled_with_ref_keeps_position_and_ledger_identical(
    temp_sentiment: Path,
    mock_api: AsyncMock,
    mock_llm: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任务 5 开关打开且上限生效时，A7 双跑仍逐字段一致（含新字段与完整账本）。"""
    monkeypatch.setattr(worker_mod.settings, "rhythm_market_state_enabled", True)
    # 170 根温和震荡完成 K 线 → 四态判为 range（上限 2 档）；基准卡 3 档 → 压档生效
    long_rows = []
    for i in range(170):
        c = float(3000 + (i % 7))
        long_rows.append({
            "trade_date": "20260828",
            "open": c, "high": c + 10, "low": c - 10, "close": c,
            "pct_chg": 0.0, "vol": 100, "amount": 120.0,
        })
    mock_api.get_index_kline = AsyncMock(return_value=long_rows)
    responses = await _frozen_responses_with_basis(mock_api)

    baseline = await _run_morning({}, responses)
    with_ref = await _run_morning({"judgment_snapshot": _snapshot_for_20260831()}, responses)
    base_card, ref_card = _card(baseline), _card(with_ref)
    assert ref_card["market_state"] == base_card["market_state"] == "range"
    assert ref_card["raw_position_index"] == base_card["raw_position_index"] == 3
    assert ref_card["final_position_index"] == base_card["final_position_index"] == 2
    assert ref_card["capped_by_state"] is True and base_card["capped_by_state"] is True
    assert ref_card["position_index"] == base_card["position_index"] == 2
    assert ref_card["position_band"]["text"] == base_card["position_band"]["text"]
    assert ref_card["position_ledger"] == base_card["position_ledger"]
    assert ref_card["break_signals"] == base_card["break_signals"]
    ref = ref_card["explanation_ref"]
    assert ref["replay_mode"] == "strict" and ref["verify_at"] == "2026-08-31"
    assert "explanation_ref" not in base_card
