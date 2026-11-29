"""卡片投影器：代码模板确定性渲染。

从同一份 ``ProjectionSource`` 派生短卡片（标题 + 主因 + 置信度 + 反证 + 下一步 + 来源），
只读契约字段，不调用 LLM、不修改 source、不二次解读 trace。
"""

from __future__ import annotations

from aistock_agent.projection.base import ProjectionForm
from aistock_agent.projection.contract import ProjectionSource

# 证据不足时的统一占位文案（与长文/通知保持一致）
_EMPTY_CAUSE = "证据不足，未确认主因"
# 反证 / 下一步 / 来源各最多展示 3 条，保持卡片紧凑
_MAX_REFS = 3


class CardProjector:
    """卡片投影器：代码模板，确定性渲染，不调 LLM、不改 source。"""

    form: ProjectionForm = "card"

    async def render(self, source: ProjectionSource) -> str:
        lines: list[str] = [
            f"【A股收盘溯源】{source.trade_date}",
            f"主因：{source.primary_cause or _EMPTY_CAUSE}",
            f"置信度：{source.confidence}",
        ]

        counter = source.counter_evidence[:_MAX_REFS]
        if counter:
            lines.append("反证：" + "；".join(ref.title for ref in counter))

        next_steps = source.next_steps[:_MAX_REFS]
        if next_steps:
            lines.append("下一步：" + "；".join(next_steps))

        sources = source.sources[:_MAX_REFS]
        if sources:
            lines.append(
                "来源："
                + "、".join(f"{ref.provider}｜{ref.title}" for ref in sources)
            )

        return "\n".join(lines)
