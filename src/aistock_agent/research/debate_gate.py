"""debate_gate — 对主假设主动找反证（研究循环的反证环节，仅深度 profile）。

输入：已冻结的 ``MarketTraceSnapshot`` + LLM 归因产出的 ``MarketTraceResult``。
输出：增强后的 ``MarketTraceResult``（反证写入 ``counter_evidence_ids``，必要时下调 confidence）。

原则（north-star 3.3 / AI 工作纪律）：
- 不强行解释：``attribution_status`` 为 insufficient / not_applicable 时直接跳过，不硬造反证。
- 反证只能来自冻结快照的 ``sources``（不臆造 source_id）。
- 只增强不替换：不动候选结构与选链，只补充 counter_evidence_ids + 调整 confidence。
- B6：方法卡 ``falsification_conditions`` 的声明检查先跑（确定性），失败 → 确定性降置信；
  「找语义反证」仍交给 LLM（临场判断不框死）。
- LLM 失败降级返回原 trace（反证是增强，失败不阻断主链路）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.research import parse_llm_json
from aistock_agent.research.methods.card_interpreter import (
    downgrade_confidence,
    failed_declarations,
    interpret_declarations,
    summarize_failures,
)
from aistock_agent.research.token_meter import meter_kwargs
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)

logger = structlog.get_logger()

_DEBATE_GATE_PROMPT = """你是红队反证分析师。给定一份已冻结的市场溯源快照和一份候选归因，
找出能推翻或削弱主假设的反证，输出严格 JSON。

【任务】
1. 找到主假设（primary_chain_id 指向的候选；若无 primary，找 status=supported 的候选）。
2. 从快照 sources 中找出"能推翻或削弱主假设"的证据 source_id。
3. 判断反证强度，决定主假设的 confidence 是否应下调。

【输出格式】仅输出 JSON：
{
  "counter_evidence_ids": ["source_id1", "source_id2"],
  "counter_note": "反证说明（一句话）",
  "confidence": "high|medium|low"
}

【硬约束】
- counter_evidence_ids 只能来自输入快照 sources 的 key，禁止臆造。
- 若无有效反证，counter_evidence_ids 输出空数组，confidence 保持原值。
- 不得因"找不到反证"就无中生有。
只输出 JSON，不要任何额外文字。"""


def _main_candidate_id(trace: MarketTraceResult) -> str | None:
    """取主假设 id：优先 primary_chain_id，退化为 supported 候选。"""
    if trace.primary_chain_id is not None:
        return trace.primary_chain_id
    for candidate in trace.candidates:
        if candidate.status == "supported":
            return candidate.id
    return None


async def debate_gate(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    card: Mapping[str, object] | None = None,
) -> MarketTraceResult:
    """对主假设主动找反证，返回增强后的 trace。

    不强行解释：无主假设或 status 非 confirmed/hypothesis 时直接返回原 trace。

    Args:
        extra_sources: 检索证据登记表（A2）。反证 id 的合法集合 =
            ``snapshot.sources ∪ extra_sources``——检索到的证据与快照证据
            同属一个证据命名空间（主流做法：单一证据仓，按 provenance 过滤，
            而不是按来源类型各开一套），否则「分析中搜到的反证」永远进不了账。
        card: B6 方法卡；提供时先跑 ``falsification_conditions`` 的确定性声明检查，
            失败即降置信（LLM 仍只补语义反证）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace
    main_id = _main_candidate_id(trace)
    if main_id is None:
        return trace
    main_candidate = next((c for c in trace.candidates if c.id == main_id), None)
    if main_candidate is None:
        return trace

    # B6：声明式反证检查先跑（确定性、可审计）。失败只降置信，不动候选结构。
    if card:
        reports = interpret_declarations(
            card,
            "falsification_conditions",
            trace,
            snapshot,
            extra_sources=extra_sources,
        )
        failures = failed_declarations(reports)
        if failures:
            previous = trace.confidence
            trace.confidence = downgrade_confidence(trace.confidence)
            logger.warning(
                "debate_gate_declared_check_failed",
                main_hypothesis=main_id,
                failures=summarize_failures(failures),
                confidence_from=previous,
                confidence_to=trace.confidence,
            )

    all_sources: Mapping[str, SourceRecord] = {
        **snapshot.sources,
        **(extra_sources or {}),
    }
    context = {
        "main_hypothesis_id": main_id,
        "main_verdict": main_candidate.verdict,
        "sources": {
            sid: {
                "title": src.title,
                "content": src.content[:500],
                "published_at": src.occurred_at.isoformat() if src.occurred_at else None,
                "origin": src.origin,
            }
            for sid, src in all_sources.items()
        },
    }
    try:
        result = await llm.ainvoke(  # type: ignore[attr-defined]
            [
                SystemMessage(content=_DEBATE_GATE_PROMPT),
                HumanMessage(content=json.dumps(context, ensure_ascii=False)),
            ],
            **meter_kwargs(),
        )
        raw = result.content if isinstance(result.content, str) else str(result.content)
        parsed = parse_llm_json(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning("debate_gate_llm_failed", error=str(e))
        return trace

    valid_ids = set(all_sources)
    counter_ids = [
        sid
        for sid in parsed.get("counter_evidence_ids", [])
        if isinstance(sid, str) and sid in valid_ids
    ]
    if counter_ids:
        merged = list(dict.fromkeys(main_candidate.counter_evidence_ids + counter_ids))
        main_candidate.counter_evidence_ids = merged
        new_conf = parsed.get("confidence")
        if new_conf in {"high", "medium", "low"}:
            _order = {"high": 0, "medium": 1, "low": 2}
            if _order[new_conf] > _order[trace.confidence]:
                trace.confidence = new_conf
        logger.info(
            "debate_gate_counter_evidence",
            main_hypothesis=main_id,
            counter_ids=counter_ids,
            note=str(parsed.get("counter_note", "")),
        )
    return trace
