"""P3 关系选择器：从父判断与当前结论确定性推导 relation（规范 §5.7 规则 10）。

只做结构化比较，不调用 LLM；任何缺失都不能猜，必须落到
``parent_missing`` 或明确的降级 relation。
"""

import pytest

from aistock_agent.research.relation_selector import (
    JudgmentSnapshot,
    select_relation,
)


def _snapshot(**overrides: object) -> JudgmentSnapshot:
    base: dict[str, object] = {
        "direction": "bullish",
        "confidence": 0.7,
        "drivers": ("AI芯片",),
        "conditions": (),
        "magnitude": 1.5,
    }
    base.update(overrides)
    return JudgmentSnapshot(**base)  # type: ignore[arg-type]


def test_no_parent_ids_returns_parent_missing() -> None:
    decision = select_relation(
        parent_judgment_ids=[],
        current=_snapshot(),
        parent=None,
    )

    assert decision.parent_status == "parent_missing"
    assert decision.relation is None
    assert decision.reason == "no_parent"


def test_parent_ids_without_snapshot_is_parent_missing() -> None:
    # 只有 ID、拿不到父判断内容时不能猜 relation
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=_snapshot(),
        parent=None,
    )

    assert decision.parent_status == "parent_missing"
    assert decision.relation is None


def test_parent_available_with_intent_avoids_dummy_snapshot() -> None:
    """父已落库但只有 ID：显式 parent_available + intent 即 ok，不用空快照占位。"""
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=JudgmentSnapshot(),
        parent=None,
        intent="verify",
        parent_available=True,
    )

    assert decision.parent_status == "ok"
    assert decision.relation == "verify"


def test_parent_available_true_without_snapshot_or_intent_falls_back_to_explain() -> None:
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=_snapshot(),
        parent=None,
        parent_available=True,
    )

    assert decision.parent_status == "ok"
    assert decision.relation == "explain"
    assert decision.reason == "no_parent_snapshot"


def test_parent_available_false_forces_parent_missing() -> None:
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=_snapshot(),
        parent=_snapshot(),
        parent_available=False,
    )

    assert decision.parent_status == "parent_missing"
    assert decision.relation is None


@pytest.mark.parametrize("intent", ["explain", "verify", "carry_forward"])
def test_explicit_intent_wins(intent: str) -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(direction="bearish"),
        parent=_snapshot(),
        intent=intent,  # type: ignore[arg-type]
    )

    assert decision.parent_status == "ok"
    assert decision.relation == intent
    assert decision.reason == f"intent:{intent}"


def test_opposite_direction_is_reverse() -> None:
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=_snapshot(direction="bearish"),
        parent=_snapshot(direction="bullish"),
    )

    assert decision.relation == "reverse"
    assert decision.parent_status == "ok"


def test_same_direction_without_changes_is_confirm() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(),
        parent=_snapshot(),
    )

    assert decision.relation == "confirm"
    assert decision.reason == "same_direction"


def test_driver_change_is_revise() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(drivers=("半导体",)),
        parent=_snapshot(drivers=("AI芯片",)),
    )

    assert decision.relation == "revise"
    assert decision.reason == "drivers_changed"


def test_magnitude_change_is_revise() -> None:
    decision = select_relation(
        parent_judgment_ids=["prediction:2026-11-28:market"],
        current=_snapshot(magnitude=0.8),
        parent=_snapshot(magnitude=1.5),
    )

    assert decision.relation == "revise"
    assert decision.reason == "magnitude_changed"


def test_confidence_drop_is_weaken() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(confidence=0.4),
        parent=_snapshot(confidence=0.7),
    )

    assert decision.relation == "weaken"
    assert decision.reason == "confidence_dropped"


def test_confidence_drop_within_eps_is_confirm() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(confidence=0.66),
        parent=_snapshot(confidence=0.7),
        confidence_eps=0.05,
    )

    assert decision.relation == "confirm"


def test_added_conditions_is_weaken() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(conditions=("成交量放大",)),
        parent=_snapshot(conditions=()),
    )

    assert decision.relation == "weaken"
    assert decision.reason == "conditions_added"


def test_directional_to_neutral_is_weaken() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(direction="neutral"),
        parent=_snapshot(direction="bullish"),
    )

    assert decision.relation == "weaken"
    assert decision.reason == "direction_softened"


def test_missing_direction_falls_back_to_explain() -> None:
    # 无法比较方向时只解释上游，不改结论
    decision = select_relation(
        parent_judgment_ids=["review:2026-11-28"],
        current=_snapshot(direction=None),
        parent=_snapshot(direction="bullish"),
    )

    assert decision.relation == "explain"
    assert decision.reason == "no_direction"


def test_missing_confidence_does_not_trigger_weaken() -> None:
    decision = select_relation(
        parent_judgment_ids=["morning:2026-11-28"],
        current=_snapshot(confidence=None),
        parent=_snapshot(confidence=0.9),
    )

    assert decision.relation == "confirm"


def test_select_relation_is_deterministic() -> None:
    kwargs = {
        "parent_judgment_ids": ["morning:2026-11-28"],
        "current": _snapshot(confidence=0.4),
        "parent": _snapshot(confidence=0.8),
    }
    assert select_relation(**kwargs) == select_relation(**kwargs)
