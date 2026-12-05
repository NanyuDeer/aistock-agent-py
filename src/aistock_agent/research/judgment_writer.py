"""单写者裁决器：唯一有权改写 trace 判断字段的研究层节点。

P0-RK-05 起，实现从投影层 long_form 移回 research 层，并扩权为
真正的裁决者：

- 裁决 ``attribution_status`` / ``primary_chain_id`` / ``alternative_chain_id`` /
  ``confidence`` / 每个候选的 ``status``；
- 仍然生成叙事字段（attribution_summary / scenarios / invalidation_conditions /
  observation_items），但只在裁决校验通过后写入。

约束（north-star「单写者」）：
- 只能引用输入中已存在的 candidate id，绝不新增候选/证据；
- confirmed → 恰好一个 supported 且 primary 指向它；hypothesis → 无 supported
  且 primary 为 None；insufficient → primary/alternative 均为 None；
- 任一校验失败 → 整份裁决回滚，返回原 trace（不产生半写状态）；
- 本模块不得 import 投影层（research 是下层，投影层才依赖 research）。
"""

from __future__ import annotations

import json
from typing import Literal, cast

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.research import parse_llm_json
from aistock_agent.research.token_meter import meter_kwargs
from aistock_agent.schemas.market_trace import MarketTraceResult, MarketTraceSnapshot

logger = structlog.get_logger()

_AdjudicationStatus = Literal["confirmed", "hypothesis", "insufficient"]
_CandidateStatus = Literal["supported", "weak", "rejected", "insufficient"]
_Confidence = Literal["high", "medium", "low"]

_ADJUDICATION_STATUSES = {"confirmed", "hypothesis", "insufficient"}
_CANDIDATE_STATUSES = {"supported", "weak", "rejected", "insufficient"}
_CONFIDENCES = {"high", "medium", "low"}
# 出现任一键即视为「本次输出包含裁决」，必须整体校验；否则视为旧版纯叙事输出。
_ADJUDICATION_KEYS = (
    "attribution_status",
    "primary_chain_id",
    "alternative_chain_id",
    "confidence",
    "candidate_statuses",
)

_JUDGMENT_WRITER_PROMPT = """你是单写者裁决分析师。汇总所有候选假设与反证，做最终裁决，
输出严格 JSON。

【任务】
1. 读入所有候选（id/category/status/verdict/supporting/counter）与主因/备选链。
2. 裁决归因状态 attribution_status：confirmed | hypothesis | insufficient。
3. 裁决主因 primary_chain_id、备选 alternative_chain_id（候选 id 或 null）。
4. 裁决置信度 confidence：high | medium | low。
5. 给每个候选裁决 status：supported | weak | rejected | insufficient。
6. 生成一句话叙事性结论 attribution_summary（30-40 字，讲主因本身，不罗列现象/数据）。
7. 生成投影层三字段：
   - scenarios：情景（基准/乐观/悲观，各一句，最多 3 条）
   - invalidation_conditions：失效条件（什么证据/变化能推翻当前判断，最多 3 条）
   - observation_items：观察项（后续需跟踪的变量/指标，最多 3 条）

【输出格式】仅输出 JSON：
{
  "attribution_status": "confirmed",
  "primary_chain_id": "候选 id 或 null",
  "alternative_chain_id": "候选 id 或 null",
  "confidence": "high",
  "candidate_statuses": {
    "候选 id A": "supported",
    "候选 id B": "weak",
    "候选 id C": "rejected"
  },
  "attribution_summary": "一句话叙事性结论",
  "scenarios": ["基准：...", "乐观：...", "悲观：..."],
  "invalidation_conditions": ["...", "..."],
  "observation_items": ["...", "..."]
}

【硬约束】
- 只能引用输入中已存在的 candidate id；不得新增候选或证据。
- confirmed：恰好一个候选为 supported，primary_chain_id 必须指向它；
  alternative_chain_id 只能是已有 weak 且不等于 primary（或 null）。
- hypothesis：不得有 supported 候选，primary_chain_id 必须为 null；
  alternative_chain_id 只能是已有 weak（或 null）。
- insufficient：不得有 supported/weak 候选（必须全部降为 insufficient 或 rejected），
  primary_chain_id 与 alternative_chain_id 都必须为 null。
- 反证/不利证据不自动阻止 confirmed：只有反证直接推翻主因的关键前提时才降为
  hypothesis；若反证只是限定适用范围/强度（如「板块性而非系统性」「幅度低于预期」），
  应保留 supported，并在 attribution_summary 中体现该限定。
- 确认主因不是「选涨幅/跌幅榜最强的板块」，而是「解释现象本身」：
  * 若现象是 broad_rally / broad_decline，候选链必须说明机制如何覆盖市场广度
    （权重、涨停/跌停占比、资金流占比、跨板块扩散），而不是只在
    observable_result 里直接断言广度；
  * 只能解释单一产业主题、无法说明为何 60%+ 个股同向波动的候选，最多 weak；
    若没有其他能覆盖广度的候选，attribution_status 应为 hypothesis。
- 若指数明显分化（小盘显著强于权重，或沪深300/上证50 逆势），而现象是
  broad_rally / sector_concentration：单一产业主题只能解释结构性超额，
  不足以单独解释普涨广度；应优先考虑市场定位/流动性/风格类候选，或 hypothesis。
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


def _apply_narrative_fields(
    trace: MarketTraceResult,
    fields: dict[str, object],
) -> MarketTraceResult:
    """把叙事字段逐字段写回 trace（调用方已保证 trace 是副本）。"""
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


def _apply_adjudication(
    trace: MarketTraceResult,
    fields: dict[str, object],
) -> MarketTraceResult | None:
    """校验并应用裁决字段；任一约束不满足返回 None（调用方回滚）。"""
    status = fields.get("attribution_status", trace.attribution_status)
    if not isinstance(status, str) or status not in _ADJUDICATION_STATUSES:
        return None
    adjudicated_status = cast(_AdjudicationStatus, status)

    confidence = fields.get("confidence", trace.confidence)
    if not isinstance(confidence, str) or confidence not in _CONFIDENCES:
        return None
    adjudicated_confidence = cast(_Confidence, confidence)

    raw_primary = fields.get("primary_chain_id")
    if raw_primary is not None and not isinstance(raw_primary, str):
        return None
    raw_alternative = fields.get("alternative_chain_id")
    if raw_alternative is not None and not isinstance(raw_alternative, str):
        return None

    raw_statuses = fields.get("candidate_statuses", {})
    if not isinstance(raw_statuses, dict):
        return None
    candidate_ids = {candidate.id for candidate in trace.candidates}
    status_updates: dict[str, _CandidateStatus] = {}
    for candidate_id, candidate_status in raw_statuses.items():
        if not isinstance(candidate_id, str) or candidate_id not in candidate_ids:
            return None
        if (
            not isinstance(candidate_status, str)
            or candidate_status not in _CANDIDATE_STATUSES
        ):
            return None
        status_updates[candidate_id] = cast(_CandidateStatus, candidate_status)

    updated = trace.model_copy(deep=True)
    updated.candidates = [
        candidate.model_copy(update={"status": status_updates[candidate.id]}, deep=True)
        if candidate.id in status_updates
        else candidate.model_copy(deep=True)
        for candidate in updated.candidates
    ]
    status_by_id = {candidate.id: candidate.status for candidate in updated.candidates}
    supported = [cid for cid, s in status_by_id.items() if s == "supported"]

    if adjudicated_status == "confirmed":
        if len(supported) != 1 or raw_primary != supported[0]:
            return None
        if raw_alternative is not None:
            if raw_alternative == raw_primary:
                return None
            if status_by_id.get(raw_alternative) != "weak":
                return None
    elif adjudicated_status == "hypothesis":
        if supported or raw_primary is not None:
            return None
        if raw_alternative is not None and status_by_id.get(raw_alternative) != "weak":
            return None
    else:  # insufficient：与 validate_trace_against_snapshot 保持一致
        if raw_primary is not None or raw_alternative is not None:
            return None
        if any(status not in {"insufficient", "rejected"} for status in status_by_id.values()):
            return None

    updated.attribution_status = adjudicated_status
    updated.confidence = adjudicated_confidence
    updated.primary_chain_id = raw_primary
    updated.alternative_chain_id = raw_alternative
    return updated


def _dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _phenomenon_context(snapshot: MarketTraceSnapshot) -> dict[str, object]:
    """现象本身（裁决必须解释它，而不是只挑最强板块）。"""
    discovery = snapshot.phenomenon_discovery
    primary = discovery.primary
    return {
        "status": discovery.status,
        "kind": primary.kind if primary is not None else None,
        "summary": primary.summary if primary is not None else None,
        "severity": primary.severity if primary is not None else None,
        "fact_ids": list(primary.fact_ids) if primary is not None else [],
        "concurrent": [item.kind for item in discovery.concurrent_phenomena],
    }


def _market_context(snapshot: MarketTraceSnapshot) -> dict[str, object]:
    """关键行情视图：让裁决能判断「候选是否解释了广度/指数分化」。"""
    a_share = _dict(snapshot.a_share)
    indexes = {
        str(_dict(item).get("name") or key): _dict(item).get("change_pct")
        for key, item in _dict(a_share.get("indexes")).items()
    }
    breadth = _dict(a_share.get("breadth"))
    limits = _dict(a_share.get("limits"))
    turnover = _dict(a_share.get("turnover"))
    sectors = _dict(a_share.get("sectors"))
    # mypy strict：sectors.get() 是 object，先窄化再切片；空列表兜底不改变旧行为。
    top_gainers_raw = sectors.get("top_gainers")
    top_losers_raw = sectors.get("top_losers")
    top_gainers = [
        [str(_dict(item).get("name") or ""), _dict(item).get("pct_change")]
        for item in (top_gainers_raw if isinstance(top_gainers_raw, list) else [])[:5]
    ]
    top_losers = [
        [str(_dict(item).get("name") or ""), _dict(item).get("pct_change")]
        for item in (top_losers_raw if isinstance(top_losers_raw, list) else [])[:5]
    ]
    return {
        "indexes": indexes,
        "advance_ratio": breadth.get("advance_ratio"),
        "advance_count": breadth.get("advance_count"),
        "decline_count": breadth.get("decline_count"),
        "limit_up": limits.get("up_count"),
        "limit_down": limits.get("down_count"),
        "broken": limits.get("broken_count"),
        "turnover_change_pct": turnover.get("change_pct"),
        "top_gainers": top_gainers,
        "top_losers": top_losers,
    }


async def generate_adjudication_fields(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> dict[str, object]:
    """调用单写者 LLM，返回有效的裁决/叙事字段（不含无效/空字段）。

    - status 非 confirmed/hypothesis：直接返回空 dict（不强行解释）。
    - LLM/解析失败：记 ``judgment_writer_llm_failed`` 后返回空 dict（调用方降级）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return {}

    context = {
        "attribution_status": trace.attribution_status,
        "primary_chain_id": trace.primary_chain_id,
        "alternative_chain_id": trace.alternative_chain_id,
        "phenomenon": _phenomenon_context(snapshot),
        "market": _market_context(snapshot),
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
    for key in ("attribution_status", "primary_chain_id", "alternative_chain_id", "confidence"):
        if key in parsed:
            fields[key] = parsed[key]
    if "candidate_statuses" in parsed:
        fields["candidate_statuses"] = parsed["candidate_statuses"]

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


def apply_adjudication_fields(
    trace: MarketTraceResult,
    fields: dict[str, object],
    *,
    adjudicate: bool = True,
) -> MarketTraceResult:
    """把裁决 + 叙事字段写回 trace；无效裁决整份回滚（返回原 trace）。

    旧版纯叙事输出（不含任何裁决键）保持兼容：只在副本上写叙事字段。

    ``adjudicate=False`` 用于 projection-only 阶段：投影层只负责叙事，
    即使 LLM payload 带上裁决键也不得改写 status/primary/confidence/候选状态，
    否则关闭 enhancement 时投影层会越权成为裁决者。
    """
    if not fields:
        return trace
    if not adjudicate:
        return _apply_narrative_fields(trace.model_copy(deep=True), fields)
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace

    if not any(key in fields for key in _ADJUDICATION_KEYS):
        # 旧版输出：只写叙事，不改判断。
        return _apply_narrative_fields(trace.model_copy(deep=True), fields)

    adjudicated = _apply_adjudication(trace, fields)
    if adjudicated is None:
        # 拒绝整份裁决时保留足够上下文，便于从线上日志直接判断是哪个约束失败。
        logger.warning(
            "judgment_writer_adjudication_rejected",
            status=fields.get("attribution_status"),
            primary=fields.get("primary_chain_id"),
            alternative=fields.get("alternative_chain_id"),
            candidate_ids=sorted({candidate.id for candidate in trace.candidates}),
            candidate_statuses=fields.get("candidate_statuses"),
        )
        return trace
    return _apply_narrative_fields(adjudicated, fields)


async def render_long_form_narrative(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    adjudicate: bool = True,
) -> MarketTraceResult:
    """生成并回写裁决 + 长文叙事（单写者的完整行为）。

    ``adjudicate=False`` 时只生成/回写叙事字段，由 projection-only 使用。
    """
    fields = await generate_adjudication_fields(trace, snapshot, llm)
    return apply_adjudication_fields(trace, fields, adjudicate=adjudicate)


async def judgment_writer(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    adjudicate: bool = True,
) -> MarketTraceResult:
    """兼容入口：单写者裁决（历史调用方只依赖此函数名）。"""
    return await render_long_form_narrative(
        trace, snapshot, llm, adjudicate=adjudicate
    )


__all__ = [
    "_as_str_list",
    "_clip_summary",
    "apply_adjudication_fields",
    "generate_adjudication_fields",
    "judgment_writer",
    "render_long_form_narrative",
]
