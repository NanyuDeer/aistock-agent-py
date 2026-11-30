"""P2 risk_override 单元测试：保守风险覆盖（确定性，只降不升）。"""

from aistock_agent.research.risk_override import risk_override
from tests.unit.test_review_validation import _make_valid_trace


def test_risk_override_downgrades_high_with_unresolved():
    """confidence=high + unresolved_questions 非空 → 降 medium。"""
    trace = _make_valid_trace()  # confidence="high" + unresolved_questions 非空
    out = risk_override(trace)
    assert out.confidence == "medium"


def test_risk_override_downgrades_high_with_counter_evidence():
    """confidence=high + 主假设有反证 → 降 medium。"""
    trace = _make_valid_trace()
    trace.confidence = "high"
    trace.unresolved_questions = []
    primary = next(c for c in trace.candidates if c.id == trace.primary_chain_id)
    primary.counter_evidence_ids = ["INDEX_000001_SH"]
    out = risk_override(trace)
    assert out.confidence == "medium"


def test_risk_override_keeps_medium():
    """confidence=medium → 保持（只降不升）。"""
    trace = _make_valid_trace()
    trace.confidence = "medium"
    out = risk_override(trace)
    assert out.confidence == "medium"


def test_risk_override_skips_insufficient():
    """insufficient → 不强行解释，保持。"""
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    out = risk_override(trace)
    assert out.confidence == trace.confidence
