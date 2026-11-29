"""投影器接口：同一判断 → 不同形态（长文 / 卡片 / 通知）。

- ``Projector``：只读投影，产生 view 文本，不修改 source。
- ``TraceProjector``：可回写投影，长文 narrative 属于判断的一部分，需回写 trace。
"""

from __future__ import annotations

from typing import Literal, Protocol

from aistock_agent.projection.contract import ProjectionSource
from aistock_agent.schemas.market_trace import MarketTraceResult

ProjectionForm = Literal["long_form", "card", "notification"]


class Projector(Protocol):
    """只读投影器。"""

    form: ProjectionForm

    async def render(self, source: ProjectionSource) -> str: ...


class TraceProjector(Projector, Protocol):
    """可回写投影器（card/notification 不实现 apply）。"""

    async def apply(self, source: ProjectionSource) -> MarketTraceResult: ...
