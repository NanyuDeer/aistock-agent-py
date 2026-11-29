"""通知投影器：代码模板，≤5 行。

从同一份 ``ProjectionSource`` 派生推送通知（标题+主因、置信度、反证条数、首条观察项），
只读契约字段，不调用 LLM、不修改 source、不二次解读 trace。
"""

from __future__ import annotations

from aistock_agent.projection.base import ProjectionForm
from aistock_agent.projection.contract import ProjectionSource

_EMPTY_CAUSE = "证据不足，未确认主因"
# 通知硬上限：永远不超过 5 行
_MAX_LINES = 5


class NotificationProjector:
    """通知投影器：代码模板，≤5 行，确定性，不调 LLM、不改 source。"""

    form: ProjectionForm = "notification"

    async def render(self, source: ProjectionSource) -> str:
        lines: list[str] = [
            f"A股收盘 {source.trade_date}：{source.primary_cause or _EMPTY_CAUSE}",
            f"置信度：{source.confidence}",
        ]

        counter = source.counter_evidence
        if counter:
            lines.append(f"反证：{len(counter)} 条")

        next_steps = source.next_steps
        if next_steps:
            lines.append(f"观察：{next_steps[0]}")

        return "\n".join(lines[:_MAX_LINES])
