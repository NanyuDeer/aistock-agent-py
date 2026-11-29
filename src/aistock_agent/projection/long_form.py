"""长文投影器：LLM 从 source 生成叙事性结论 + 投影层三字段。

本模块逻辑逐字迁自 ``research/judgment_writer.py``（C13 阶段 1，行为不变）：
prompt、context 结构、降级日志、summary 截断规则全部保持一致；
``judgment_writer`` 保留为薄兼容入口。
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.projection.base import JudgmentView, ProjectionForm
from aistock_agent.projection.contract import ProjectionSource
from aistock_agent.research import parse_llm_json
from aistock_agent.research.token_meter import meter_kwargs
from aistock_agent.schemas.market_trace import MarketTraceResult, MarketTraceSnapshot

logger = structlog.get_logger()

_JUDGMENT_WRITER_PROMPT = """你是单写者裁决分析师。汇总所有候选假设与反证，做最终裁决，
输出严格 JSON。

【任务】
1. 读入所有候选（category/status/verdict/supporting/counter）与主因/备选链。
2. 判断哪个假设最被证据支持（结合反证）。
3. 生成一句话叙事性结论 attribution_summary（30-40 字，讲主因本身，不罗列现象/数据）。
4. 生成投影层三字段：
   - scenarios：情景（基准/乐观/悲观，各一句，最多 3 条）
   - invalidation_conditions：失效条件（什么证据/变化能推翻当前判断，最多 3 条）
   - observation_items：观察项（后续需跟踪的变量/指标，最多 3 条）

【输出格式】仅输出 JSON：
{
  "attribution_summary": "一句话叙事性结论",
  "scenarios": ["基准：...", "乐观：...", "悲观：..."],
  "invalidation_conditions": ["...", "..."],
  "observation_items": ["...", "..."]
}

【硬约束】
- attribution_summary 语义必须与 primary_chain_id（或最被支持的候选）一致。
- 不得引入输入里没有的事实。
- 三字段均可为空数组（证据不足时）。
只输出 JSON。"""


def _as_str_list(value: object) -> list[str]:
    """把 LLM 输出的列表收敛为去重后的非空字符串列表。"""
    if not isinstance(value, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        s = str(item).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _clip_summary(text: str, limit: int = 40) -> str:
    """超长时在句读边界截断，至少保留 20 字（与旧 attribution_summary 30-40 字语义一致）。"""
    if len(text) <= limit:
        return text
    truncated = text[:limit]
    for sep in ("。", "；", "，", "、"):
        idx = truncated.rfind(sep)
        if idx >= 20:
            return truncated[: idx + 1]
    return truncated


async def generate_narrative_fields(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> dict[str, object]:
    """调用单写者 LLM，返回有效的叙事字段（不含无效/空字段）。

    - status 非 confirmed/hypothesis：直接返回空 dict（不强行解释）。
    - LLM/解析失败：记 ``judgment_writer_llm_failed`` 后返回空 dict（调用方降级）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return {}

    context = {
        "attribution_status": trace.attribution_status,
        "primary_chain_id": trace.primary_chain_id,
        "alternative_chain_id": trace.alternative_chain_id,
        "candidates": [
            {
                "id": c.id,
                "category": c.category,
                "status": c.status,
                "verdict": c.verdict,
                "supporting_evidence_ids": c.supporting_evidence_ids,
                "counter_evidence_ids": c.counter_evidence_ids,
            }
            for c in trace.candidates
        ],
    }
    try:
        result = await llm.ainvoke(  # type: ignore[attr-defined]
            [
                SystemMessage(content=_JUDGMENT_WRITER_PROMPT),
                HumanMessage(content=json.dumps(context, ensure_ascii=False)),
            ],
            **meter_kwargs(),
        )
        raw = result.content if isinstance(result.content, str) else str(result.content)
        parsed = parse_llm_json(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning("judgment_writer_llm_failed", error=str(e))
        return {}

    fields: dict[str, object] = {}
    summary = parsed.get("attribution_summary")
    if isinstance(summary, str) and summary.strip():
        fields["attribution_summary"] = _clip_summary(summary.strip())

    scenarios = _as_str_list(parsed.get("scenarios"))
    if scenarios:
        fields["scenarios"] = scenarios
    invalidation = _as_str_list(parsed.get("invalidation_conditions"))
    if invalidation:
        fields["invalidation_conditions"] = invalidation
    observations = _as_str_list(parsed.get("observation_items"))
    if observations:
        fields["observation_items"] = observations
    return fields


def apply_narrative_fields(
    trace: MarketTraceResult,
    fields: Mapping[str, object],
) -> MarketTraceResult:
    """把叙事字段逐字段写回 trace（与旧 judgment_writer 完全一致）。"""
    summary = fields.get("attribution_summary")
    if isinstance(summary, str) and summary.strip():
        trace.attribution_summary = _clip_summary(summary.strip())
        logger.info("judgment_writer_summary", summary=trace.attribution_summary)

    scenarios = _as_str_list(fields.get("scenarios"))
    if scenarios:
        trace.scenarios = scenarios
    invalidation = _as_str_list(fields.get("invalidation_conditions"))
    if invalidation:
        trace.invalidation_conditions = invalidation
    observations = _as_str_list(fields.get("observation_items"))
    if observations:
        trace.observation_items = observations
    return trace


async def render_long_form_narrative(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> MarketTraceResult:
    """生成并回写长文 narrative（旧 ``judgment_writer`` 的完整行为）。"""
    fields = await generate_narrative_fields(trace, snapshot, llm)
    return apply_narrative_fields(trace, fields)


def _pick_list(
    fields: Mapping[str, object],
    key: str,
    fallback: list[str],
) -> list[str]:
    """fields 优先，契约字段兜底。"""
    items = _as_str_list(fields.get(key))
    return items or fallback


class LongFormProjector:
    """长文投影器：可回写（narrative 属于判断本身）。"""

    form: ProjectionForm = "long_form"

    def __init__(self, llm: object) -> None:
        self._llm = llm

    async def apply(self, source: ProjectionSource) -> MarketTraceResult:
        return await render_long_form_narrative(
            source.trace, source.snapshot, self._llm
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
            fields = await generate_narrative_fields(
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
