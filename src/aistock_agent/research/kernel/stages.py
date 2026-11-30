"""研究内核 Stage 协议：一次 run 的上下文 + 可插拔阶段。

P1-1a 只定义骨架，不承载具体业务：review/morning 等 profile 后续把
「研究 → 门禁 → 增强 → 单写者 → 投影」拆成 Stage，由 ``runner.run_profile``
按顺序串起来。这里不读 settings、不碰 LLM/DB，保证 runner 可被任意 profile
复用、也可在无外部依赖的单测里跑通。

``ledger`` 复用 review 研究链的 run 级证据账本
（``on_demand_search.EvidenceLedger``，append-only）；仅为类型注解而导入，
不在运行时加载（避免把 langchain 等重依赖拖进这个骨架）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from aistock_agent.research.on_demand_search import EvidenceLedger


@dataclass
class StageContext:
    """一次研究 run 在 Stage 之间流转的上下文。

    Stage 约定原地修改 ``metadata`` / ``ledger`` 后返回同一个对象；
    runner 不复制上下文，保证各阶段看到的是累积后的状态。
    """

    run_id: str
    profile: str
    as_of: datetime
    data_cutoff: datetime
    snapshot_id: str
    ledger: EvidenceLedger | None = None
    metadata: dict[str, object] = field(default_factory=dict)


class Stage(Protocol):
    """可插拔阶段：自身决定是否启用，并把上下文传给下一个阶段。"""

    name: str

    def enabled(self, context: StageContext) -> bool:
        """当前上下文下是否执行本阶段（默认实现由各 Stage 提供）。"""
        ...

    async def run(self, context: StageContext) -> StageContext:
        """执行阶段并返回（通常是同一个）上下文。"""
        ...
