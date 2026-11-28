"""P4 单元测试：验证学习闭环（验证桥接 / 契约·控制器桥接 / 方法卡评测 / A/B 晋级）。

覆盖：
- research/verification 桥接：classify_error / verify_judgment / Verifier 可用；
- research/contracts / research/controller 桥接：契约与控制逻辑 import 不复制；
- 六类记忆：METHOD/CASE 已落地，FACT/CLAIM/JUDGMENT/GOV 渐进目标；
- 方法卡评测：必备字段缺失 → 不可评测；
- 配对 A/B：新卡不劣于旧卡才晋级；
- ErrorTags → MethodCandidate 草稿（永不写生产）；
- method_selector 读 method_version + 离线晋级推算（只读）。

全部测试离线、确定性、不触网。
"""

from __future__ import annotations

import datetime

import pytest

from aistock_agent.brain_v4.learning.candidates import (
    MethodCandidate,
    create_candidate,
    record_replay,
)
from aistock_agent.research.controller import evaluate_stop, impacted_refs
from aistock_agent.research.contracts import Hypothesis, V4Judgment
from aistock_agent.research.methods.evaluator import (
    ABComparison,
    MethodCardEvaluation,
    compare_method_ab,
    candidate_from_error_tags,
    evaluate_method_card,
    promote_after_ab,
)
from aistock_agent.research.methods.method_selector import (
    next_promoted_version,
    read_method_version,
)
from aistock_agent.research.verification import (
    ErrorTag,
    Verifier,
    classify_error,
    verify_judgment,
)
from aistock_agent.research.verification.memory_kinds import (
    landed_memory_kinds,
    planned_memory_kinds,
)

_TZ = datetime.timezone(datetime.timedelta(hours=8))
_AS_OF = datetime.datetime(2026, 11, 26, 15, 30, tzinfo=_TZ)
_CUTOFF = datetime.datetime(2026, 11, 26, 15, 0, tzinfo=_TZ)


# ---------------------------------------------------------------------------
# 验证桥接
# ---------------------------------------------------------------------------


def _judgment(confidence: float = 0.72, decision: str = "accept") -> V4Judgment:
    return V4Judgment(
        judgment_id="jdg_p4_bridge",
        run_id="run_p4_bridge",
        profile="market_trace",
        subject_type="market",
        subject_code="000001.SH",
        horizon="1d",
        as_of=_AS_OF,
        data_cutoff=_CUTOFF,
        snapshot_id="trace-20261126-test",
        decision=decision,  # type: ignore[arg-type]
        status="ok",  # type: ignore[arg-type]
        stop_reason="sufficient",
        confidence=confidence,
        config_version="cfg_v1",
        model_version="v1",
        prompt_version="p1",
        method_version="method_v1",
        created_at=_AS_OF,
    )


def test_verification_bridge_classify_error() -> None:
    tags = classify_error(
        direction_match=False,
        cause_match=False,
        confidence=0.9,
        high_confidence_threshold=0.7,
    )
    assert "direction_wrong" in tags
    assert "overconfidence" in tags


def test_verification_bridge_verify_judgment_cause_wrong_only() -> None:
    from aistock_agent.research.verification import ObservedOutcome

    record = verify_judgment(
        _judgment(),
        expected_direction="down",
        expected_primary_cause="style_divergence",
        observed=ObservedOutcome(
            direction="down",
            primary_cause="liquidity_contraction",
            observed_at=_AS_OF + datetime.timedelta(days=1),
        ),
    )
    assert record.direction_match is True
    assert record.cause_match is False
    assert "cause_wrong" in record.error_tags
    assert "direction_wrong" not in record.error_tags


def test_verification_bridge_verifier_append_only() -> None:
    from aistock_agent.research.verification import ObservedOutcome

    verifier = Verifier()
    verifier.verify(
        _judgment(),
        expected_direction="down",
        expected_primary_cause="style_divergence",
        observed=ObservedOutcome(
            direction="down", primary_cause="style_divergence", observed_at=_AS_OF
        ),
    )
    assert len(verifier.records) == 1


def test_memory_kinds_p4_landed() -> None:
    assert set(landed_memory_kinds()) == {"CASE", "METHOD"}
    assert set(planned_memory_kinds()) == {"FACT", "CLAIM", "JUDGMENT", "GOV"}


# ---------------------------------------------------------------------------
# 契约 / 控制器桥接
# ---------------------------------------------------------------------------


def test_contracts_bridge_hypothesis_versioned_ref() -> None:
    hyp = Hypothesis(
        hypothesis_id="hyp_x",
        version=1,
        statement="风格切换是主因",
        status="supported",
        prior_confidence=0.6,
        disconfirmers=["北向持续净流入"],
        scope="market_trace",
    )
    assert hyp.ref == "hyp_x:v1"
    assert isinstance(_judgment(), V4Judgment)


def test_controller_bridge_evaluate_stop() -> None:
    from aistock_agent.research.contracts import RoundLedger
    from aistock_agent.research.controller import BudgetState

    ledger = RoundLedger(
        round_no=0,
        next_action="continue",
        progress_score=0.5,
        stall_count=0,
        revision_budget_left=4,
    )
    budget = BudgetState(tokens_remaining=100, steps_remaining=5, wall_time_remaining_s=60)
    decision = evaluate_stop(ledger, budget)
    assert decision.stop is False
    assert decision.reason == "continue"


def test_controller_bridge_impacted_refs() -> None:
    from aistock_agent.research.contracts import CausalEdge

    edge = CausalEdge(
        edge_id="e1",
        from_node="hyp_a:v1",
        to_node="claim_1",
        mechanism="m",
        edge_type="inference",
        confidence=0.5,
        valid_time=_AS_OF,
        magnitude_check="m",
        counterfactual_check="c",
    )
    result = impacted_refs([edge], "hyp_a:v1")
    assert result.impacted_claim_ids == ["claim_1"]


# ---------------------------------------------------------------------------
# 方法卡评测
# ---------------------------------------------------------------------------


def _full_method_card() -> dict[str, object]:
    return {
        "method_id": "market_trace",
        "version": "1",
        "name": "市场追因",
        "applicable_problems": ["大盘为何涨跌"],
        "inapplicable_problems": ["个股估值"],
        "research_steps": ["形成竞争假设"],
        "evidence_requirements": ["每条假设至少 1 条证据"],
        "falsification_conditions": ["出现时间顺序矛盾"],
        "stop_conditions": ["证据不足时降级"],
        "output_structure": ["primary_chain"],
        "failure_cases": ["把外围情绪当主因"],
        "eval_cases": [],
    }


def test_evaluate_method_card_evaluable() -> None:
    result = evaluate_method_card(_full_method_card())
    assert isinstance(result, MethodCardEvaluation)
    assert result.evaluable is True
    assert result.missing_fields == []


def test_evaluate_method_card_missing_required_fields() -> None:
    card = _full_method_card()
    card.pop("falsification_conditions")
    card["failure_cases"] = []
    result = evaluate_method_card(card)
    assert result.evaluable is False
    assert set(result.missing_fields) == {"falsification_conditions", "failure_cases"}


def test_real_method_card_is_evaluable() -> None:
    from aistock_agent.research.methods.method_selector import load_method_card

    card = load_method_card("market_trace")
    assert evaluate_method_card(card).evaluable is True


# ---------------------------------------------------------------------------
# 配对 A/B 晋级
# ---------------------------------------------------------------------------


def test_compare_method_ab_promotes_when_not_worse() -> None:
    result = compare_method_ab(
        case_ids=["c1", "c2", "c3"],
        old_scores={"c1": 0.5, "c2": 0.6, "c3": 0.4},
        new_scores={"c1": 0.5, "c2": 0.7, "c3": 0.4},
    )
    assert result.promote is True
    assert result.degraded_case_ids == []


def test_compare_method_ab_rejects_when_any_case_degraded() -> None:
    result = compare_method_ab(
        case_ids=["c1", "c2"],
        old_scores={"c1": 0.5, "c2": 0.6},
        new_scores={"c1": 0.4, "c2": 0.9},
    )
    assert result.promote is False
    assert result.degraded_case_ids == ["c1"]


def test_compare_method_ab_requires_paired_scores() -> None:
    with pytest.raises(ValueError):
        compare_method_ab(
            case_ids=["c1", "c2"],
            old_scores={"c1": 0.5},
            new_scores={"c1": 0.5, "c2": 0.6},
        )


# ---------------------------------------------------------------------------
# ErrorTags → MethodCandidate → 离线 A/B 晋级
# ---------------------------------------------------------------------------


def test_candidate_from_error_tags_is_draft() -> None:
    candidate = candidate_from_error_tags(
        candidate_id="cand_p4",
        feature_id="market_trace",
        new_method_version="2",
        error_tags=["direction_wrong", "overconfidence"],
        source_run_ids=["run_1"],
    )
    assert isinstance(candidate, MethodCandidate)
    assert candidate.status == "draft"
    assert candidate.draft is True
    assert candidate.applied_to_production is False
    assert "方向判定" in candidate.change_summary
    assert "置信校准" in candidate.change_summary


def test_promote_after_ab_gates_on_comparison() -> None:
    candidate = record_replay(
        create_candidate(
            candidate_id="cand_p4",
            feature_id="market_trace",
            method_version="2",
            change_summary="修方向",
            rationale="回放稳健",
            source_run_ids=["run_1"],
        ),
        replay_case_ids=["c1", "c2"],
    )
    ok = ABComparison(
        promote=True, old_mean=0.5, new_mean=0.55, per_case_deltas={}, degraded_case_ids=[], reason="达标"
    )
    promoted = promote_after_ab(candidate, comparison=ok, comparison_id="cmp_1")
    assert promoted.status == "ab_passed"
    assert promoted.applied_to_production is False


def test_promote_after_ab_rejects_on_degraded() -> None:
    candidate = record_replay(
        create_candidate(
            candidate_id="cand_p4",
            feature_id="market_trace",
            method_version="2",
            change_summary="修方向",
            rationale="回放",
            source_run_ids=["run_1"],
        ),
        replay_case_ids=["c1"],
    )
    bad = ABComparison(
        promote=False, old_mean=0.5, new_mean=0.4, per_case_deltas={}, degraded_case_ids=["c1"], reason="退化"
    )
    rejected = promote_after_ab(candidate, comparison=bad, comparison_id="cmp_1")
    assert rejected.status == "rejected"


def test_promote_after_ab_requires_replay_passed() -> None:
    draft = create_candidate(
        candidate_id="cand_p4",
        feature_id="market_trace",
        method_version="2",
        change_summary="x",
        rationale="y",
    )
    ok = ABComparison(
        promote=True, old_mean=0.5, new_mean=0.5, per_case_deltas={}, degraded_case_ids=[], reason="ok"
    )
    with pytest.raises(ValueError):
        promote_after_ab(draft, comparison=ok, comparison_id="cmp_1")


# ---------------------------------------------------------------------------
# method_selector 读版本 + 离线晋级推算
# ---------------------------------------------------------------------------


def test_read_method_version() -> None:
    assert read_method_version("market_trace") == "1"
    assert read_method_version("nonexistent") == ""


def test_next_promoted_version_only_from_ab_passed() -> None:
    candidates = [
        record_replay(
            create_candidate(
                candidate_id="c1",
                feature_id="market_trace",
                method_version="2",
                change_summary="x",
                rationale="y",
            ),
            replay_case_ids=["c1"],
        ),
    ]
    assert next_promoted_version("market_trace", candidates) is None

    from aistock_agent.research.methods.evaluator import promote_after_ab

    ok = ABComparison(
        promote=True, old_mean=0.5, new_mean=0.6, per_case_deltas={}, degraded_case_ids=[], reason="达标"
    )
    ab_passed = promote_after_ab(candidates[0], comparison=ok, comparison_id="cmp_1")
    assert next_promoted_version("market_trace", [ab_passed]) == "2"
