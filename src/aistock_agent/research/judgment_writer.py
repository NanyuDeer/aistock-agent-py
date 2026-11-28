"""judgment_writer — 单写者裁决（研究循环的单写者环节，仅深度 profile）。

输入：debate_gate 增强后的 ``MarketTraceResult`` + 快照。
输出：带最终叙事性 ``attribution_summary`` 的 ``MarketTraceResult``。

原则（north-star 3.4 / brain_v4 P28）：
- 单写者只汇总假设 + 反证产出结论，方法/分析师不直接写最终结论。
- attribution_summary 是叙事性结论（从假设组合而来），不是模板句复述。
- 不强行解释：insufficient / not_applicable 保持原状，不得硬改成 confirmed。
"""

from __future__ import annotations

import json

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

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


async def judgment_writer(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> MarketTraceResult:
    """单写者裁决：汇总假设 + 反证，生成叙事性 attribution_summary + 投影层三字段。

    不强行解释：status 非 confirmed/hypothesis 时直接返回原 trace。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace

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
        return trace

    summary = parsed.get("attribution_summary")
    if isinstance(summary, str) and summary.strip():
        trace.attribution_summary = _clip_summary(summary.strip())
        logger.info("judgment_writer_summary", summary=trace.attribution_summary)

    scenarios = _as_str_list(parsed.get("scenarios"))
    if scenarios:
        trace.scenarios = scenarios
    invalidation = _as_str_list(parsed.get("invalidation_conditions"))
    if invalidation:
        trace.invalidation_conditions = invalidation
    observations = _as_str_list(parsed.get("observation_items"))
    if observations:
        trace.observation_items = observations
    return trace
