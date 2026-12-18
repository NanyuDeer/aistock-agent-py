"""V1-M2 市场洞见影子：准入三态、行版本绑定、状态引用、指标缺失、口径核对。

样本：`tests/fixtures/brain_v4/v1_m2/2026-12-09/`，**真实生产只读导出**
（`state_daily` 原行 + `market_insight_daily.payload` + 导出元数据）。

四条裁决对应四段：
1. 严格准入证明必须绑定**行版本**，且 `computed_at ≤ 可读时刻 ≤ cutoff`
2. 日期/规则版本 与 行版本分开；judgment_id 能唯一定位冻结版本；M3 从序列化快照读
3. 冻结的下一交易日进 claim 的 invalid_if（含周五→周一）
4. 回归：重复回放一致、Q3/Q5 缺口、快照可冻结
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.top_level.market_insight_shadow import (
    PILOT_STATES,
    ReadabilityProof,
    StateFacts,
    artifact_id_for,
    compare_with_market_insight,
    match_pilot_states,
    row_version,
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
    readability_proof: ReadabilityProof | None = None,
    case: CaseEnvelope | None = None,
    slot: SlotEnvelope | None = None,
    fixture_kind: str = "real",
):
    return run_shadow(
        raw if raw is not None else _json("state_daily.json"),
        case=case or _case(),
        slot=slot or _slot(slot_name),
        exported_at=_exported_at(),
        readability_proof=readability_proof,
        fixture_kind=fixture_kind,  # type: ignore[arg-type]
    )


def _constructed(**overrides: object) -> dict[str, object]:
    """构造一行（**非真实观测**）：只覆盖分支，改一处就够。"""
    row = copy.deepcopy(_json("state_daily.json"))
    row.update(overrides)
    return row


def _facts(row: dict[str, object]) -> StateFacts:
    facts = StateFacts.from_payload(row)
    assert facts is not None
    return facts


def _proof(
    row: dict[str, object], readable_at: datetime, source: str = "archive"
) -> ReadabilityProof:
    return ReadabilityProof(
        row_version_id=row_version(_facts(row)), readable_at=readable_at, source=source
    )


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


# ---- 裁决 1：证明必须绑定行版本 ----


def test_computed_earlier_but_no_readability_proof_is_reconstructed() -> None:
    """19:00 名义截面：算得早不等于当时读得到 → 事后重建，缺口保留。"""
    run = _run()
    avail = run.availability
    assert avail is not None
    assert avail.mode == "reconstructed_post_hoc"
    assert avail.admitted is False
    assert avail.readability_proof is None
    assert run.admitted is False
    assert "事后重建" in run.replay.snapshot.provenance.source_note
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
    assert provenance.admitted is False
    assert provenance.row_version == row_version(_facts(_json("state_daily.json")))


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
    """算出得早（15:55），但唯一凭据是次日导出 → 拿不出 cutoff 前的可读证明。"""
    row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    next_day = datetime.fromisoformat("2026-12-10T09:00:00+08:00")
    run = _run("slot_strict_1600.json", row, readability_proof=_proof(row, next_day))

    avail = run.availability
    assert avail is not None
    assert avail.mode == "reconstructed_post_hoc"
    assert avail.admitted is False
    assert "晚于 cutoff" in avail.note


def test_proof_bound_to_old_row_version_is_rejected() -> None:
    """重算后行版本变了，旧版本的证明不能给新行背书。"""
    old_row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    old_proof = _proof(old_row, datetime.fromisoformat("2026-12-09T15:58:00+08:00"))

    new_row = _constructed(computed_at="2026-12-09T15:56:30+08:00")
    run = _run("slot_strict_1600.json", new_row, readability_proof=old_proof)

    avail = run.availability
    assert avail is not None
    assert avail.mode == "reconstructed_post_hoc"  # 旧证明被拒
    assert avail.admitted is False
    assert "另一行版本" in avail.note

    # 同一份证明配上它自己的行版本则是严格准入
    same = _run("slot_strict_1600.json", old_row, readability_proof=old_proof)
    assert same.mode == "strict"
    assert same.admitted is True


def test_proof_earlier_than_computed_at_is_rejected() -> None:
    row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    too_early = _proof(row, datetime.fromisoformat("2026-12-09T15:50:00+08:00"))
    run = _run("slot_strict_1600.json", row, readability_proof=too_early)

    avail = run.availability
    assert avail is not None and avail.mode == "reconstructed_post_hoc"
    assert "早于算出时刻" in avail.note


def test_readability_proof_before_cutoff_gives_strict_mode_marked_synthetic() -> None:
    """严格准入正例：构造行 + 构造证明 → 明确标 synthetic，不得冒充真实样本。"""
    row = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    proof = _proof(row, datetime.fromisoformat("2026-12-09T15:58:00+08:00"))
    run = _run(
        "slot_strict_1600.json", row, readability_proof=proof, fixture_kind="synthetic"
    )

    avail = run.availability
    assert avail is not None
    assert avail.mode == "strict"
    assert run.admitted is True
    assert run.replay.snapshot.provenance.fixture_kind == "synthetic"
    assert run.replay.snapshot.provenance.available_at == proof.readable_at
    assert run.replay.snapshot.evidence[0].admission == "ok"
    assert not any(
        "可读" in item for item in run.replay.snapshot.questions["world_change"].missing
    )


def test_blocked_gets_no_evidence_but_keeps_q3_q5_gaps() -> None:
    snapshot = _run("slot_strict_1600.json").replay.snapshot
    assert snapshot.evidence == []
    assert snapshot.questions["expectation"].status == "insufficient"
    assert snapshot.questions["regime_break"].status == "insufficient"
    pricing = snapshot.questions["pricing"]
    assert pricing.priced_in.status == "insufficient"
    assert pricing.priced_in.missing
    assert pricing.not_priced_in.missing
    assert pricing.repricing_trigger.missing


# ---- 裁决 2：行版本 / 产物身份 / judgment_id ----


def test_row_version_differs_from_source_revision_id() -> None:
    """日期+规则版本 与 行版本必须分开：前者管「哪天哪套规则」，后者管「哪次算出来的」。"""
    facts = _facts(_json("state_daily.json"))
    assert row_version(facts) == (
        "state_daily_row:2026-12-09@v1#2026-12-09T18:25:32.931009+08:00"
    )
    run = _run()
    assert run.source_revision_id == "state_daily:2026-12-09@v1"  # 不含计算时间
    assert run.replay.snapshot.world_state.source_revision_id == "state_daily:2026-12-09@v1"


def test_artifact_id_distinguishes_row_versions_at_same_cutoff() -> None:
    row_a = _constructed(computed_at="2026-12-09T15:55:00+08:00")
    row_b = _constructed(computed_at="2026-12-09T15:56:30+08:00")
    a = _run("slot_strict_1600.json", row_a).artifact_id
    b = _run("slot_strict_1600.json", row_b).artifact_id

    assert a != b  # 同截面不同输入版本 → 不同产物身份
    assert "_rv20261209T155500" in a and "_rv20261209T155630" in b
    # 同一冻结输入重复运行保持一致
    assert a == _run("slot_strict_1600.json", row_a).artifact_id
    assert (
        artifact_id_for(
            date(2026, 12, 9),
            mode="strict",
            cutoff=datetime.fromisoformat("2026-12-09T16:00:00+08:00"),
            method_version="wm.v1.0",
            row_version_id=row_version(_facts(row_a)),
        )
        == _run(
            "slot_strict_1600.json",
            row_a,
            readability_proof=_proof(row_a, datetime.fromisoformat("2026-12-09T15:58:00+08:00")),
        ).artifact_id
    )


def test_judgment_id_locates_the_frozen_version() -> None:
    run = _run()
    snapshot = run.replay.snapshot
    assert snapshot.judgment_id == f"judgment_20261209_market_ALL_1d@{run.artifact_id}"
    # 不同行版本 → 不同 judgment_id（可唯一定位冻结版本）
    other = _run("slot_strict_1600.json", _constructed(computed_at="2026-12-09T15:55:00+08:00"))
    assert other.replay.snapshot.judgment_id != snapshot.judgment_id
    # 同一输入重复运行 → 相同
    assert _run().replay.snapshot.judgment_id == snapshot.judgment_id


def test_snapshot_carries_admission_and_version_for_downstream() -> None:
    """M3 只从序列化快照读：准入结论与版本信息必须在 JSON 里。"""
    payload = json.loads(json.dumps(_run().replay.snapshot.model_dump(mode="json")))
    provenance = payload["provenance"]

    assert provenance["replay_mode"] == "reconstructed_post_hoc"
    assert provenance["admitted"] is False
    assert provenance["row_version"].startswith("state_daily_row:2026-12-09@v1#")
    assert provenance["artifact_id"] == payload["judgment"]["judgment_id"].split("@", 1)[1]
    assert payload["world_state"]["source_revision_id"] == "state_daily:2026-12-09@v1"


# ---- 裁决 3：invalid_if 用冻结的下一交易日 ----


def test_verify_at_uses_frozen_next_trading_day() -> None:
    snapshot = _run().replay.snapshot
    assert snapshot.verify_at == date(2026, 12, 10)
    for claim in snapshot.claims:
        assert claim.invalid_if, f"{claim.claim_id} 缺失效条件"
        for item in claim.invalid_if:
            assert item.verify_at == date(2026, 12, 10)


def test_friday_to_monday_verify_at_not_saturday() -> None:
    """周五 → 下一交易日是周一：claim 与 judgment 的 verify_at 都必须是 12-14，不是 12-12。"""
    row = _constructed(trade_date="2026-12-11", computed_at="2026-12-11T15:55:00+08:00")
    row.pop("observation_date", None)
    case = CaseEnvelope.model_validate(
        {
            "case_id": "case_20261211_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": "2026-12-11",
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": "2026-12-11T16:00:00+08:00",
        }
    )
    slot = SlotEnvelope.model_validate(
        {
            "case_id": "case_20261211_market_insight_market_ALL_1d",
            "slot": "daily_chain",
            "run_date": "2026-12-11",
            "target_date": "2026-12-14",
            "as_of": "2026-12-11T16:00:30+08:00",
            "started_at": "2026-12-11T16:01:00+08:00",
            "backfilled": True,
            "data_cutoff": "2026-12-11T16:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": "2026-12-11T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )
    run = run_shadow(
        row, case=case, slot=slot, exported_at=_exported_at(), fixture_kind="synthetic"
    )
    snapshot = run.replay.snapshot

    assert snapshot.verify_at == date(2026, 12, 14)  # 周一，不是周六 12-12
    for claim in snapshot.claims:
        for item in claim.invalid_if:
            assert item.verify_at == date(2026, 12, 14)


def test_state_row_date_must_match_case_and_slot() -> None:
    row = _constructed(trade_date="2026-12-08")
    with pytest.raises(ValueError, match="anchor_date"):
        run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())

    bad_slot = _slot().model_copy(update={"run_date": date(2026, 12, 8)})
    with pytest.raises(ValueError, match="run_date"):
        run_shadow(
            _json("state_daily.json"), case=_case(), slot=bad_slot, exported_at=_exported_at()
        )


# ---- 裁决 2 续：状态引用一处确定 ----


def test_replay_is_deterministic() -> None:
    assert _run().replay.snapshot.model_dump(mode="json") == _run().replay.snapshot.model_dump(
        mode="json"
    )


def test_hit_state_ids_are_identical_in_view_and_snapshot() -> None:
    run = _run()
    snapshot = run.replay.snapshot
    expected = ["claim_20261209_state_cn_delever_selloff"]

    assert run.world_state is not None
    assert run.world_state.state_claim_ids == expected
    assert snapshot.world_state.state_claim_ids == expected
    assert "claim_20261209_facts" in snapshot.claim_ids
    assert "claim_20261209_facts" not in snapshot.world_state.state_claim_ids
    assert snapshot.world_state.method_version == "wm.v1.0"
    assert snapshot.world_state.parent_judgment_id is None


def test_miss_state_ids_empty_in_view_and_snapshot() -> None:
    row = _constructed(bucket_breadth=1, bucket_margin=1, breadth_up_ratio=0.72, ew_ret=0.004)
    run = run_shadow(row, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot

    assert run.state_keys == ()
    assert run.world_state is not None
    assert run.world_state.state_claim_ids == []
    assert snapshot.world_state.state_claim_ids == []
    assert snapshot.questions["world_change"].status == "confirmed"
    assert "claim_20261209_facts" in snapshot.claim_ids
    assert any("未命中试点状态" in item for item in snapshot.questions["world_change"].missing)


def test_only_two_pilot_states_are_defined() -> None:
    assert set(PILOT_STATES) == {"cn_breadth_expansion", "cn_delever_selloff"}


def test_breadth_expansion_threshold_comes_from_state_row_params() -> None:
    base = dict(bucket_breadth=2, bucket_margin=2, breadth_up_ratio=0.72, ew_ret=0.011)

    hit = _facts(_constructed(**base))
    assert "cn_breadth_expansion" in {h.state_key for h in match_pilot_states(hit)}

    row = _constructed(**base)
    row["params"] = copy.deepcopy(row["params"])  # type: ignore[index]
    row["params"]["breadth"]["high"] = 0.80  # type: ignore[index]
    miss = _facts(row)
    assert "cn_breadth_expansion" not in {h.state_key for h in match_pilot_states(miss)}


# ---- 裁决 3 续：按实际指标生成 ----


def test_partial_metrics_only_mention_present_fields() -> None:
    row = _constructed(traded_count=None, limit_up_count=None, limit_down_count=None)
    snapshot = run_shadow(
        row, case=_case(), slot=_slot(), exported_at=_exported_at()
    ).replay.snapshot

    facts_claim = snapshot.claim("claim_20261209_facts")
    assert "等权" in facts_claim.statement and "上涨占比" in facts_claim.statement
    for absent in ("只有成交", "涨停", "跌停"):
        assert absent not in facts_claim.statement

    reaction = snapshot.claim("claim_20261209_pricing_reaction")
    assert "等权" in reaction.statement
    assert "涨停" not in reaction.statement


def test_all_metrics_missing_yields_gaps_not_fake_claims() -> None:
    row = _constructed(
        traded_count=None,
        breadth_up_ratio=None,
        limit_up_count=None,
        limit_down_count=None,
        ew_ret=None,
    )
    snapshot = run_shadow(
        row, case=_case(), slot=_slot(), exported_at=_exported_at()
    ).replay.snapshot

    assert "claim_20261209_facts" not in snapshot.claim_ids
    assert "claim_20261209_pricing_reaction" not in snapshot.claim_ids
    assert any("指标全部缺失" in item for item in snapshot.questions["world_change"].missing)
    assert snapshot.questions["pricing"].priced_in.status == "insufficient"
    assert any(
        "价格反应指标全部缺失" in item
        for item in snapshot.questions["pricing"].priced_in.missing
    )
    assert snapshot.questions["pricing"].not_priced_in.missing
    assert snapshot.questions["pricing"].repricing_trigger.missing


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
    assert "official_release_proof_unavailable" in q3.missing
    assert any("宏观预期台账" in item for item in q3.missing)
    assert any("官方首发证据来源尚未接入" in item for item in q3.missing)
    assert all(
        "consensus" not in eid and "macro_pit" not in eid
        for eid in run.replay.snapshot.evidence_ids
    )


def test_q4_splits_price_reaction_and_implied_conditions() -> None:
    pricing = _run().replay.snapshot.questions["pricing"]
    assert pricing.priced_in.status == "confirmed"
    assert pricing.priced_in.claims == ["claim_20261209_pricing_reaction"]
    assert pricing.not_priced_in.status == "insufficient"
    assert pricing.not_priced_in.missing == ["valuation_model_and_assumptions"]
    assert pricing.repricing_trigger.status == "insufficient"
    assert pricing.repricing_trigger.missing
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
    consistency = {row.question: row.consistency for row in report.rows}
    assert consistency["Q1 世界发生什么"] == "consistent"
    assert consistency["Q4 价格反应 / 隐含条件"] == "partial"
    assert consistency["Q5 局面是否破"] == "shadow_stricter"
    assert len(report.missing_fields) == 5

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
    assert again["provenance"]["row_version"] == dump["provenance"]["row_version"]


def test_missing_state_row_is_a_gap_not_a_crash() -> None:
    run = run_shadow({}, case=_case(), slot=_slot(), exported_at=_exported_at())
    snapshot = run.replay.snapshot
    assert run.mode == "blocked"
    assert run.admitted is False
    assert snapshot.evidence == []
    assert snapshot.questions["world_change"].status == "insufficient"
    assert "缺 state_daily 行" in " ".join(snapshot.questions["world_change"].missing)


def test_artifact_id_carries_microseconds_and_precise_cutoff() -> None:
    """同一秒内不同微秒的行版本必须区分；cutoff 也拿到微秒。"""
    row_early = _constructed(computed_at="2026-12-09T15:55:00.100001+08:00")
    row_late = _constructed(computed_at="2026-12-09T15:55:00.900001+08:00")

    early = _run("slot_strict_1600.json", row_early).artifact_id
    late = _run("slot_strict_1600.json", row_late).artifact_id
    assert early != late
    assert "rv20261209T155500.100001+0800" in early
    assert "rv20261209T155500.900001+0800" in late
    assert "cut20261209T160000.000000+0800" in early
    # 稳定 slug：spec 版本与方法版本都在 id 里，避免跨口径撞车
    assert early.endswith("_v1")
    assert "wm.v1.0" in early
    # 重复运行一致
    assert early == _run("slot_strict_1600.json", row_early).artifact_id
