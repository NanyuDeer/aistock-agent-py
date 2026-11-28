"""P0 改动 1 单元测试：custom 候选槽 + 校验放宽（4 类 + 可选第 5 条 custom）。

覆盖：
- CandidateExplanation.category 接受 "custom"、拒绝未知值
- validate_trace_against_snapshot 允许 4~5 条候选（4 类必含 + custom 可选）
- 少于 4 条 / 多于 5 条 / custom id 不等于 category 均拒绝
- 恰好 4 条（无 custom）仍通过（回归）
"""

import copy

import pytest
from pydantic import ValidationError

from aistock_agent.agents.workers.review import validate_trace_against_snapshot
from aistock_agent.schemas.market_trace import CandidateExplanation
from tests.unit.test_review_validation import (
    _make_valid_snapshot,
    _make_valid_trace,
)


def _make_custom_candidate() -> CandidateExplanation:
    """构造一条合法的 custom 候选（rejected，无链，不干扰主因选择）。"""
    return CandidateExplanation(
        id="custom",
        category="custom",
        status="rejected",
        verdict="某量化基金盘中被强平引发流动性踩踏",
        chain=None,
        supporting_evidence_ids=[],
        counter_evidence_ids=[],
    )


def test_custom_category_accepted_by_schema():
    """category="custom" 应通过 schema 校验。"""
    candidate = _make_custom_candidate()
    assert candidate.category == "custom"


def test_unknown_category_rejected_by_schema():
    """未知 category 应被 Pydantic Literal 拒绝。"""
    with pytest.raises(ValidationError):
        CandidateExplanation(
            id="foo",
            category="foo",
            status="rejected",
            verdict="x",
            chain=None,
            supporting_evidence_ids=[],
            counter_evidence_ids=[],
        )


def test_five_candidates_with_custom_passes():
    """4 个固定类别 + 1 条 custom 应通过校验。"""
    snapshot = _make_valid_snapshot(morning_forecast=None)
    trace = _make_valid_trace(prediction_validation=None)
    trace.candidates.append(_make_custom_candidate())

    # 期望不抛 ValueError
    validate_trace_against_snapshot(trace, snapshot)


def test_four_candidates_still_passes():
    """恰好 4 条（无 custom）仍通过（回归）。"""
    snapshot = _make_valid_snapshot(morning_forecast=None)
    trace = _make_valid_trace(prediction_validation=None)

    validate_trace_against_snapshot(trace, snapshot)


def test_three_candidates_rejected():
    """少于 4 条候选应被拒绝。"""
    snapshot = _make_valid_snapshot(morning_forecast=None)
    trace = _make_valid_trace(prediction_validation=None)
    trace.candidates = trace.candidates[:3]

    with pytest.raises(ValueError, match="candidate categories are incomplete"):
        validate_trace_against_snapshot(trace, snapshot)


def test_six_candidates_rejected():
    """多于 5 条候选应被拒绝。"""
    snapshot = _make_valid_snapshot(morning_forecast=None)
    trace = _make_valid_trace(prediction_validation=None)
    trace.candidates.append(_make_custom_candidate())
    trace.candidates.append(
        CandidateExplanation(
            id="custom",
            category="custom",
            status="insufficient",
            verdict="重复的 custom 候选",
            chain=None,
            supporting_evidence_ids=[],
            counter_evidence_ids=[],
        )
    )

    with pytest.raises(ValueError, match="candidate categories are incomplete"):
        validate_trace_against_snapshot(trace, snapshot)


def test_custom_id_must_equal_category():
    """custom 候选的 id 必须等于 category（现有 id==category 约束不变）。"""
    snapshot = _make_valid_snapshot(morning_forecast=None)
    trace = _make_valid_trace(prediction_validation=None)
    trace.candidates.append(
        CandidateExplanation(
            id="custom_quant",
            category="custom",
            status="rejected",
            verdict="x",
            chain=None,
            supporting_evidence_ids=[],
            counter_evidence_ids=[],
        )
    )

    with pytest.raises(ValueError, match="candidate categories are incomplete"):
        validate_trace_against_snapshot(trace, snapshot)
