"""P3 档位路由单元测试：确定性路由 + 冲突/影响度辅助（无 LLM）。"""

from aistock_agent.research.collaboration import (
    LIGHT_PROFILES,
    compute_conflict_score,
    compute_impact,
    route_collaboration,
)
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _set_status(trace, candidate_id: str, status: str):
    for c in trace.candidates:
        if c.id == candidate_id:
            c.status = status
    return trace


# ── route_collaboration ──


def test_route_light_profile_always_tier0():
    for profile in ("chat", "alert", "hot_burst", "broadcast", "rhythm_master"):
        assert (
            route_collaboration(
                profile, conflict_score=1.0, impact="high", depth=True, confidence="high"
            )
            == 0
        )


def test_route_not_deep_tier0():
    assert (
        route_collaboration("stock", conflict_score=1.0, impact="high", depth=False, confidence="high")
        == 0
    )


def test_route_deep_default_tier1():
    assert route_collaboration("review", conflict_score=0.0, impact="medium", depth=True) == 1


def test_route_tier2_when_conflict_close():
    assert route_collaboration("review", conflict_score=1.0, impact="medium", depth=True) == 2


def test_route_tier2_respects_threshold():
    # 冲突 0.5 < 默认阈值 1.0 → 档位 1
    assert (
        route_collaboration("review", conflict_score=0.5, impact="medium", depth=True) == 1
    )
    # 阈值降到 0.5 → 档位 2
    assert (
        route_collaboration(
            "review", conflict_score=0.5, impact="medium", depth=True, conflict_threshold=0.5
        )
        == 2
    )


def test_route_tier3_high_impact_high_confidence():
    assert route_collaboration("review", conflict_score=0.0, impact="high", depth=True, confidence="high") == 3


def test_route_tier3_needs_both_high():
    # 只有 impact=high 或只有 confidence=high 都不升档 3
    assert route_collaboration("review", conflict_score=0.0, impact="high", depth=True, confidence="medium") == 1
    assert route_collaboration("review", conflict_score=0.0, impact="medium", depth=True, confidence="high") == 1


def test_route_deterministic():
    args = dict(profile="review", conflict_score=1.0, impact="high", depth=True, confidence="high")
    assert route_collaboration(**args) == route_collaboration(**args)


# ── compute_conflict_score ──


def test_conflict_score_tie_when_both_supported():
    trace = _make_valid_trace()
    # 让 alternative 也变 supported → 主假设与竞争假设并列
    assert trace.alternative_chain_id is not None
    _set_status(trace, trace.alternative_chain_id, "supported")
    assert compute_conflict_score(trace) == 1.0


def test_conflict_score_weak_alternative():
    # 默认 primary=supported + alternative=weak → 0.5
    trace = _make_valid_trace()
    assert compute_conflict_score(trace) == 0.5


def test_conflict_score_no_competitor():
    trace = _make_valid_trace()
    trace.alternative_chain_id = None
    for c in trace.candidates:
        if c.id != trace.primary_chain_id:
            c.status = "rejected"
    assert compute_conflict_score(trace) == 0.0


def test_conflict_score_skips_non_attributed():
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    assert compute_conflict_score(trace) == 0.0


# ── compute_impact ──


def test_compute_impact_reads_primary_severity():
    snapshot = _make_valid_snapshot()
    primary = snapshot.phenomenon_discovery.primary
    assert primary is not None
    high = primary.model_copy(update={"severity": "high"})
    snap = snapshot.model_copy(
        update={
            "phenomenon_discovery": snapshot.phenomenon_discovery.model_copy(
                update={"primary": high}
            )
        }
    )
    assert compute_impact(snap) == "high"


def test_compute_impact_returns_valid_literal():
    impact = compute_impact(_make_valid_snapshot())
    assert impact in {"high", "medium", "low"}


def test_light_profiles_excludes_deep():
    assert "review" not in LIGHT_PROFILES
    assert "morning" not in LIGHT_PROFILES
