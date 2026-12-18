"""顶层研判契约 P0 断言 — A1–A11。

样本：``tests/fixtures/brain_v4/contract_p0/``（六组冻结样本）。

P0 不建表，因此：
- A5 只验不变量函数，不验 DB 唯一约束；
- A6 引用 ``test_rhythm_position_index.py`` 的阶梯口径，这里只做契约侧对齐；
- A11 属评审项，标记 skip 并在 docstring 写明由谁复核。

每组负向用例都配一条对应断言，避免「只跑顺利路径」的假绿。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from aistock_agent.domain.top_level import (
    aggregate_status,
    assert_single_active_version,
    check_evidence_admission,
)
from aistock_agent.schemas.top_level_contract import (
    POSITION_LADDER_TEXTS,
    ClaimEnvelope,
    DecisionEnvelope,
    EvidenceEnvelope,
    JudgmentEnvelope,
    SlotEnvelope,
    SubjectRef,
    build_case_id,
    parse_case_id,
    reason_is_specific,
    validate_claim_evidence,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "contract_p0"
GROUPS = (
    "01_full_evidence",
    "02_index_divergence",
    "03_post_close_news",
    "04_insufficient",
    "05_no_consensus",
    "06_time_chain",
)
QUESTIONS = {"world_change", "transmission", "expectation", "pricing", "regime_break"}
SECTIONS = {"attribution", "expectation", "pricing", "regime_break"}


def _raw(group: str, name: str):
    return json.loads((FIXTURES / group / name).read_text(encoding="utf-8"))


def _one(group: str, name: str, model):
    return model.model_validate(_raw(group, name))


def _many(group: str, name: str, model):
    return [model.model_validate(item) for item in _raw(group, name)]


def _slots(group: str) -> dict[str, SlotEnvelope]:
    return {slot.slot: slot for slot in _many(group, "slots.json", SlotEnvelope)}


def _judgment(group: str) -> JudgmentEnvelope:
    return _one(group, "judgment.json", JudgmentEnvelope)


def _decisions(group: str) -> dict[str, DecisionEnvelope]:
    return {d.slot: d for d in _many(group, "decisions.json", DecisionEnvelope)}


# ============ A1：after_close 与次日三个 slot 的目标日衔接 ============


def test_a1_target_date_chain() -> None:
    slots = _slots("06_time_chain")
    after = slots["after_close"]
    assert after.run_date == date(2026, 12, 8)
    assert after.target_date == date(2026, 12, 9)
    for name in ("morning", "midday", "tail"):
        assert slots[name].target_date == after.target_date, f"{name} 必须服务同一目标日"
        assert slots[name].run_date == after.target_date, f"{name} 运行日即目标日"


# ============ A2：P0 的 after_close 明确不消费研判 ============


def test_a2_after_close_has_no_judgment_reads() -> None:
    after = _slots("06_time_chain")["after_close"]
    assert after.purpose == "position_timing"
    assert after.expected_judgment_refs == []
    assert after.judgment_reads == []


def test_a2_after_close_rejects_expected_refs() -> None:
    """V15 负向：after_close 一旦带预期引用必须被拒，不能当成「未生成」放行。"""
    raw = next(s for s in _raw("06_time_chain", "slots.json") if s["slot"] == "after_close")
    raw["expected_judgment_refs"] = [
        {
            "ref_id": "ref_x",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": "2026-12-08",
            "horizon": "1d",
            "valid_for": {"target_date": "2026-12-09", "horizon": "1d"},
        }
    ]
    raw["judgment_reads"] = [
        {
            "ref_id": "ref_x",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": "2026-12-08",
            "horizon": "1d",
            "valid_for": {"target_date": "2026-12-09", "horizon": "1d"},
            "status": "not_yet_produced",
            "judgment_id": None,
            "reason": "构造样本：本轮不消费研判",
        }
    ]
    with pytest.raises(ValidationError, match="V15"):
        SlotEnvelope.model_validate(raw)


# ============ A2a：ref_id 一一对应且字段一致 ============


def test_a2a_reads_match_refs_one_to_one() -> None:
    morning = _slots("06_time_chain")["morning"]
    assert morning.expected_judgment_refs, "morning 必须带一条预期引用"
    assert len(morning.judgment_reads) == len(morning.expected_judgment_refs)
    reads = {read.ref_id: read for read in morning.judgment_reads}
    for ref in morning.expected_judgment_refs:
        read = reads[ref.ref_id]
        assert read.profile == ref.profile
        assert read.horizon == ref.horizon
        assert read.anchor_date == ref.anchor_date
        assert read.valid_for == ref.valid_for
        assert read.subject.type == ref.subject.type
        assert read.subject.code.upper() == ref.subject.code.upper()
        if read.status == "available":
            assert read.judgment_id


# ============ A3：无 PIT 共识时 expectation 固定不可判 ============


def test_a3_expectation_insufficient_with_missing() -> None:
    judgment = _judgment("05_no_consensus")
    expectation = judgment.questions["expectation"]
    assert expectation.status == "insufficient"
    assert expectation.missing, "insufficient 必须说明缺什么"


# ============ A4：confirmed claim 的证据准入与直接支持 ============


def test_a4_confirmed_claims_pass_admission() -> None:
    evidence = {e.evidence_id: e for e in _many("01_full_evidence", "evidence.json", EvidenceEnvelope)}
    claims = _many("01_full_evidence", "claims.json", ClaimEnvelope)
    confirmed = [c for c in claims if c.status == "confirmed"]
    assert confirmed, "01 至少要有一条 confirmed claim"
    for claim in confirmed:
        validate_claim_evidence(claim, evidence)
        assert any(s.relation == "direct" and reason_is_specific(s.reason) for s in claim.evidence_support)


def test_a4_post_close_news_cannot_confirm_intraday() -> None:
    """03：盘后公开的新闻不得支撑盘中归因。"""
    slot = _slots("03_post_close_news")["daily_chain"]
    news = next(e for e in _many("03_post_close_news", "evidence.json", EvidenceEnvelope) if e.kind == "news")
    admission, reasons = check_evidence_admission(news, slot)
    assert admission == "failed"
    assert reasons and slot.market_window_end is not None


def test_a4_partial_evidence_cannot_confirm() -> None:
    """V16 负向：admission=partial 限制状态上限。"""
    raw_claims = _raw("01_full_evidence", "claims.json")
    target = next(c for c in raw_claims if c["status"] == "confirmed")
    evidence = {
        "ev_partial": EvidenceEnvelope.model_validate(
            {
                "evidence_id": "ev_partial",
                "kind": "structured",
                "source": "tushare",
                "source_ref": "ts_partial",
                "observed_at": "2026-12-08T15:00:00+08:00",
                "fetched_at": "2026-12-08T15:10:00+08:00",
                "admission": "partial",
            }
        )
    }
    target = {
        **target,
        "evidence_ids": ["ev_partial"],
        "evidence_support": [
            {
                "evidence_id": "ev_partial",
                "relation": "direct",
                "reason": "样本直接给出观测值，support 说明足够具体",
            }
        ],
    }
    with pytest.raises(ValueError, match="V16"):
        validate_claim_evidence(ClaimEnvelope.model_validate(target), evidence)


# ============ A5：同一 profile/case/slot 只有一个活动版本 ============


def test_a5_single_active_version() -> None:
    record = {"profile": "rhythm_master", "case_id": "case_x", "slot": "morning", "active": True}
    assert_single_active_version([record])
    with pytest.raises(ValueError):
        assert_single_active_version([record, dict(record)])


# ============ A6：仓位文案与序号阶梯一致 ============


def test_a6_position_text_matches_ladder() -> None:
    for decision in _decisions("06_time_chain").values():
        if decision.position_index is None:
            continue
        ladder = POSITION_LADDER_TEXTS[decision.position_index]
        assert decision.position_text in (ladder, f"建议仓位：{ladder}")


# ============ A7：只换 referenced_judgments，仓位逐位一致 ============


def test_a7_judgment_reference_does_not_move_position() -> None:
    left = _one("06_time_chain", "pair_a.json", DecisionEnvelope)
    right = _one("06_time_chain", "pair_b.json", DecisionEnvelope)
    assert left.position_index == right.position_index
    assert left.ledger == right.ledger
    a, b = left.model_dump(), right.model_dump()
    a.pop("referenced_judgments")
    b.pop("referenced_judgments")
    assert a == b, "除 referenced_judgments 外必须逐字段相同"


# ============ A8：五问与四块 key 齐全，attribution 投影前两问 ============


@pytest.mark.parametrize("group", [g for g in GROUPS if g != "06_time_chain"])
def test_a8_questions_and_sections_complete(group: str) -> None:
    judgment = _judgment(group)
    assert set(judgment.questions) == QUESTIONS
    assert set(judgment.sections) == SECTIONS
    assert judgment.sections["attribution"].questions == ["world_change", "transmission"]


# ============ A9：归因状态一致 + pricing 三维度聚合 ============


@pytest.mark.parametrize("group", [g for g in GROUPS if g != "06_time_chain"])
def test_a9_attribution_and_pricing_aggregation(group: str) -> None:
    judgment = _judgment(group)
    assert judgment.attribution_status == judgment.sections["attribution"].status
    pricing = judgment.questions["pricing"]
    priced_in = getattr(pricing, "priced_in", None)
    not_priced_in = getattr(pricing, "not_priced_in", None)
    repricing_trigger = getattr(pricing, "repricing_trigger", None)
    assert priced_in is not None and not_priced_in is not None and repricing_trigger is not None, (
        "pricing 必须是 priced_in / not_priced_in / repricing_trigger 三元复合结构"
    )
    assert pricing.status == aggregate_status(
        [priced_in.status, not_priced_in.status, repricing_trigger.status]
    )


def test_a9_rejects_status_drift() -> None:
    """V9 负向：attribution_status 与归因区块不一致必须被拒。"""
    raw = _raw("01_full_evidence", "judgment.json")
    raw["attribution_status"] = "insufficient"
    with pytest.raises(ValidationError, match="V9"):
        JudgmentEnvelope.model_validate(raw)


# ============ A10：继承来源与实际 fallback 一致 ============


def test_a10_inheritance_basis_recorded() -> None:
    decisions = _decisions("06_time_chain")
    after = decisions["after_close"]
    assert after.basis_source == "after_close_calculation"
    assert after.inheritance_status == "not_applicable"
    assert after.basis_decision_id is None
    assert decisions["morning"].inheritance_status == "direct"
    assert decisions["morning"].basis_slot == "after_close"
    assert decisions["midday"].inheritance_status == "fallback"
    assert decisions["midday"].basis_slot == "after_close"
    assert decisions["tail"].inheritance_status == "direct"
    assert decisions["tail"].basis_slot == "midday"


# ============ A11：评审项，不在单测内自动判定 ============


@pytest.mark.skip(reason="A11 分支复核口径属评审项：由 P2 复核者确认不把次日涨跌当作分支命中")
def test_a11_branch_verification_not_position_pnl() -> None:
    """A11 由评审清单覆盖，此处保留占位以固定编号。"""


# ============ 契约基础不变量（支撑 A1/A2a 的构造） ============


def test_case_id_round_trip() -> None:
    subject = SubjectRef(type="market", code="ALL", name="A股市场")
    case_id = build_case_id("market_insight", subject, date(2026, 12, 8), "1d")
    assert case_id == "case_20261208_market_insight_market_ALL_1d"
    parsed = parse_case_id(case_id)
    assert parsed["anchor_date"] == date(2026, 12, 8)
    assert parsed["profile"] == "market_insight"


def test_reason_is_specific() -> None:
    assert not reason_is_specific("相关")
    assert not reason_is_specific("因为影响")
    assert reason_is_specific("冻结样本中的北向资金净流入与指数收涨同向一致，构成直接支持")
