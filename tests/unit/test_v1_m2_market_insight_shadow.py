"""V1-M2 市场洞见影子：准入三态、状态引用、指标缺失、口径核对。

样本：`tests/fixtures/brain_v4/v1_m2/2026-12-09/`，**真实生产只读导出**
（`state_daily` 原行 + `market_insight_daily.payload` + 导出元数据）。

本文件按四条裁决组织：
1. 严格准入 vs 事后重建（`computed_at` 只作否定证据；严格要可读证明）
2. WorldStateView 状态引用一处确定 + 产物身份可区分 + 命中/未命中
3. Q1/Q4 按实际存在的指标生成；部分/全部缺失；交易日与 verify_at 口径
4. 回归：重复回放一致、Q3/Q5 缺口、快照可冻结
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.top_level.market_insight_shadow import (
    PILOT_STATES,
    StateFacts,
    artifact_id_for,
    compare_with_market_insight,
    match_pilot_states,
    run_shadow,
    state_evidence_id,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"
_SHANGHAI = ZoneInfo("Asia/Shanghai")


def _json(name: str) -> dict[str, object]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _case() -> CaseEnvelope:
    return CaseEnvelope.model_validate(_json("case.json"))


def _slot(name: str = "slot.json") -> SlotEnvelope:
    return SlotEnvelope.model_validate(_json(name))


def _exported_at() -> datetime:
    return datetime.fromisoformat(str(_json("fixture_meta.json")["exported_at"]))


def _run(
    slot_name: str = "slot.json",
    raw: dict[str, object] | None = None,
    *,
    readability_proof: datetime | None = None,
    case: CaseEnvelope | None = None,
    slot: SlotEnvelope | None = None,
):
    return run_shadow(
        raw if raw is not None else _json("state_daily.json"),
        case=case or _case(),
        slot=slot or _slot(slot_name),
        exported_at=_exported_at(),
        readability_proof=readability_proof,
    )


def _constructed(**overrides: object) -> dict[str, object]:
    """构造一行（**非真实观测**）：只覆盖分支，改一处就够。"""
    row = copy.deepcopy(_json("state_daily.json"))
    row.update(overrides)
    return row


# ---- 样本 ----


def test_fixture_is_real_export_and_carries_provenance() -> None:
    meta = _json("fixture_meta.json")
    raw = _json("state_daily.json")
    assert meta["trade_date"] == "2026-12-09"
    assert "只读导出" in str(meta["source"])
    assert raw["trade_date"] == "2026-12-09"
    computed = datetime.fromisoformat(str(raw["computed_at"]))
    assert computed.astimezone(_SHANGHAI) == datetime.fromisoformat(
        "2026-12-09T18:25:32.931009+08:00"
    )
    assert raw["bucket_breadth"] == 0 and raw["bucket_margin"] == 0


# ---- 裁决 1：严格准入 vs 事后重建 ----


def test_computed_earlier_but_no_readability_proof_is_reconstructed() -> None:
    """19:00 名义截面：算得早不等于当时读得到 → 事后重建，缺口保留。"""
    run = _run()
    avail = run.availability
    assert avail is not None
    assert avail.mode == "reconstructed_post_hoc"
    assert avail.admitted is False
    assert avail.readability_proof is None
    assert run.mode == "reconstructed_post_hoc"
    assert "事后重建" in run.replay.snapshot.provenance.source_note
    # 缺口必须留：这是「没有可读证明」，不是「没有证据对象」
    assert any("可读" in item for item in run.replay.snapshot.questions["world_change"].missing)
    # 事后重建仍要出证据与 claim（供对照）
    assert run.replay.snapshot.evidence != []
    assert run.replay.snapshot.claim_ids != []


def test_three_times_are_structured_in_provenance() -> None:
    run = _run()
    provenance = run.replay.snapshot.provenance
    assert provenance.replay_mode == "reconstructed_post_hoc"
    assert provenance.computed_at == datetime.fromisoformat("2026-12-09T18:25:32.931009+08:00")
    assert provenance.available_at is None  # 没有可读证明，不拿 computed_at 充数
    assert provenance.exported_at == _exported_at()
    assert provenance.artifact_id == run.artifact_id
    assert run.artifact_id.startswith("m2_20261209_wm.v1.0_reconstructed_post_hoc_")


def test_computed_after_cutoff_is_blocked_and_excluded() -> None:
    """18:25 才算出来 + 16:00 cutoff → 算都没算出来，整条不投影。"""
    run = _run("slot_strict_1600.json")
    snapshot = run.replay.snapshot
    avail = run.availability

    assert avail is not None and avail.mode == "blocked"
    assert run.admitted is False
    assert snapshot.evidence == []
    assert snapshot.claim_ids == []
    assert run.world_state is not None and run.world_state.state_claim_ids == []
    missing = snapshot.questions["world_change"].missing
    assert any("18:25:32" in item and "16:00" in item for item in missing)


def test_computed_1555_but_exported_next_day_is_reconstructed_not_strict() -> None:
    """算出得早（15:55），但唯一凭据是次日导出 → 仍拿不出 cutoff 前的可读证明。"""
    row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    next_day_export = datetime.fromisoformat("2026-12-10T09:00:00+08:00")
    run = _run("slot_strict_1600.json", row, readability_proof=next_day_export)

    avail = run.availability
    assert avail is not None
    assert avail.mode == "reconstructed_post_hoc"  # 证明晚于 cutoff，不能算严格
    assert avail.admitted is False
    assert "可读证据" in avail.note and "晚于 cutoff" in avail.note


def test_readability_proof_before_cutoff_gives_strict_mode() -> None:
    """有 cutoff 前的可读证明 → 严格准入，且产物身份与事后重建不同。"""
    row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    proof = datetime.fromisoformat("2026-12-09T15:58:00+08:00")
    run = _run("slot_strict_1600.json", row, readability_proof=proof)

    avail = run.availability
    assert avail is not None
    assert avail.mode == "strict"
    assert avail.admitted is True
    assert run.admitted is True
    assert run.replay.snapshot.provenance.available_at == proof
    assert run.replay.snapshot.evidence[0].admission == "ok"
    # 严格模式不再带「缺可读证据」的缺口
    assert not any(
        "可读" in item for item in run.replay.snapshot.questions["world_change"].missing
    )


def test_blocked_gets_no_evidence_but_keeps_q3_q5_gaps() -> None:
    snapshot = _run("slot_strict_1600.json").replay.snapshot
    assert snapshot.evidence == []
    assert snapshot.questions["expectation"].status == "insufficient"
    assert snapshot.questions["regime_break"].status == "insufficient"
    pricing = snapshot.questions["pricing"]
    assert pricing.market_reaction.status == "insufficient"
    assert pricing.market_reaction.missing


def test_artifact_id_distinguishes_mode_and_cutoff_and_is_reproducible() -> None:
    strict_kwargs = dict(
        raw=_constructed(computed_at="2026-12-09T15:55:00+08:00"),
        readability_proof=datetime.fromisoformat("2026-12-09T15:58:00+08:00"),
    )
    strict = _run("slot_strict_1600.json", **strict_kwargs).artifact_id
    blocked = _run("slot_strict_1600.json").artifact_id
    reconstructed = _run().artifact_id

    assert len({strict, blocked, reconstructed}) == 3
    assert "strict" in strict and "blocked" in blocked and "reconstructed" in reconstructed
    # 同参数重复生成必须一致
    assert strict == _run("slot_strict_1600.json", **strict_kwargs).artifact_id
    same = artifact_id_for(
        datetime.fromisoformat("2026-12-09").date(),
        mode="strict",
        cutoff=datetime.fromisoformat("2026-12-09T16:00:00+08:00"),
        method_version="wm.v1.0",
    )
    assert same == artifact_id_for(
        datetime.fromisoformat("2026-12-09").date(),
        mode="strict",
        cutoff=datetime.fromisoformat("2026-12-09T16:00:00+08:00"),
        method_version="wm.v1.0",
    )


# ---- 裁决 2：状态引用一次确定 ----


def test_replay_is_deterministic() -> None:
    assert _run().replay.snapshot.model_dump(mode="json") == _run().replay.snapshot.model_dump(
        mode="json"
    )


def test_hit_state_ids_are_identical_in_view_and_snapshot() -> None:
    run = _run()
    snapshot = run.replay.snapshot
    expected = ["claim_20261209_state_cn_delever_selloff"]

    assert run.world_state is not None
    # 影子输出与冻结快照用的是同一次确定的引用
    assert run.world_state.state_claim_ids == expected
    assert snapshot.world_state.state_claim_ids == expected
    # 状态引用只装状态 claim：行情事实仍在 Q1，但不冒充状态
    assert "claim_20261209_facts" in snapshot.claim_ids
    assert "claim_20261209_facts" not in snapshot.world_state.state_claim_ids
    assert snapshot.world_state.method_version == "wm.v1.0"
    assert snapshot.world_state.parent_judgment_id is None
    assert snapshot.world_state.source_revision_id == "state_daily:2026-12-09@v1"


def test_miss_state_ids_empty_in_view_and_snapshot() -> None:
    row = _constructed(bucket_breadth=1, bucket_margin=1, breadth_up_ratio=0.72, ew_ret=0.004)
    run = run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot

    assert run.state_keys == ()
    assert run.world_state is not None
    assert run.world_state.state_claim_ids == []
    assert snapshot.world_state.state_claim_ids == []
    # 普通行情事实继续留在 Q1
    assert snapshot.questions["world_change"].status == "confirmed"
    assert "claim_20261209_facts" in snapshot.claim_ids
    assert any("未命中试点状态" in item for item in snapshot.questions["world_change"].missing)


def test_only_two_pilot_states_are_defined() -> None:
    assert set(PILOT_STATES) == {"cn_breadth_expansion", "cn_delever_selloff"}


def test_breadth_expansion_threshold_comes_from_state_row_params() -> None:
    base = dict(bucket_breadth=2, bucket_margin=2, breadth_up_ratio=0.72, ew_ret=0.011)

    hit = StateFacts.from_payload(_constructed(**base))
    assert hit is not None
    assert "cn_breadth_expansion" in {h.state_key for h in match_pilot_states(hit)}

    row = _constructed(**base)
    row["params"] = copy.deepcopy(row["params"])  # type: ignore[index]
    row["params"]["breadth"]["high"] = 0.80  # type: ignore[index]
    miss = StateFacts.from_payload(row)
    assert miss is not None
    assert "cn_breadth_expansion" not in {h.state_key for h in match_pilot_states(miss)}


# ---- 裁决 3：按实际存在的指标生成 + 口径核对 ----


def test_partial_metrics_only_mention_present_fields() -> None:
    """只给等权与上涨占比时，Q1/Q4 都不得出现成交/涨停/跌停字样。"""
    row = _constructed(traded_count=None, limit_up_count=None, limit_down_count=None)
    run = run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot

    facts = snapshot.claim("claim_20261209_facts")
    assert "等权" in facts.statement and "上涨占比" in facts.statement
    for absent in ("只有成交", "涨停", "跌停"):
        assert absent not in facts.statement

    reaction = snapshot.claim("claim_20261209_pricing_reaction")
    assert "等权" in reaction.statement
    assert "涨停" not in reaction.statement
    assert snapshot.questions["world_change"].status == "confirmed"


def test_all_metrics_missing_yields_gaps_not_fake_claims() -> None:
    row = _constructed(
        traded_count=None,
        breadth_up_ratio=None,
        limit_up_count=None,
        limit_down_count=None,
        ew_ret=None,
    )
    run = run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot

    # 状态 claim 仍可出（判据只看档位），但行情事实与价格反应不给
    assert "claim_20261209_facts" not in snapshot.claim_ids
    assert "claim_20261209_pricing_reaction" not in snapshot.claim_ids
    assert any("指标全部缺失" in item for item in snapshot.questions["world_change"].missing)
    assert snapshot.questions["pricing"].market_reaction.status == "insufficient"
    assert any(
        "价格反应指标全部缺失" in item
        for item in snapshot.questions["pricing"].market_reaction.missing
    )


def test_verify_at_uses_slot_target_date() -> None:
    """verify_at 承诺「下一交易日」，直接取 slot.target_date，不做 anchor+1 天的手算。"""
    assert _run().replay.snapshot.verify_at == datetime.fromisoformat("2026-12-10").date()


def test_state_row_date_must_match_case_and_slot() -> None:
    row = _constructed(trade_date="2026-12-08")
    with pytest.raises(ValueError, match="anchor_date"):
        run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())

    bad_slot = _slot().model_copy(
        update={"run_date": datetime.fromisoformat("2026-12-08").date()}
    )
    with pytest.raises(ValueError, match="run_date"):
        run_shadow(
            _json("state_daily.json"), case=_case(), slot=bad_slot, exported_at=_exported_at()
        )


def test_payload_snapshot_mismatch_marks_not_comparable() -> None:
    run = _run()
    payload = copy.deepcopy(_json("market_insight_daily.json"))
    payload["snapshot_id"] = "state_daily:2026-12-08@v1"
    report = compare_with_market_insight(run, payload)

    assert report.payload_aligned is False
    assert report.rows[0].consistency == "not_comparable"
    assert "截面不一致" in report.rows[0].note


# ---- 裁决 4：回归 ----


def test_q3_is_insufficient_with_m1_gaps_and_zero_expectation_evidence() -> None:
    run = _run()
    q3 = run.replay.snapshot.questions["expectation"]
    assert q3.status == "insufficient"
    assert q3.claims == []
    assert any("宏观预期台账" in item for item in q3.missing)
    assert any("官方首发证据来源尚未接入" in item for item in q3.missing)
    assert all(
        "consensus" not in eid and "macro_pit" not in eid
        for eid in run.replay.snapshot.evidence_ids
    )


def test_q4_splits_price_reaction_and_implied_conditions() -> None:
    pricing = _run().replay.snapshot.questions["pricing"]
    assert pricing.market_reaction.status == "confirmed"
    assert pricing.market_reaction.claims == ["claim_20261209_pricing_reaction"]
    assert pricing.implied_conditions.status == "insufficient"
    assert pricing.implied_conditions.missing == ["valuation_model_and_assumptions"]
    assert pricing.implied_conditions.claims == []
    assert pricing.status == "hypothesis"


def test_q5_and_q2_stay_insufficient() -> None:
    snapshot = _run().replay.snapshot
    q5 = snapshot.questions["regime_break"]
    assert q5.status == "insufficient" and q5.claims == []
    assert any("破局条件" in item for item in q5.missing)
    q2 = snapshot.questions["transmission"]
    assert q2.status == "insufficient"
    assert any("传导证据" in item for item in q2.missing)


def test_comparison_covers_five_questions_without_using_payload_as_evidence() -> None:
    run = _run()
    payload = _json("market_insight_daily.json")
    report = compare_with_market_insight(run, payload)

    assert report.existing_regime == "selloff_delever"
    assert report.shadow_regime == ("cn_delever_selloff",)
    assert report.payload_aligned is True
    assert [row.question for row in report.rows] == [
        "Q1 世界发生什么",
        "Q2 如何传导",
        "Q3 预期差",
        "Q4 价格反应 / 隐含条件",
        "Q5 局面是否破",
    ]
    consistency = {row.question: row.consistency for row in report.rows}
    assert consistency["Q1 世界发生什么"] == "consistent"
    assert consistency["Q4 价格反应 / 隐含条件"] == "partial"
    assert consistency["Q5 局面是否破"] == "shadow_stricter"
    assert len(report.missing_fields) == 5

    # payload 只用于对照：改掉它不改变回放产物
    tampered = copy.deepcopy(payload)
    tampered["regime"]["id"] = "euphoria"
    compare_with_market_insight(run, tampered)
    assert run.replay.snapshot.claim_ids == _run().replay.snapshot.claim_ids


def test_evidence_refs_are_complete() -> None:
    run = _run()
    snapshot = run.replay.snapshot
    assert run.trade_date is not None
    assert snapshot.evidence_ids == [state_evidence_id(run.trade_date)]
    evidence = snapshot.evidence[0]
    assert evidence.admission == "ok"
    assert evidence.observed_at == datetime.fromisoformat("2026-12-09T15:00:00+08:00")
    assert evidence.fetched_at == datetime.fromisoformat("2026-12-09T18:25:32.931009+08:00")


@pytest.mark.parametrize("slot_name", ["slot.json", "slot_strict_1600.json"])
def test_snapshot_survives_json_roundtrip(slot_name: str) -> None:
    dump = _run(slot_name).replay.snapshot.model_dump(mode="json")
    again = json.loads(json.dumps(dump))
    assert again["judgment"]["as_of"] == dump["judgment"]["as_of"]
    assert again["provenance"]["replay_mode"] == dump["provenance"]["replay_mode"]


def test_missing_state_row_is_a_gap_not_a_crash() -> None:
    run = run_shadow({}, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot
    assert run.mode == "blocked"
    assert run.admitted is False
    assert snapshot.evidence == []
    assert snapshot.questions["world_change"].status == "insufficient"
    assert "缺 state_daily 行" in " ".join(snapshot.questions["world_change"].missing)
