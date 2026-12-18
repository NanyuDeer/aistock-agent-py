"""局部回改（A1）：反证 → 定位受影响候选 → 局部改 → 重新校验 → 留痕。

北极星依据：
- §1.2「分析过程中每个节点之间也会相互调整结论……想着想着突然感觉前面梳理好的地方
  不符合逻辑了或者不太对，又返回去调整。」
- §3.2「后面发现矛盾时，能定位并解锁受影响的上游假设，而不是整篇重写；保留不受
  影响的证据和判断；记录修订前后的内容、原因和触发证据。」

实现路线（spec 决策 1/2）：复用 V4 契约与控制器，不另造轮子——
``CandidateExplanation → Hypothesis``、``chain → CausalEdge[]``、
``counter_evidence_ids → Contradiction``，交给 ``controller.revision.revise()``
出决策（含单假设预算 / 振荡检测 / ``impacted_refs`` 局部影响），再把决策**只作用于
目标候选**，跑 ``validate_trace_against_snapshot``，最后落 ``RevisionEvent``。

硬约束（对齐 ReHarness「修订扎根原始经历」+ 北极星 §3.1）：
新陈述**不由 LLM 编造**。本模块是纯确定性函数：陈述 = 原陈述 + 触发证据标题 +
固定降级措辞，触发证据必须是快照 sources 或检索证据登记表里的真实 id。

边界（本 spec 只做「回改」这一环）：
- 不改链节点的 claim（``CausalNode`` 没有版本化字段，改它等于无痕重写）。
  受影响的下游以 ``RevisionDecision.impacted_claim_ids`` 记进留痕，标明
  「哪些下游已被解锁、需要重推」——重推由裁决/下一轮做，不在这里硬编。
- 不碰 debate_gate / judgment_writer / risk_override / 控制器本身。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, cast

import structlog

from aistock_agent.research.contracts.research import (
    CausalEdge,
    Hypothesis,
    HypothesisStatus,
    RevisionEvent,
)
from aistock_agent.research.controller.impact import ImpactResult, impacted_refs
from aistock_agent.research.controller.revision import (
    Contradiction,
    RevisionDecision,
    build_revision_event,
    revise,
)
from aistock_agent.research.token_meter import meter_kwargs
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)
from aistock_agent.trace.chain import TRACE_CHAIN_STAGES

logger = structlog.get_logger()

#: trace 置信度 → 假设先验置信（确定性映射，不引入新数值来源）
_CONFIDENCE_SCORE: dict[str, float] = {"high": 0.85, "medium": 0.6, "low": 0.35}
#: 回改后的置信降级（一档一档降，不跳档）
_DOWNGRADE: dict[str, Literal["high", "medium", "low"]] = {
    "high": "medium",
    "medium": "low",
    "low": "low",
}
#: CandidateExplanation.status → HypothesisStatus（open 表示「未定论」）
_STATUS_MAP: dict[str, HypothesisStatus] = {
    "supported": "supported",
    "weak": "open",
    "rejected": "rejected",
    "insufficient": "open",
}
#: 可回改的候选状态：已 rejected / insufficient 的没有「结论」可改，跳过
_REVISABLE_STATUSES: frozenset[str] = frozenset({"supported", "weak"})
#: R12：insufficient 候选默认不回改；仅当「新证据出现」（反证引用了本次新增的
#: extra_sources 中、快照里不存在的来源）时允许纳入可回改集合，沿用现有预算。
_EXTENDABLE_STATUSES: frozenset[str] = frozenset({"insufficient"})
#: 陈述长度上限（防止把整段 evidence 塞进 verdict）
_STATEMENT_LIMIT = 160


# ============================================================================
# 映射层
# ============================================================================


def candidate_to_hypothesis(
    candidate: CandidateExplanation,
    *,
    version: int,
    confidence: str,
) -> Hypothesis:
    """候选解释 → V4 假设（可版本化）。

    字段对照（探查自 ``schemas.market_trace`` 与 ``contracts.research``）：
    - ``verdict`` → ``statement``（陈述就是候选的结论句）
    - ``status`` → ``HypothesisStatus``（weak/insufficient → open）
    - ``counter_evidence_ids`` → ``disconfirmers``（契约要求非空，故无证据时给占位说明）
    - 链节点 claim → ``assumptions``（机制步骤）
    - ``category`` → ``scope``
    """
    disconfirmers = [
        f"证据 {source_id} 若成立则推翻该假设" for source_id in candidate.counter_evidence_ids
    ] or ["尚无明确反证条件（需在分析中补充）"]
    assumptions = [node.claim for node in candidate.chain.nodes] if candidate.chain else []
    return Hypothesis(
        hypothesis_id=candidate.id,
        version=max(1, version),
        statement=candidate.verdict,
        status=_STATUS_MAP.get(candidate.status, "open"),
        prior_confidence=_CONFIDENCE_SCORE.get(confidence, 0.35),
        assumptions=assumptions,
        disconfirmers=disconfirmers,
        required_evidence_types=[],
        parent_ids=[],
        scope=candidate.category,
    )


def chain_to_edges(
    candidate: CandidateExplanation,
    *,
    version: int,
    confidence: str,
    valid_time: datetime,
) -> list[CausalEdge]:
    """候选链 → 因果边（只向下连：假设 ref → 各阶段 → 下游阶段）。

    为什么要从「假设 ref」起连：`impacted_refs` 以假设 ref 为根做下游遍历，
    根必须可达，否则受影响集合永远为空（局部影响分析失效）。
    版本处理按 ``impact.py`` 的约定——根 ref 带 ``:v{n}``，后续按 id 主干匹配。
    """
    if candidate.chain is None:
        return []
    score = _CONFIDENCE_SCORE.get(confidence, 0.35)
    edges: list[CausalEdge] = []
    previous = f"{candidate.id}:v{max(1, version)}"
    for node in candidate.chain.nodes:
        current = f"{candidate.id}:{node.stage}"
        edges.append(
            CausalEdge(
                edge_id=f"{previous}->{current}",
                from_node=previous,
                to_node=current,
                mechanism=node.claim,
                supporting_evidence_ids=list(node.evidence_ids),
                contradicting_evidence_ids=list(candidate.counter_evidence_ids),
                # 有证据的观测/触发边算事实链，其余是推断；不把推断当高置信事实
                edge_type=(
                    "fact"
                    if node.stage in {"structural_root", "trigger", "observable_result"}
                    and node.evidence_ids
                    else "inference"
                ),
                confidence=score,
                valid_time=valid_time,
                magnitude_check="局部回改未评估量级",
                counterfactual_check="局部回改未评估反事实",
            )
        )
        previous = current
    return edges


def build_contradiction(
    candidate: CandidateExplanation,
    hypothesis: Hypothesis,
    *,
    sources: Mapping[str, SourceRecord],
    statement: str | None = None,
) -> Contradiction:
    """把「反证证据」结构化成一个可回放的矛盾。

    新陈述 = 原陈述 + 触发证据标题 + 固定降级措辞。这里刻意不调用 LLM：
    回改的内容必须能追溯到证据 id（ReHarness「修订扎根原始经历」），
    否则就是让模型编一个新结论再把反证贴上去。
    """
    counter_ids = [
        source_id for source_id in candidate.counter_evidence_ids if source_id in sources
    ]
    titles = [sources[source_id].title for source_id in counter_ids[:3]]
    joined = "、".join(titles) if titles else "反证证据"
    # statement 由模型改写（draft_revision）时优先用它；否则退回确定性拼接版本
    proposed = statement or (
        f"{hypothesis.statement.rstrip('。')}；但{joined}等反证显示该归因需降级为待验证"
    )[:_STATEMENT_LIMIT]
    return Contradiction(
        contradiction_id=f"contra_{candidate.id}_{'_'.join(counter_ids)}",
        target_ref=hypothesis.ref,
        observed_pattern=f"反证证据 {'、'.join(counter_ids)} 与该候选的解释方向冲突",
        suggested_statement=proposed,
        suggested_assumptions=hypothesis.assumptions,
        suggested_disconfirmers=hypothesis.disconfirmers,
        triggering_evidence_ids=counter_ids,
        reason=f"反证证据 {'、'.join(counter_ids)}（{joined}）削弱该候选的解释力",
    )


# ============================================================================
# 回改执行
# ============================================================================


def _call_validate(
    check: Callable[..., None],
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    extra_sources: Mapping[str, SourceRecord] | None,
) -> None:
    """调用校验器；支持带 extra_sources 的实现，也容忍只吃两个参数的实现。"""
    try:
        check(trace, snapshot, extra_sources=extra_sources)
    except TypeError as e:
        # 只容忍「校验器不接受 extra_sources」这一种；其它 TypeError 是 bug，不能吞
        if "extra_sources" not in str(e):
            raise
        check(trace, snapshot)


#: 不参与重写的阶段：observable_result 描述的是**冻结事实**（收盘现象），
#: 回改改的是解释，不是事实。硬要"重写"它就是把事实改成结论。
_REWRITE_EXCLUDED_STAGES: frozenset[str] = frozenset({"observable_result"})
#: 单条 claim 长度上限（链节点是机制描述）。超长时**在句读处截断**，没有句读可依
#: 就保留原文 —— 不做"腰斩式"硬截断（北极星 §1.2 要的是分析深度，不是字数合规）。
_CLAIM_LIMIT = 200
#: 截断时至少要保留这么多字，否则宁可不改（砍太狠等于换了句话）
_CLAIM_MIN_KEEP = 40
#: 结论句长度上限（与 attribution_summary 的 30-40 字口径接近，略放宽）
_STATEMENT_DRAFT_LIMIT = 80
#: 重写没做成时给受影响阶段的标记（让"未重推"在报告里可见，而不是假装自洽）
_DEFERRED_MARK = "〔待重推〕"


def _iso_or_none(value: datetime | None) -> str | None:
    """datetime | None → ISO 字符串（None 原样返回）。

    直接写 ``x if x else x.isoformat()`` 会因重复索引失去类型收窄（mypy strict
    报 union-attr），抽成函数后收窄一次、全文件复用。
    """
    return value.isoformat() if value is not None else None

# 数字 / 日期抽取：金融结论里"危险的具体"就是这些，先做确定性落地校验再谈语义
# （FinGround / ClaimCheck 的 type-routed verification：数值/时间用规则，语义才用模型）
_NUM_RE = re.compile(r"\d+(?:\.\d+)?%?")
_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?")


def _tokens(text: str) -> set[str]:
    """抽取可字符串校验的具体值（数字/百分比/日期），归一化掉空白。"""
    normalized = (text or "").replace(" ", "").replace("，", ",")
    return set(_NUM_RE.findall(normalized)) | {
        item.replace("年", "-").replace("月", "-").replace("日", "")
        for item in _DATE_RE.findall(normalized)
    }


def _ungrounded_tokens(text: str, allowed_text: str) -> list[str]:
    """返回 ``text`` 里出现、但 ``allowed_text`` 里找不到的具体值。

    只查能确定性判断的（数字/日期）：模型可以换措辞、换因果表述（"矫正思路"），
    但不能凭空造出证据里没有的数字——那是最危险的一类编造。
    """
    allowed = _tokens(allowed_text)
    return sorted(token for token in _tokens(text) if token not in allowed)


def _clip_claim(text: str, limit: int = _CLAIM_LIMIT) -> str | None:
    """超长 claim 在句读处截断；没有合适句读返回 None（由调用方保留原文）。"""
    if len(text) <= limit:
        return text
    truncated = text[:limit]
    for sep in ("。", "！", "？", "；", "，", ",", ";", "."):
        index = truncated.rfind(sep)
        if index >= _CLAIM_MIN_KEEP:
            return truncated[: index + 1]
    return None


def _affected_stages_impact(impact: ImpactResult, candidate: CandidateExplanation) -> list[str]:
    """从局部影响结果里取「属于本候选、非冻结阶段」的阶段，按链顺序返回。"""
    stages: set[str] = set()
    for ref in impact.impacted_claim_ids:
        head, _, stage = ref.rpartition(":")
        if head != candidate.id or not stage:
            continue
        if stage in _REWRITE_EXCLUDED_STAGES or stage not in TRACE_CHAIN_STAGES:
            continue
        stages.add(stage)
    return [stage for stage in TRACE_CHAIN_STAGES if stage in stages]


_DRAFT_PROMPT = """你是 A 股收盘溯源分析师，正在做「局部回改」：反证证据削弱了原结论，
需要**真正改写**结论与受影响的下游环节，让整条链重新自洽。

【任务】
1. severity：判断反证强度。
   - "refutes"：反证直接推翻候选的关键前提或结论，继续维持原候选会自相矛盾；
   - "qualifies"：反证只限定主因的适用范围/强度/幅度（例如"板块性而非系统性"
     "幅度低于预期"），但**不否定主因本身**。
2. revised_statement：重写结论句（≤60 字）。必须体现反证带来的改变：
   - severity=refutes 时，允许降级/换主因/限定条件；
   - severity=qualifies 时，必须**保留原主因**，只补充适用边界或强度限定，
     不得写成"主因未确认""降级为待验证""非主因"。
3. claims：重写受影响阶段的陈述（每阶段一句话，≤80 字，讲机制）。

【硬约束】
- 只能使用给定证据里的事实；**数字与日期必须与证据完全一致**，不得估算、外推或换算；
- 不得引入新的事件、主体或数据源；
- claims 只写给定的受影响阶段；某阶段无法在不编造的前提下改写，就不要输出它；
- 其余阶段一个字都不许改。

【输出】仅输出 JSON：
{"severity": "refutes|qualifies", "revised_statement": "...", "claims": {"<stage>": "..."}}
只输出 JSON，不要解释。"""


def _normalize_severity(value: object) -> str:
    """模型输出的 severity 归一化：只认 qualifies，其余（缺失/拼错/旧格式）按 refutes。"""
    return "qualifies" if value == "qualifies" else "refutes"


def _market_fact_only(
    counter_ids: Sequence[str], sources: Mapping[str, SourceRecord]
) -> bool:
    """反证是否全部为市场事实。

    市场事实（指数/广度/涨跌停/成交额/资金流/板块）是**现象本身与观测结果**，
    只能限定解释的适用范围与强度，不能单独推翻一条因果解释。把「纳指收高」
    「国证2000 走强」当推翻性反证，正是 2026-07-16/12-03 丢掉正确主因的直接原因。
    此时 severity 强制为 qualifies，不花 LLM 调用，也不降候选状态。
    """
    kinds = {
        sources[source_id].kind
        for source_id in counter_ids
        if source_id in sources
    }
    return bool(kinds) and kinds <= {"market_fact"}



def _qualifying_fallback(
    hypothesis: Hypothesis,
    sources: Mapping[str, SourceRecord],
    counter_ids: Sequence[str],
) -> str:
    """限定性反证的确定性兜底陈述：保留主因，只声明适用范围被限定。

    为什么不能沿用 refutes 的兜底：那会把"板块性而非系统性"写成"降级为待验证"，
    正是 2026-07-16 丢掉正确主因的根因。
    """
    titles = [sources[source_id].title for source_id in counter_ids[:3] if source_id in sources]
    joined = "、".join(titles) if titles else "反证证据"
    return (
        f"{hypothesis.statement.rstrip('。')}；{joined}等反证限定了其适用范围与强度，"
        "但主因判断保留"
    )[:_STATEMENT_LIMIT]



async def draft_revision(
    llm: object | None,
    *,
    hypothesis: Hypothesis,
    candidate: CandidateExplanation,
    affected: Sequence[str],
    sources: Mapping[str, SourceRecord],
    fallback_statement: str,
    fallback_qualifying_statement: str | None = None,
) -> dict[str, object]:
    """一次 LLM 调用同时产出「反证强度 + 改写后的结论句 + 受影响阶段的新陈述」。

    为什么要模型来写陈述：北极星 §1.2 要的是「拿到答案 → 继续分析或**矫正思路**」，
    机械拼接（原句 + "但…反证"）只记录了矛盾，没有产生新的理解。

    为什么要 severity：2026-07-16 冻结案例证明，把「板块性而非系统性」这类限定性
    反证按推翻处理，会把正确的 supported 主因降成 hypothesis。只有 refutes 才允许
    降级结构；qualifies 只改陈述与置信度，最终裁决仍归单写者。

    拿什么兜住编造：``revised_statement`` 必须通过 ``_ungrounded_tokens`` 校验
    （数字/日期都能在触发证据或原陈述里找到），否则整条弃用、按 severity 退回
    对应的确定性版本。

    Returns:
        ``{"severity": refutes|qualifies, "statement": str,
        "status": drafted|fallback_ungrounded|fallback_no_llm,
        "claims": {stage: str}}``
    """
    qualify_fallback = fallback_qualifying_statement or fallback_statement
    if llm is None or not affected:
        return {
            "severity": "refutes",
            "statement": fallback_statement,
            "status": "fallback_no_llm",
            "claims": {},
        }

    from langchain_core.messages import HumanMessage, SystemMessage

    from aistock_agent.research import parse_llm_json

    trigger_ids = [
        sid for sid in candidate.counter_evidence_ids if sid in sources
    ]
    trigger_text = " ".join(
        f"{sources[sid].title} {sources[sid].content}" for sid in trigger_ids
    )
    context = {
        "previous_statement": hypothesis.statement,
        "triggering_evidence": {
            sid: {
                "title": sources[sid].title,
                "content": sources[sid].content[:400],
                "published_at": _iso_or_none(sources[sid].occurred_at),
            }
            for sid in trigger_ids
        },
        "affected_stages": list(affected),
        "chain": [
            {
                "stage": node.stage,
                "claim": node.claim,
                "evidence": {
                    sid: {"title": sources[sid].title, "content": sources[sid].content[:200]}
                    for sid in node.evidence_ids
                    if sid in sources
                },
            }
            for node in (candidate.chain.nodes if candidate.chain else [])
            if node.stage in set(affected)
        ],
    }
    try:
        message = await llm.ainvoke(  # type: ignore[attr-defined]
            [
                SystemMessage(content=_DRAFT_PROMPT),
                HumanMessage(content=json.dumps(context, ensure_ascii=False)),
            ],
            **meter_kwargs(),
        )
        raw = message.content if isinstance(message.content, str) else str(message.content)
        parsed = parse_llm_json(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning("review_local_revision_draft_failed", error=str(e))
        return {
            "severity": "refutes",
            "statement": fallback_statement,
            "status": "fallback_no_llm",
            "claims": {},
        }

    severity = _normalize_severity(parsed.get("severity"))
    default_statement = qualify_fallback if severity == "qualifies" else fallback_statement

    claims_raw = parsed.get("claims")
    claims = (
        {
            str(stage): str(text).strip()
            for stage, text in claims_raw.items()
            if isinstance(text, str) and text.strip()
        }
        if isinstance(claims_raw, dict)
        else {}
    )

    proposed = parsed.get("revised_statement")
    if not isinstance(proposed, str) or not proposed.strip():
        return {
            "severity": severity,
            "statement": default_statement,
            "status": "fallback_no_llm",
            "claims": claims,
        }

    statement = proposed.strip()[:_STATEMENT_DRAFT_LIMIT]
    # 数字/日期必须能在「触发证据 + 原陈述」里找到，否则视为编造
    if _ungrounded_tokens(statement, f"{trigger_text} {hypothesis.statement}"):
        logger.warning(
            "review_local_revision_statement_ungrounded",
            candidate=candidate.id,
            statement=statement,
        )
        return {
            "severity": severity,
            "statement": default_statement,
            "status": "fallback_ungrounded",
            "claims": claims,
        }
    return {"severity": severity, "statement": statement, "status": "drafted", "claims": claims}



def _apply_claims(
    candidate: CandidateExplanation,
    affected: Sequence[str],
    claims: Mapping[str, str],
    sources: Mapping[str, SourceRecord],
) -> dict[str, object]:
    """把模型给的新陈述落到链节点上（逐条校验：越界丢弃 / 数字落地 / 句读截断）。

    状态语义：
    - ``rewritten``：受影响阶段全部改成功；
    - ``partial``：部分改成功（其余保留原文，下面 ``rejected`` 说明原因）；
    - ``deferred``：一个都没改成 → 给受影响阶段打〔待重推〕标记，
      避免报告呈现「主因已降级、下游仍旧笃定」的虚假自洽（北极星 §1.2 的原痛点）。
    """
    # 键统一按 str 收：node.stage 是 Literal，后续用 affected(Sequence[str]) 索引
    before: dict[str, str] = {
        node.stage: node.claim for node in (candidate.chain.nodes if candidate.chain else [])
    }
    if candidate.chain is None or not affected:
        return {"status": "skipped", "before": {}, "after": {}, "affected": [], "rejected": {}}

    updated: dict[str, str] = {}
    rejected: dict[str, str] = {}
    for node in candidate.chain.nodes:
        if node.stage not in affected:
            continue
        proposed = claims.get(node.stage)
        if not proposed:
            rejected[node.stage] = "模型未给出"
            continue
        allowed = " ".join(
            [
                node.claim,  # 原陈述里的数字是"已有理解"，允许沿用
                *[
                    f"{sources[sid].title} {sources[sid].content}"
                    for sid in node.evidence_ids
                    if sid in sources
                ],
            ]
        )
        ungrounded = _ungrounded_tokens(proposed, allowed)
        if ungrounded:
            rejected[node.stage] = f"数字/日期无据：{','.join(ungrounded)}"
            continue
        clipped = _clip_claim(proposed)
        if clipped is None:
            rejected[node.stage] = "超长且无句读可截断"
            continue
        node.claim = clipped
        updated[node.stage] = clipped

    if not updated:
        # 一条都没改成：明确标出"这里还没重推"，比留着旧话术更诚实
        for node in candidate.chain.nodes:
            if node.stage in affected and not node.claim.startswith(_DEFERRED_MARK):
                node.claim = f"{_DEFERRED_MARK}{node.claim}"
        return {
            "status": "deferred",
            "before": {stage: before[stage] for stage in affected},
            "after": {
                stage: next(n.claim for n in candidate.chain.nodes if n.stage == stage)
                for stage in affected
            },
            "affected": list(affected),
            "rejected": rejected,
        }

    return {
        "status": "rewritten" if len(updated) == len(affected) else "partial",
        "before": {stage: before[stage] for stage in affected},
        "after": {
            stage: updated.get(stage, before[stage]) for stage in affected
        },
        "affected": list(affected),
        "rejected": rejected,
    }


@dataclass(frozen=True)
class LocalRevisionOutcome:
    """一次局部回改的结果（trace 已就地应用并校验通过的部分）。

    Attributes:
        trace: 回改后的 trace（失败的改动已回滚）
        events: 落账的 ``RevisionEvent``（只有真正生效的改动才产生）
        decisions: 控制器给出的决策（含 reject / 振荡标记，审计用）
        state: 可直接写入 AgentState / artifact 的留痕（event + decision 成对）
        rollback_count: 回改破坏校验而撤回的次数
        skipped_by_budget: run 级预算耗尽后跳过的候选数
    """

    trace: MarketTraceResult
    events: tuple[RevisionEvent, ...] = ()
    decisions: tuple[RevisionDecision, ...] = ()
    state: list[dict[str, object]] = field(default_factory=list)
    rollback_count: int = 0
    skipped_by_budget: int = 0


def _next_version(candidate_id: str, history: Sequence[RevisionDecision]) -> int:
    """同一候选的历史回改次数 + 1 → 新版本号（旧版本不可覆盖）。"""
    count = sum(1 for item in history if item.target_ref.split(":", 1)[0] == candidate_id)
    return count + 1


def _apply_decision(
    trace: MarketTraceResult,
    candidate: CandidateExplanation,
    decision: RevisionDecision,
) -> tuple[CandidateExplanation, str | None, str | None, str, str]:
    """把回改决策作用到目标候选，返回回滚所需的原值快照。

    局部性：只动这一条候选的 verdict/status，以及「它自己是主因」时的选链与
    attribution_status、整体置信度。其余候选一律不碰。
    """
    backup = (
        candidate.model_copy(deep=True),
        trace.primary_chain_id,
        trace.alternative_chain_id,
        trace.attribution_status,
        trace.confidence,
    )

    candidate.verdict = decision.to_statement
    candidate.status = "weak"  # new_hypothesis.status == "weakened"
    trace.confidence = _DOWNGRADE.get(trace.confidence, "low")

    if trace.primary_chain_id == candidate.id:
        # confirmed 要求 primary 指向 supported 候选；主因被降级 → 只能退到 hypothesis
        # （hypothesis 要求 primary=None 且无 supported 候选，校验会兜住不满足的情况）
        trace.primary_chain_id = None
        trace.attribution_status = "hypothesis"
    return backup


def _apply_qualifying_decision(
    trace: MarketTraceResult,
    candidate: CandidateExplanation,
    decision: RevisionDecision,
) -> tuple[CandidateExplanation, str | None, str | None, str, str]:
    """限定性反证：只改陈述与置信度，不降候选状态、不清主因。

    为什么不在这里降级：反证只说明主因的适用范围/强度需要限定（例如
    "板块性而非系统性"），并没有推翻主因。是否 confirmed / 选谁做主因
    由单写者 ``judgment_writer`` 看完整证据后裁决；回改抢写会把正确主因丢掉
    （2026-07-16 冻结案例回归）。
    """
    backup = (
        candidate.model_copy(deep=True),
        trace.primary_chain_id,
        trace.alternative_chain_id,
        trace.attribution_status,
        trace.confidence,
    )
    candidate.verdict = decision.to_statement
    trace.confidence = _DOWNGRADE.get(trace.confidence, "low")
    return backup



def _restore(
    trace: MarketTraceResult,
    candidate: CandidateExplanation,
    backup: tuple[CandidateExplanation, str | None, str | None, str, str],
) -> None:
    original, primary, alternative, status, confidence = backup
    for index, item in enumerate(trace.candidates):
        if item.id == candidate.id:
            trace.candidates[index] = original
            break
    trace.primary_chain_id = primary
    trace.alternative_chain_id = alternative
    trace.attribution_status = status  # type: ignore[assignment]
    trace.confidence = confidence  # type: ignore[assignment]


def _default_validate() -> Callable[[MarketTraceResult, MarketTraceSnapshot], None]:
    """默认校验器：延迟导入，避免研究层（低层）在模块级反向依赖 agents 层（高层）。

    生产路径由 review 显式注入 ``validate_trace_against_snapshot``，这里只是兜底。
    """
    from aistock_agent.agents.workers.review import validate_trace_against_snapshot

    return validate_trace_against_snapshot


async def apply_local_revision(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    run_id: str,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    history: Sequence[RevisionDecision] | None = None,
    max_run_revisions: int = 4,
    validate: Callable[[MarketTraceResult, MarketTraceSnapshot], None] | None = None,
    llm: object | None = None,
) -> LocalRevisionOutcome:
    """反证 → 局部回改 → 重新校验 → 留痕（确定性，无 LLM 调用）。

    遍历顺序按 candidate.id 排序，保证同输入同决策（可回放）。每条候选：
    1. 只处理「有可追溯反证」且「状态为 supported/weak」的候选；
    2. ``revise()`` 出决策（单假设预算 / 振荡检测 / 局部影响都在控制器里）；
    3. 仅当动作是 ``revise_hypothesis`` 才改结构；``reject`` 只留痕不动结构；
    4. 改完立刻 ``validate_trace_against_snapshot``，不通过则回滚本次改动
       （回改是加分项，不能让整份增强因一次改动而丢失）。

    Args:
        validate: 确定性校验器（默认延迟导入 review 的实现）。测试/复用方可注入，
            避免研究层在模块级依赖 agents 层。
        llm: 下游 claim 定点重写用。None = 不重写（保留原文并标 deferred），
            与 A1 初版行为一致。
    """
    check = validate or _default_validate()
    all_sources: Mapping[str, SourceRecord] = {
        **snapshot.sources,
        **(extra_sources or {}),
    }
    # R12：本次出现的新证据 = extra_sources 中快照没有的 source_id。
    new_source_ids = set(extra_sources or {}) - set(snapshot.sources)
    decisions: list[RevisionDecision] = []
    events: list[RevisionEvent] = []
    state: list[dict[str, object]] = []
    prior: list[RevisionDecision] = list(history or [])
    applied = 0
    rolled_back = 0
    skipped = 0

    for candidate in sorted(trace.candidates, key=lambda item: item.id):
        counter_ids = [
            source_id for source_id in candidate.counter_evidence_ids if source_id in all_sources
        ]
        if not counter_ids:
            continue  # 无反证不回改（不硬造矛盾）
        has_new_evidence = any(source_id in new_source_ids for source_id in counter_ids)
        if candidate.status not in _REVISABLE_STATUSES and not (
            candidate.status in _EXTENDABLE_STATUSES and has_new_evidence
        ):
            # R12：insufficient 候选只有在新证据（extra_sources 新增来源）出现时才纳入；
            # rejected 或没有新证据的 insufficient 仍跳过（保持旧行为、不放大预算）
            continue
        if applied >= max_run_revisions:
            skipped += 1
            continue

        version = _next_version(candidate.id, prior)
        hypothesis = candidate_to_hypothesis(
            candidate, version=version, confidence=trace.confidence
        )
        edges = chain_to_edges(
            candidate,
            version=version,
            confidence=trace.confidence,
            valid_time=snapshot.captured_at,
        )
        affected = _affected_stages_impact(impacted_refs(edges, hypothesis.ref), candidate)

        # 单假设预算已满 → 不花 LLM 调用，直接交给 revise() 出 reject（留痕不动结构）
        same_hypothesis_prior = [
            item for item in prior if item.target_ref.split(":", 1)[0] == candidate.id
        ]
        fallback = build_contradiction(candidate, hypothesis, sources=all_sources)
        draft: dict[str, object] = {
            "severity": "refutes",
            "statement": fallback.suggested_statement,
            "status": "fallback_no_llm",
            "claims": {},
        }
        if _market_fact_only(counter_ids, all_sources):
            # 纯市场事实反证：确定性限定，不调用 LLM（避免模型把"指数上涨"误读成推翻）
            draft = {
                "severity": "qualifies",
                "statement": _qualifying_fallback(hypothesis, all_sources, counter_ids),
                "status": "deterministic_qualifies",
                "claims": {},
            }
        elif len(same_hypothesis_prior) < 2:
            draft = await draft_revision(
                llm,
                hypothesis=hypothesis,
                candidate=candidate,
                affected=affected,
                sources=all_sources,
                fallback_statement=fallback.suggested_statement,
                fallback_qualifying_statement=_qualifying_fallback(
                    hypothesis, all_sources, counter_ids
                ),
            )

        contradiction = build_contradiction(
            candidate,
            hypothesis,
            sources=all_sources,
            statement=str(draft["statement"]),
        )
        decision = revise(hypothesis, [contradiction], edges, history=prior)
        severity = _normalize_severity(draft.get("severity"))

        if decision.action != "revise_hypothesis":
            # 单假设预算耗尽 → reject：只留痕，不改结构（下游也就不动，保持自洽）
            prior.append(decision)
            decisions.append(decision)
            state.append(_state_item(None, decision, severity=severity))
            logger.info(
                "review_local_revision_rejected",
                candidate=candidate.id,
                reason=decision.reason,
            )
            continue

        # 只有推翻性反证才降级结构；限定性反证只改陈述/置信度，主因保留给单写者裁决
        if severity == "qualifies":
            backup = _apply_qualifying_decision(trace, candidate, decision)
        else:
            backup = _apply_decision(trace, candidate, decision)
        try:
            _call_validate(check, trace, snapshot, extra_sources)
        except ValueError as e:
            _restore(trace, candidate, backup)
            rolled_back += 1
            state.append(_rollback_item(candidate.id, str(e), "validate"))
            logger.warning(
                "review_local_revision_rolled_back",
                candidate=candidate.id,
                error=str(e),
            )
            continue

        # 下游重推：推翻性反证才需要改写链节点；限定性反证只改结论句，
        # 链上机制描述保持原样（避免"主因保留但链已改口"的新的不自洽）。
        if severity == "qualifies":
            claims_trail: dict[str, object] = {
                "status": "skipped_qualifies",
                "before": {},
                "after": {},
                "affected": list(affected),
                "rejected": {},
            }
        else:
            claims_trail = _apply_claims(
                candidate, affected, cast("dict[str, Any]", draft["claims"]), all_sources
            )
        try:
            # 重写后必再校验：话术不该影响 schema 语义，但"不该"不是"不会"
            _call_validate(check, trace, snapshot, extra_sources)
        except ValueError as e:
            # backup 是改前的深拷贝（含 chain claim），一次还原即可
            _restore(trace, candidate, backup)
            rolled_back += 1
            state.append(_rollback_item(candidate.id, str(e), "after_rewrite"))
            logger.warning(
                "review_local_revision_rolled_back",
                candidate=candidate.id,
                error=str(e),
                stage="after_rewrite",
            )
            continue

        applied += 1
        prior.append(decision)
        decisions.append(decision)
        event = build_revision_event(
            decision,
            revision_id=f"rev_{len(events) + 1:02d}",
            run_id=run_id,
            case_version=decision.revision_no,
            created_at=snapshot.captured_at,  # 不读系统时间：可回放
        )
        events.append(event)
        state.append(
            _state_item(event, decision, claims_trail, str(draft["status"]), severity=severity)
        )
        logger.info(
            "review_local_revision_applied",
            candidate=candidate.id,
            revision_no=decision.revision_no,
            oscillation=decision.oscillation,
            statement_status=draft["status"],
            severity=severity,
            claims_status=claims_trail.get("status"),
            impacted_claims=len(decision.impacted_claim_ids),
            triggering=decision.triggering_evidence_ids,
        )

    return LocalRevisionOutcome(
        trace=trace,
        events=tuple(events),
        decisions=tuple(decisions),
        state=state,
        rollback_count=rolled_back,
        skipped_by_budget=skipped,
    )


def _state_item(
    event: RevisionEvent | None,
    decision: RevisionDecision,
    claims: dict[str, object] | None = None,
    statement_status: str | None = None,
    *,
    severity: str | None = None,
) -> dict[str, object]:
    """留痕条目：RevisionEvent（正式契约）+ RevisionDecision（改口前后/振荡/影响）
    + claims（下游重写的改前/改后，即 Version Control 那一栏）
    + statement_status（结论句是模型改写还是退回确定性版本，为什么）
    + severity（refutes=推翻性降级；qualifies=限定性保留主因）。"""
    return {
        "event": event.model_dump(mode="json") if event is not None else None,
        "decision": decision.model_dump(mode="json"),
        "claims": claims,
        "statement_status": statement_status,
        "severity": severity,
    }


def _rollback_item(candidate_id: str, reason: str, stage: str) -> dict[str, object]:
    """回滚留痕：回答「这条反证为什么没改成结论」，而不是只在日志里留一行。"""
    return {
        "event": None,
        "decision": None,
        "claims": None,
        "statement_status": None,
        "rollback": {"candidate": candidate_id, "reason": reason, "stage": stage},
    }

