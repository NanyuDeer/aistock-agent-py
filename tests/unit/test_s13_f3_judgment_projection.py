"""S13/F3 断言：claim 集合 → 五问 JudgmentEnvelope + 最小 WorldStateView。

对应任务书第五步里属于 F3 的部分：

- ⑥ expectation 有 surprise，但不能自动推出资产方向
- ⑦ pricing 的市场反应可 confirmed，隐含条件保持 insufficient
- ⑨ 五问缺一项时保留缺口，不用默认文本填充
- ⑩ 现有节奏路径没有被改变（换成真实 judgment 引用后仓位逐位一致）
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError

from aistock_agent.domain.top_level.expectation import (
    compare_expectation,
    first_published_actual,
    revisions_of,
    select_consensus,
)
from aistock_agent.domain.top_level.judgment_projection import JudgmentInput, project_judgment
from aistock_agent.domain.top_level.world_state_view import (
    WORLD_MODEL_METHOD_VERSION,
    WorldStateView,
    project_world_state_view,
)
from aistock_agent.schemas.top_level_contract import DecisionEnvelope
from tests.unit.s13_f2f3_support import (
    REAL_GROUP,
    SYNTHETIC_GROUP,
    build_bundle,
    load_expectation,
)

P0_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "contract_p0"

# 明确列出「资产方向」词：surprise 文本里一个都不许出现。
ASSET_DIRECTION_WORDS = ("利好", "利空", "利多", "看涨", "看跌", "买入", "卖出")


# ---------------- ⑥ surprise 与资产方向分离 ----------------


def test_f3_surprise_uses_pre_release_consensus() -> None:
    """取「公布前最后一条合格共识」：09:30 首发之后才公开的快照不能当事前预期。"""
    snapshots, outcomes = load_expectation(SYNTHETIC_GROUP)
    first = first_published_actual(outcomes)
    assert first is not None

    chosen = select_consensus(
        snapshots,
        before=first.published_at,
        metric="CN_CPI_YOY",
        period="2026-11",
        unit="%",
    )
    assert chosen is not None
    assert chosen.evidence_id == "ev_consensus_CN_CPI_YOY_202611"
    assert chosen.published_at < first.published_at

    late_only = [item for item in snapshots if item.evidence_id.endswith("_late")]
    assert (
        select_consensus(
            late_only,
            before=first.published_at,
            metric="CN_CPI_YOY",
            period="2026-11",
            unit="%",
        )
        is None
    ), "公布后才有的共识不能当预期基准"


def test_f3_surprise_text_has_no_asset_direction() -> None:
    snapshots, outcomes = load_expectation(SYNTHETIC_GROUP)
    first = first_published_actual(outcomes)
    assert first is not None
    chosen = select_consensus(
        snapshots,
        before=first.published_at,
        metric="CN_CPI_YOY",
        period="2026-11",
        unit="%",
    )
    assert chosen is not None

    surprise = compare_expectation(chosen, first)
    assert surprise.direction == "below"
    assert surprise.gap == -0.3
    assert surprise.unit == "%"
    for word in ASSET_DIRECTION_WORDS:
        assert word not in surprise.statement
    # 文本只讲偏差，不讲资产
    assert "低于" in surprise.statement and "事前共识" in surprise.statement


def test_f3_surprise_is_separate_claim_from_pricing() -> None:
    """同一份研判里，悬念在 expectation 问，价格反应在 pricing 问，互不替代。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    expectation_ids = judgment.questions["expectation"].claims
    pricing_ids = judgment.questions["pricing"].priced_in.claims
    assert expectation_ids and pricing_ids
    assert set(expectation_ids).isdisjoint(pricing_ids)

    expectation_claim = next(
        claim for claim in bundle.claims if claim.claim_id == expectation_ids[0]
    )
    for word in ASSET_DIRECTION_WORDS:
        assert word not in expectation_claim.statement
    assert expectation_claim.pricing_detail is None


def test_f3_revision_is_appended_not_overwritten() -> None:
    _, outcomes = load_expectation(SYNTHETIC_GROUP)
    first = first_published_actual(outcomes)
    assert first is not None
    revisions = revisions_of(outcomes, first)
    assert [item.evidence_id for item in revisions] == [
        "ev_actual_CN_CPI_YOY_202611_revised"
    ]
    assert revisions[0].value == 0.2
    # 首发值仍是 0.1：修订不覆盖
    assert first.value == 0.1


def test_f3_surprise_refuses_incomparable_units() -> None:
    snapshots, outcomes = load_expectation(SYNTHETIC_GROUP)
    first = first_published_actual(outcomes)
    assert first is not None
    consensus = snapshots[0]
    mismatched = consensus.__class__(**{**consensus.__dict__, "unit": "亿元"})
    surprise = compare_expectation(mismatched, first)
    assert surprise.direction == "not_comparable"
    assert surprise.comparable is False


# ---------------- ⑦ pricing 三维度子状态 ----------------


def test_f3_pricing_reaction_confirmed_implied_insufficient() -> None:
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    pricing = judgment.questions["pricing"]
    assert pricing.priced_in.status == "confirmed"
    assert pricing.not_priced_in.status == "insufficient"
    assert pricing.not_priced_in.claims == []
    assert pricing.not_priced_in.missing, "未含内容不可判必须写明缺什么"
    assert pricing.repricing_trigger.status == "insufficient"
    assert pricing.repricing_trigger.claims == []
    assert pricing.repricing_trigger.missing, "重定价触发条件不可判必须写明缺什么"
    # 外层按聚合规则只能是 hypothesis
    assert pricing.status == "hypothesis"
    assert judgment.sections["pricing"].status == "hypothesis"


def test_f3_no_priced_in_ratio_anywhere() -> None:
    from aistock_agent.schemas.top_level_contract import (
        contains_precise_pricing_percentage,
    )

    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    dumped = json.dumps(judgment.model_dump(mode="json"), ensure_ascii=False)
    assert "priced_in_ratio" not in dumped
    # Q4 新契约：三句非空，且不得出现精确百分比表述
    for claim in bundle.claims:
        if claim.pricing_detail is None:
            continue
        for text in (
            claim.pricing_detail.priced_in,
            claim.pricing_detail.not_priced_in,
            claim.pricing_detail.repricing_trigger,
        ):
            assert text.strip()
            assert not contains_precise_pricing_percentage(text)


def test_f3_implied_conditions_must_state_missing() -> None:
    """不许用空缺口糊过去：没有说明缺什么就直接拒绝投影。"""
    bundle = build_bundle(SYNTHETIC_GROUP)
    with pytest.raises(ValueError, match="implied_conditions"):
        project_judgment(
            JudgmentInput(
                case=bundle.case,
                slot=bundle.slot,
                claims=bundle.claims,
                thesis="隐含条件不给缺口的非法输入。",
                gaps={},
                implied_conditions_missing=(),
            )
        )


# ---------------- ⑨ 五问缺一项：保留缺口 ----------------


def test_f3_missing_question_keeps_gap() -> None:
    bundle = build_bundle(REAL_GROUP)
    judgment = bundle.judgment()
    expectation = judgment.questions["expectation"]
    assert expectation.status == "insufficient"
    assert expectation.claims == []
    assert expectation.missing == ["pit_consensus"]

    transmission = judgment.questions["transmission"]
    assert transmission.status == "insufficient"
    assert transmission.missing == ["mechanism_evidence"]


def test_f3_missing_question_without_gap_is_rejected() -> None:
    """缺项又不说明缺什么 → 直接报错，不允许生成「看起来完整」的研判。"""
    bundle = build_bundle(REAL_GROUP)
    payload = JudgmentInput(
        case=bundle.case,
        slot=bundle.slot,
        claims=[claim for claim in bundle.claims if claim.question != "expectation"],
        thesis="故意漏掉 expectation 且不给缺口。",
        gaps={"transmission": ("mechanism_evidence",), "pricing": ("valuation_model_and_assumptions",)},
    )
    with pytest.raises(ValueError, match="expectation"):
        project_judgment(payload)


def test_f3_real_case_question_and_attribution_status() -> None:
    bundle = build_bundle(REAL_GROUP)
    expected = bundle.expected
    judgment = bundle.judgment()
    actual = {key: value.status for key, value in judgment.questions.items()}
    assert actual == expected["questions"]
    assert judgment.attribution_status == expected["attribution_status"]
    # V9：归因状态只能有一个来源
    assert judgment.attribution_status == judgment.sections["attribution"].status
    # attribution 只投影前两问
    assert judgment.sections["attribution"].questions == ["world_change", "transmission"]


def test_f3_synthetic_question_status() -> None:
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    actual = {key: value.status for key, value in judgment.questions.items()}
    assert actual == bundle.expected["questions"]
    assert judgment.attribution_status == bundle.expected["attribution_status"]


def test_f3_verify_at_derives_from_invalidation_conditions() -> None:
    bundle = build_bundle(REAL_GROUP)
    judgment = bundle.judgment()
    assert judgment.verify_at == date(2025, 4, 8)
    assert judgment.invalidation_status == "available"


# ---------------- WorldStateView 最小投影 ----------------


def test_f3_world_state_view_minimal_projection() -> None:
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    view = project_world_state_view(judgment, bundle.claims, parent_judgment_id="judgment_prev")

    assert view.scope == "cn_market"
    assert view.method_version == WORLD_MODEL_METHOD_VERSION
    assert view.parent_judgment_id == "judgment_prev"
    assert view.judgment.judgment_id == judgment.judgment_id
    # 状态 claim 只引用 world_change，共识 claim 只引用 expectation
    by_id = {claim.claim_id: claim for claim in bundle.claims}
    assert all(by_id[cid].question == "world_change" for cid in view.state_claim_ids)
    assert all(by_id[cid].question == "expectation" for cid in view.consensus_claim_ids)
    assert view.state_claim_ids == ["claim_20261208_syn_world_change"]
    assert view.consensus_claim_ids == ["claim_20261208_syn_expectation"]


def test_f3_world_state_view_rejects_rhythm_profile() -> None:
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    rhythm = judgment.model_copy(
        update={"case_id": "case_20261208_rhythm_master_market_ALL_1d"}
    )
    with pytest.raises(ValidationError, match="market_insight"):
        WorldStateView(judgment=rhythm, method_version=WORLD_MODEL_METHOD_VERSION)


def test_f3_world_state_view_rejects_unknown_claim() -> None:
    bundle = build_bundle(SYNTHETIC_GROUP)
    judgment = bundle.judgment()
    with pytest.raises(ValidationError, match="claim"):
        WorldStateView(
            judgment=judgment,
            method_version=WORLD_MODEL_METHOD_VERSION,
            state_claim_ids=["claim_not_in_judgment"],
        )


# ---------------- ⑩ 节奏路径不变 ----------------


def _p0_decisions() -> dict[str, DecisionEnvelope]:
    path = P0_FIXTURES / "06_time_chain" / "decisions.json"
    return {
        item["slot"]: DecisionEnvelope.model_validate(item)
        for item in json.loads(path.read_text(encoding="utf-8"))
    }


def test_f3_judgment_reference_does_not_move_position() -> None:
    """A7 的 F3 版本：把真实 judgment_id 挂进 referenced_judgments，仓位逐位不变。"""
    bundle = build_bundle(REAL_GROUP)
    judgment = bundle.judgment()

    before = _p0_decisions()["morning"]
    after = before.model_copy(
        update={"referenced_judgments": [judgment.judgment_id]}
    )
    assert after.position_index == before.position_index
    assert after.position_text == before.position_text
    assert after.ledger == before.ledger
    assert after.branches == before.branches


def test_f3_judgment_has_no_position_field() -> None:
    bundle = build_bundle(REAL_GROUP)
    dumped = bundle.judgment().model_dump()
    for field in ("position_index", "position_text", "position_ledger", "ledger"):
        assert field not in dumped
