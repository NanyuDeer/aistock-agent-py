"""研究内核通用 runner（P1-1a）：Stage 协议 + 顺序编排。

后续 P1-1b/1c 把 review 的增强链/研究链拆成 Stage 接进来；本包只提供骨架，
不依赖 settings、LLM 或 DB。
"""

from aistock_agent.research.kernel.runner import run_profile
from aistock_agent.research.kernel.stages import Stage, StageContext

__all__ = ["Stage", "StageContext", "run_profile"]
