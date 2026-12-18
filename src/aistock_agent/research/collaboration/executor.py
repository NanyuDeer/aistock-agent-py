"""协作执行器 —— 档位 2/3 的并行分析师 + 单写收敛。

复用 brain_v4 的 ``run_analyst_async``（真 LLM 分析师内核）做单个分析师的独立判断，
再交给单写者收敛。轻量：档位 2 只 spawn 1-2 个无工具的分析师独立判断，档位 3 换成
红队挑战提示词，都不搞 V4 的 9 席位案卷制议会（north-star §2.3 / 总纲 §7.14）。
"""

from __future__ import annotations

import asyncio
import json

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.research import parse_llm_json
from aistock_agent.research.analyst_kernel import (
    AnalystResult,
    get_profile,
    run_analyst_async,
)
from aistock_agent.research.judgment_writer import _as_str_list, _clip_summary
from aistock_agent.research.token_meter import meter_kwargs, phase_scope
from aistock_agent.schemas.market_trace import MarketTraceResult, MarketTraceSnapshot

logger = structlog.get_logger()

#: 档位 2/3 分析师的运行档位：以 market_trace 为底，压小步数与 token 预算（轻量协作，
#: 不是 full research）。席位预算参考 V4 P22：裁剪不丢结论，这里直接给足下限。
_COLLAB_PROFILE = "market_trace"
_COLLAB_MAX_STEPS = 4
_COLLAB_TOKEN_BUDGET = 12000
_COLLAB_TIMEOUT_S = 90.0

#: 档位 2：独立判断（中性）。
_ANALYST_SYSTEM_PROMPT = (
    "你是独立判断分析师。基于给定案卷的竞争假设与证据，独立判断哪个假设最被证据支持。"
    "只输出结构化 AnalystResult；claim 必须给出因果判断并引用证据 ID；"
    "不得编造证据 ID；若发现关键证据缺口，写成可检索关键词放入 requested_gaps。"
)

#: 档位 3：红队挑战（找击穿条件 + 替代解释）。
_RED_TEAM_SYSTEM_PROMPT = (
    "你是红队反证分析师。给定一个高影响、高置信的归因结论，找出能击穿该结论的失效条件"
    "与替代解释。只输出结构化 AnalystResult；claim 写击穿条件或替代解释；"
    "uncertainties 写结论的脆弱点；不得编造证据 ID。"
)

_CONVERGE_PROMPT = """你是单写者裁决分析师。汇总候选假设、反证与多位分析师的独立判断，
做最终裁决，输出严格 JSON。

【任务】
1. 读入候选（category/status/verdict/supporting/counter）与主因/备选链。
2. 读入各分析师的独立判断（claim + confidence + uncertainties）。
3. 判断哪个假设最被证据支持（结合反证与分析师共识；分析师意见是参考不是证据）。
4. 生成一句话叙事性结论 attribution_summary（30-40 字，讲主因本身）。
5. 生成投影层三字段：
   - scenarios：情景（基准/乐观/悲观，各一句，最多 3 条）
   - invalidation_conditions：失效条件（什么证据/变化能推翻当前判断，最多 3 条）
   - observation_items：观察项（后续需跟踪的变量/指标，最多 3 条）

【输出格式】仅输出 JSON：
{
  "attribution_summary": "一句话叙事性结论",
  "scenarios": ["基准：...", "乐观：..."],
  "invalidation_conditions": ["...", "..."],
  "observation_items": ["...", "..."]
}

【硬约束】
- attribution_summary 语义必须与最被支持的候选一致。
- 不得引入输入里没有的事实。
- 三字段均可为空数组（证据不足时）。
只输出 JSON。"""


def _build_analyst_task(trace: MarketTraceResult, snapshot: MarketTraceSnapshot) -> str:
    """把候选假设 + 证据摘要压成分析师任务文本。

    行前缀 ``- hyp_`` / ``- ev_`` 与 kernel 的 ``_compact_task_context`` 对齐，
    供终局 synthesis 压缩时优先保留。
    """
    lines: list[str] = [
        "请独立判断以下市场归因的竞争假设哪一个最被证据支持。",
        f"[attribution_status] {trace.attribution_status}",
        f"[primary_chain_id] {trace.primary_chain_id}",
        f"[alternative_chain_id] {trace.alternative_chain_id}",
        "[hypotheses]",
    ]
    for c in trace.candidates:
        lines.append(
            f"- hyp_{c.id}: status={c.status}, verdict={c.verdict}, "
            f"supporting={','.join(c.supporting_evidence_ids)}, "
            f"counter={','.join(c.counter_evidence_ids)}"
        )
    lines.append("[evidence]")
    for sid, src in snapshot.sources.items():
        lines.append(f"- ev_{sid}: {src.title} | {src.content[:200]}")
    return "\n".join(lines)


async def spawn_analysts(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    model: object,
    *,
    n: int = 2,
    red_team: bool = False,
) -> list[AnalystResult]:
    """spawn 1-2 个并行分析师独立判断（档位 2/3 的分析师执行器）。

    每个分析师都读同一份冻结案卷，独立产出 ``AnalystResult``（claim + confidence
    + uncertainties）。任一分席失败只记告警并丢弃该席，不阻断主链路（协作是增强）。
    """
    if n < 1:
        return []
    profile = get_profile(_COLLAB_PROFILE)
    task = _build_analyst_task(trace, snapshot)
    system_prompt = _RED_TEAM_SYSTEM_PROMPT if red_team else _ANALYST_SYSTEM_PROMPT
    prefix = "red_team" if red_team else "independent"

    async def _run_one(idx: int) -> AnalystResult | None:
        try:
            return await run_analyst_async(
                role=f"{prefix}_{idx}",
                profile=profile,
                model=model,  # type: ignore[arg-type]
                task=task,
                system_prompt=system_prompt,
                max_steps=_COLLAB_MAX_STEPS,
                token_budget=_COLLAB_TOKEN_BUDGET,
                timeout_s=_COLLAB_TIMEOUT_S,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("collaboration_analyst_failed", role=f"{prefix}_{idx}", error=str(e))
            return None

    results = await asyncio.gather(*[_run_one(i) for i in range(n)])
    return [r for r in results if r is not None]


async def converge_with_analysts(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    analyst_results: list[AnalystResult],
) -> MarketTraceResult:
    """单写收敛：把多位分析师的独立判断交给单写者，产出最终裁决。

    复用 judgment_writer 的字段应用逻辑（summary 截断 + 三字段去重），额外把分析师
    共识注入上下文。LLM 失败降级返回原 trace（协作是增强，不阻断）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace
    if not analyst_results:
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
        "analyst_opinions": [
            {
                "role": a.role,
                "claim": a.claim,
                "confidence": a.confidence,
                "uncertainties": a.uncertainties,
                "requested_gaps": a.requested_gaps,
            }
            for a in analyst_results
        ],
    }
    try:
        # 节点 09：协作收敛的 LLM 调用纳入 run 级 token 记账（阶段 = collaboration）；
        # meter 未激活时 meter_kwargs() 为空、phase_scope 为 no-op，既有调用零改动。
        with phase_scope("collaboration"):
            result = await llm.ainvoke(  # type: ignore[attr-defined]
                [
                    SystemMessage(content=_CONVERGE_PROMPT),
                    HumanMessage(content=json.dumps(context, ensure_ascii=False)),
                ],
                **meter_kwargs(),
            )
        raw = result.content if isinstance(result.content, str) else str(result.content)
        parsed = parse_llm_json(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning("collaboration_converge_failed", error=str(e))
        return trace

    summary = parsed.get("attribution_summary")
    if isinstance(summary, str) and summary.strip():
        trace.attribution_summary = _clip_summary(summary.strip())
        logger.info("collaboration_converge_summary", summary=trace.attribution_summary)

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


async def run_collaboration(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
    *,
    tier: int,
    model: object | None = None,
    n_analysts: int | None = None,
) -> MarketTraceResult:
    """档位 2/3 协作入口：spawn 并行分析师 → 单写收敛。

    - tier=2：1-2 个独立分析师 + 单写收敛。
    - tier=3：红队挑战（找击穿条件 + 替代解释）+ 单写收敛。
    - 其他 tier：直接返回原 trace（不协作）。
    """
    if tier < 2:
        return trace
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace

    model = model or llm
    n = n_analysts if n_analysts is not None else 2
    red_team = tier >= 3

    analysts = await spawn_analysts(
        trace, snapshot, model, n=max(1, min(n, 2)), red_team=red_team
    )
    if not analysts:
        return trace
    return await converge_with_analysts(trace, snapshot, llm, analysts)
