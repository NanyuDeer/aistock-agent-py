"""充分性门 → 定向补证 → 重裁决的纯编排（P0-RK-04）。

北极星 §3.1/§3.2：分析发现缺口时要「主动搜索关键词、拿到答案，再继续分析或
矫正思路」。本模块只做编排，不碰 IO：

1. 用 ``evaluate`` 对当前 trace 跑确定性充分性门禁；
2. 只挑**高重要性且未处理**的缺口，渲染成检索提示块（最多 3 条）；
3. 交给 ``research_round`` 做一轮定向补证（搜索 + 研究小结，账本 append-only）；
4. 交给 ``synthesize`` 带着最新账本重新裁决；
5. 再评估，直到通过 / 无高价值缺口 / 轮次用尽。

边界（硬约束）：
- 最多 ``MAX_GAP_ROUNDS`` 轮（产品不变量：不超过 2 轮），即使调用方传入更大值也钳制；
- 预算（每轮搜索次数 / 模型回合 / 硬终止）由 ``research_round`` 注入的
  ``SearchBudget`` 负责，本模块不重复造轮子；
- 账本与 trace 的所有变更都通过回调完成，本模块不修改 ``snapshot.sources``；
- 任何回调异常向上抛：由调用方（review）保留**补证前的 trace** 并不阻断主链路；
  账本只保证 append-only（失败时可能已追加、是最终 trace 的超集）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog

from aistock_agent.research.controller.sufficiency import SufficiencyReport
from aistock_agent.research.on_demand_search import EvidenceLedger
from aistock_agent.research.review_sufficiency import (
    high_materiality_gaps,
    render_gap_query_block,
)
from aistock_agent.schemas.market_trace import MarketTraceResult

logger = structlog.get_logger()

#: 每轮最多渲染给模型的缺口数（页面塞满上下文不等于补得更准）。
MAX_GAPS_PER_ROUND = 3
#: 定向补证轮数硬上限（产品不变量：最多 2 轮）。
MAX_GAP_ROUNDS = 2

#: 门禁评估：确定性纯函数（同步），由调用方注入。
Evaluate = Callable[[MarketTraceResult, EvidenceLedger], SufficiencyReport]
#: 一轮定向补证：缺口提示块 + 当前账本 → (研究小结, 更新后的账本)。
ResearchRound = Callable[[str, EvidenceLedger], Awaitable[tuple[str, EvidenceLedger]]]
#: 重裁决：研究小结 + 当前账本 → 新的 trace。
Synthesize = Callable[[str, EvidenceLedger], Awaitable[MarketTraceResult]]


@dataclass(frozen=True)
class GapLoopOutcome:
    """一次补证循环的结果（trace/ledger/report 都是最后一轮的版本）。"""

    trace: MarketTraceResult
    ledger: EvidenceLedger
    report: SufficiencyReport
    rounds: int


async def run_gap_search_loop(
    trace: MarketTraceResult,
    ledger: EvidenceLedger,
    *,
    evaluate: Evaluate,
    research_round: ResearchRound,
    synthesize: Synthesize,
    max_rounds: int = MAX_GAP_ROUNDS,
) -> GapLoopOutcome:
    """执行「评估 → 定向补证 → 重裁决」循环，返回最后一轮结果。

    Args:
        trace: 首次汇总裁决产出的 trace（只读入参，返回值是新对象）。
        ledger: 本 run 的证据账本（append-only，跨轮复用）。
        evaluate: 确定性充分性门禁（同步纯函数）。
        research_round: 一轮定向补证：接收缺口提示块，返回 (研究小结, 账本)。
        synthesize: 带研究小结与账本重新裁决，返回新的 trace。
        max_rounds: 轮次上限；内部再受 ``MAX_GAP_ROUNDS`` 钳制。
    """
    limit = max(0, min(max_rounds, MAX_GAP_ROUNDS))
    report = evaluate(trace, ledger)
    gaps = high_materiality_gaps(report)
    logger.info(
        "review_sufficiency_gaps",
        passed=report.passed,
        high_materiality=len(gaps),
    )

    rounds = 0
    while rounds < limit and gaps:
        block = render_gap_query_block(gaps[:MAX_GAPS_PER_ROUND])
        memo, ledger = await research_round(block, ledger)
        trace = await synthesize(memo, ledger)
        report = evaluate(trace, ledger)
        rounds += 1
        gaps = high_materiality_gaps(report)
        logger.info(
            "review_gap_search_round",
            round=rounds,
            passed=report.passed,
            high_materiality=len(gaps),
        )

    return GapLoopOutcome(trace=trace, ledger=ledger, report=report, rounds=rounds)
