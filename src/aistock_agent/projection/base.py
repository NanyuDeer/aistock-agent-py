"""投影器接口：同一判断 → 不同形态（长文 / 卡片 / 通知）。

- ``JudgmentView``：任何 source（review/midday/event）都满足的契约字段。
- ``Projector``：只读投影，产生 view 文本，不修改 source。
- ``TraceProjector``：可回写投影，长文 narrative 属于判断的一部分，需回写 trace。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from aistock_agent.projection.contract import EvidenceRef, ProjectionSource
from aistock_agent.schemas.market_trace import MarketTraceResult

ProjectionForm = Literal["long_form", "card", "notification"]


class JudgmentView(Protocol):
    """投影契约字段：任何 source（review/midday/event）都暴露这些属性。

    属性统一声明为只读 property：dataclass 普通字段与 dataclass property
    都能结构化满足，便于 midday/event 的通用 ``Judgment`` 直接复用渲染器。
    """

    @property
    def trade_date(self) -> str: ...

    @property
    def card_title(self) -> str: ...

    @property
    def notification_prefix(self) -> str: ...

    @property
    def confidence(self) -> str: ...

    @property
    def primary_cause(self) -> str | None: ...

    @property
    def counter_evidence(self) -> Sequence[EvidenceRef]: ...

    @property
    def next_steps(self) -> Sequence[str]: ...

    @property
    def sources(self) -> Sequence[EvidenceRef]: ...


class Projector(Protocol):
    """只读投影器。"""

    form: ProjectionForm

    async def render(self, source: JudgmentView) -> str: ...


class TraceProjector(Projector, Protocol):
    """可回写投影器（card/notification 不实现 apply）。"""

    async def apply(self, source: ProjectionSource) -> MarketTraceResult: ...
