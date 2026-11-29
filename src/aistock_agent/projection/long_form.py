"""长文投影器：LLM 从 source 生成叙事性结论 + 投影层三字段。

P0-RK-05 起，单写者实现（prompt / 生成 / 裁决校验 / 回写）移回
``research/judgment_writer.py``；本模块只保留投影层的渲染模板。
``apply`` 委托 research 的 ``render_long_form_narrative``（行为不变），
投影层依赖 research，反向禁止。
"""

from __future__ import annotations

from aistock_agent.projection.base import JudgmentView, ProjectionForm
from aistock_agent.projection.contract import ProjectionSource
from aistock_agent.research.judgment_writer import (
    _as_str_list,
    generate_adjudication_fields,
    render_long_form_narrative,
)
from aistock_agent.schemas.market_trace import MarketTraceResult


def _pick_list(
    fields: dict[str, object],
    key: str,
    fallback: list[str],
) -> list[str]:
    """fields 优先，契约字段兜底。"""
    items = _as_str_list(fields.get(key))
    return items or fallback


class LongFormProjector:
    """长文投影器：可回写（narrative 属于判断本身）。"""

    form: ProjectionForm = "long_form"

    def __init__(self, llm: object, *, adjudicate: bool = True) -> None:
        self._llm = llm
        self._adjudicate = adjudicate

    async def apply(self, source: ProjectionSource) -> MarketTraceResult:
        return await render_long_form_narrative(
            source.trace,
            source.snapshot,
            self._llm,
            adjudicate=self._adjudicate,
        )

    async def render(self, source: JudgmentView) -> str:
        """渲染长文 view；summary 已存在时不再调用 LLM（避免二次调用）。

        长文叙事依赖 trace/snapshot（scenarios/失效条件/来源全集），
        midday/event 的通用 judgment 不满足该契约，显式拒绝而非静默降级。
        """
        if not isinstance(source, ProjectionSource):
            raise TypeError("long_form projector requires ProjectionSource")
        if source.summary:
            fields: dict[str, object] = {}
        else:
            fields = await generate_adjudication_fields(
                source.trace, source.snapshot, self._llm
            )

        summary = fields.get("attribution_summary")
        headline = (
            summary if isinstance(summary, str) and summary.strip() else None
        ) or source.summary or source.primary_cause or "证据不足，未确认主因"

        lines: list[str] = [
            f"# A股收盘溯源｜{source.trade_date}",
            f"主因：{headline}",
            f"置信度：{source.confidence}",
        ]

        scenarios = _pick_list(fields, "scenarios", source.scenarios)
        if scenarios:
            lines.extend(["", "## 情景", *(f"- {item}" for item in scenarios)])

        invalidation = _pick_list(
            fields, "invalidation_conditions", source.invalidation_conditions
        )
        if invalidation:
            lines.extend(["", "## 失效条件", *(f"- {item}" for item in invalidation)])

        next_steps = _pick_list(fields, "observation_items", source.next_steps)
        if next_steps:
            lines.extend(["", "## 下一步", *(f"- {item}" for item in next_steps)])

        if source.sources:
            lines.extend(
                [
                    "",
                    "## 来源",
                    *(
                        f"- [{ref.source_id}] {ref.provider}｜{ref.title}"
                        for ref in source.sources
                    ),
                ]
            )

        return "\n".join(lines)
