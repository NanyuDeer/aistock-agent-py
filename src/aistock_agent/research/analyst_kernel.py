"""通用分析师内核 — 从 brain_v4 迁移（只 import 不复制，brain_v4 冻结）。

``run_analyst`` / ``run_analyst_async`` 是档位 2/3 协作层的并行分析师执行器：
``create_agent`` + 工具注入 + 结构化输出（``AnalystResult``）+ token 预算 + 步数上限。

本模块是桥接层：只暴露接口，不复制 brain_v4 的实现，也不改其依赖（contracts /
graph.profiles 仍在 brain_v4 包内，通过 ``aistock_agent.brain_v4`` 引用）。
若未来 brain_v4 依赖链被迁移到 ``research/contracts``，只需改本文件的 import 路径。
"""

from __future__ import annotations

from aistock_agent.brain_v4.analysts.kernel import (
    AnalystResult,
    AnalystStatus,
    StepLimitExceededError,
    TokenBudgetExceededError,
    run_analyst,
    run_analyst_async,
)
from aistock_agent.brain_v4.graph.profiles import RunProfile, get_profile

__all__ = [
    "AnalystResult",
    "AnalystStatus",
    "RunProfile",
    "StepLimitExceededError",
    "TokenBudgetExceededError",
    "get_profile",
    "run_analyst",
    "run_analyst_async",
]
