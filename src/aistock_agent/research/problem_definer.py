"""problem_definer — 问题定义节点（研究循环第一环，轻量）。

按 profile 判断：问题类型 / 时间周期 / 单人深研 or 协作。
P1：静态规则为主（深度 profile 走全套、轻量 profile 短路），可选 LLM 兜底。
P3：confidence 差 < 0.15 时才把 collaboration_mode 置为 collaborative。
"""

from __future__ import annotations

from dataclasses import dataclass

from aistock_agent.research.methods.method_selector import select_method

# 深度 profile：走全套研究循环（问题定义 → 方法选择 → 研究 → 反证 → 单写者）
_DEEP_PROFILES = frozenset({"review", "morning", "midday", "wind_leader", "event"})


@dataclass(frozen=True)
class ProblemDefinition:
    worker: str
    problem_type: str  # 方法卡 method_id
    horizon: str  # intraday / daily
    collaboration_mode: str  # solo / collaborative
    deep: bool  # 是否深度 profile


def define_problem(worker: str) -> ProblemDefinition:
    """静态问题定义：worker → 问题类型 / 周期 / 协作模式。

    - 深度 profile 走全套研究循环，轻量 profile 短路（deep=False）。
    - 协作模式默认 solo；P3 在 confidence 差 < 0.15 时再触发 collaborative。
    """
    method_id = select_method(worker)
    deep = worker in _DEEP_PROFILES
    horizon = "intraday" if worker in {"morning", "midday"} else "daily"
    return ProblemDefinition(
        worker=worker,
        problem_type=method_id,
        horizon=horizon,
        collaboration_mode="solo",
        deep=deep,
    )
