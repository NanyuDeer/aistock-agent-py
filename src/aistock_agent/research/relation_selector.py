"""P3 关系选择器：从父判断与当前结论确定性推导 ``relation``。

规范 §5.7 规则 10：relation 必须由结构化字段确定性推导，禁止 LLM 挑选。
本模块只做比较，不读写数据库、不调用模型；父判断缺失时 fail-closed 到
``parent_missing``，绝不猜一个 relation。

典型用法（worker 产出 artifact 前）::

    decision = select_relation(
        parent_judgment_ids=parents,
        parent=JudgmentSnapshot(direction="bullish", confidence=0.7),
        current=JudgmentSnapshot(direction="bearish", confidence=0.6),
    )
    artifact.parent_status = decision.parent_status
    artifact.relation = decision.relation
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from aistock_agent.research.contracts.artifact import (
    ArtifactRelation,
    ParentStatus,
)

Direction = Literal["bullish", "bearish", "neutral"]
#: 仅由 profile 语义显式指定的关系；不能从数值比较推导时必须传入。
RelationIntent = Literal["explain", "verify", "carry_forward"]

_DIRECTIONAL = frozenset({"bullish", "bearish"})


@dataclass(frozen=True)
class JudgmentSnapshot:
    """参与 relation 推导的判断快照（只放可比较的结构化字段）。"""

    direction: Direction | None = None
    confidence: float | None = None
    drivers: tuple[str, ...] = ()
    conditions: tuple[str, ...] = ()
    #: 预期幅度/目标值；用于识别“幅度修正”，无量纲，双方同口径才有意义。
    magnitude: float | None = None
    horizon: str | None = None


@dataclass(frozen=True)
class RelationDecision:
    parent_status: ParentStatus
    relation: ArtifactRelation | None
    reason: str


def _normalized(values: Sequence[str]) -> frozenset[str]:
    return frozenset(value.strip().lower() for value in values if value.strip())


def select_relation(
    *,
    parent_judgment_ids: Sequence[str],
    current: JudgmentSnapshot,
    parent: JudgmentSnapshot | None,
    intent: RelationIntent | None = None,
    parent_available: bool | None = None,
    confidence_eps: float = 0.05,
) -> RelationDecision:
    """按 §5.7 规则 10 推导 relation；无法比较时保守降级。

    ``parent_available`` 用于「父判断已落库、但下游只有 judgment_id 没有结构化
    快照」的场景（review/morning/broadcast 等）：显式传 ``True`` + ``intent``，
    不要构造空 ``JudgmentSnapshot`` 占位。默认 ``None`` 表示按 ``parent`` 是否为
    None 判断（兼容旧调用）。

    优先级（高 → 低）：
    1. 无父 ID 或父快照缺失（且未显式声明 parent_available）→ ``parent_missing``；
    2. 显式 ``intent``（explain / verify / carry_forward，跨期继承无法数值判定）；
    3. 方向反转 → ``reverse``；
    4. 方向弱化（有方向 → neutral）→ ``weaken``；无方向 → 有方向 → ``revise``；
    5. 主因或幅度修正 → ``revise``；
    6. 置信度下降超过 ``confidence_eps`` 或新增条件 → ``weaken``；
    7. 其余同向无修正 → ``confirm``；
    8. 任一侧无方向、又未显式指定 intent → ``explain``（只解释，不改结论）。
    """
    if not parent_judgment_ids or parent_available is False:
        return RelationDecision(
            parent_status="parent_missing", relation=None, reason="no_parent"
        )
    if parent is None and parent_available is not True:
        return RelationDecision(
            parent_status="parent_missing", relation=None, reason="no_parent"
        )

    if intent is not None:
        return RelationDecision(
            parent_status="ok", relation=intent, reason=f"intent:{intent}"
        )

    if parent is None:
        # 父已落库但无结构化快照、又未指定 intent：只能做解释，不能猜方向
        return RelationDecision(
            parent_status="ok", relation="explain", reason="no_parent_snapshot"
        )

    if current.direction is None or parent.direction is None:
        return RelationDecision(parent_status="ok", relation="explain", reason="no_direction")

    if {current.direction, parent.direction} == {"bullish", "bearish"}:
        return RelationDecision(parent_status="ok", relation="reverse", reason="direction_reversed")

    if current.direction == "neutral" and parent.direction in _DIRECTIONAL:
        return RelationDecision(
            parent_status="ok", relation="weaken", reason="direction_softened"
        )
    if parent.direction == "neutral" and current.direction in _DIRECTIONAL:
        return RelationDecision(
            parent_status="ok", relation="revise", reason="direction_added"
        )

    parent_drivers = _normalized(parent.drivers)
    current_drivers = _normalized(current.drivers)
    if parent_drivers and current_drivers and parent_drivers != current_drivers:
        return RelationDecision(parent_status="ok", relation="revise", reason="drivers_changed")

    if (
        current.magnitude is not None
        and parent.magnitude is not None
        and abs(current.magnitude - parent.magnitude) > 1e-9
    ):
        return RelationDecision(
            parent_status="ok", relation="revise", reason="magnitude_changed"
        )

    if _normalized(current.conditions) - _normalized(parent.conditions):
        return RelationDecision(
            parent_status="ok", relation="weaken", reason="conditions_added"
        )

    if (
        current.confidence is not None
        and parent.confidence is not None
        and current.confidence < parent.confidence - confidence_eps
    ):
        return RelationDecision(
            parent_status="ok", relation="weaken", reason="confidence_dropped"
        )

    return RelationDecision(parent_status="ok", relation="confirm", reason="same_direction")
