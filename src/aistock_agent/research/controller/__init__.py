"""研究控制器桥接包（import 不复制）。

brain_v4 已冻结。这里只 re-export brain_v4/controller 的确定性控制逻辑，供
主代码库在"假设版本化回改 + 充分性 + 停止策略"场景复用，不复制任何实现。

吸收范围（总纲 §7.14 精华 6）：
- revision：局部回改决策（RevisionDecision / revise / build_revision_event）
- impact：确定性因果影响遍历（impacted_refs / ImpactResult）
- sufficiency：结构化充分性门禁（evaluate_sufficiency / SufficiencyReport）
- stop_policy：确定性停止策略（evaluate_stop / StopDecision）

注意：planner.py 依赖 brain_v4/graph 的 profile/state，本桥接不引入，避免
把研究内核耦合回 graph 拓扑。
"""

from aistock_agent.brain_v4.controller.impact import ImpactResult, impacted_refs
from aistock_agent.brain_v4.controller.revision import (
    Contradiction,
    RevisionDecision,
    RevisionDecisionAction,
    build_revision_event,
    revise,
)
from aistock_agent.brain_v4.controller.stop_policy import (
    BudgetState,
    StopDecision,
    StopReason,
    evaluate_stop,
)
from aistock_agent.brain_v4.controller.sufficiency import (
    SufficiencyReport,
    SufficiencyScores,
    evaluate_sufficiency,
)

__all__ = [
    # revision
    "Contradiction",
    "RevisionDecision",
    "RevisionDecisionAction",
    "build_revision_event",
    "revise",
    # impact
    "ImpactResult",
    "impacted_refs",
    # sufficiency
    "SufficiencyReport",
    "SufficiencyScores",
    "evaluate_sufficiency",
    # stop_policy
    "BudgetState",
    "StopDecision",
    "StopReason",
    "evaluate_stop",
]
