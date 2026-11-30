"""risk_override — 保守风险覆盖（研究循环的裁决后强制风险检查，确定性无 LLM）。

原则（north-star 3.x / 总纲 2.1 研究循环 + 3.3 变化 3）：
- 裁决后强制做一次保守检查：反证与高置信度不得并存，存在未解问题时不得满置信。
- 只降不升：本节点只下调 confidence，不抬高（保守覆盖）。
- 确定性、无 LLM、可单测。
"""

from __future__ import annotations

from aistock_agent.schemas.market_trace import MarketTraceResult

# 置信度等级（低 → 高）
_CONF_ORDER = {"low": 0, "medium": 1, "high": 2}


def risk_override(trace: MarketTraceResult) -> MarketTraceResult:
    """保守风险覆盖：裁决后的确定性风险检查，返回（可能降置信的）trace。

    规则（对 confirmed/hypothesis 生效，insufficient/not_applicable 不强行解释）：
    - 主假设存在反证（counter_evidence_ids 非空）→ confidence=high 降为 medium
    - 存在 unresolved_questions 且 confidence=high → 降为 medium
    只降不升。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        return trace
    if trace.confidence != "high":
        return trace

    main_id = trace.primary_chain_id
    main = next((c for c in trace.candidates if c.id == main_id), None) if main_id else None
    has_counter = bool(main is not None and main.counter_evidence_ids)

    if has_counter or trace.unresolved_questions:
        trace.confidence = "medium"
    return trace
