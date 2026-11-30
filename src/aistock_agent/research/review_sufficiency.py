"""review 溯源结果 → 研究充分性契约的确定性适配器（P0-RK-03）。

把 ``MarketTraceResult``（候选/链）与 ``MarketTraceSnapshot``（冻结来源）映射为
V4 研究契约（``Hypothesis`` / ``EvidenceItem`` / ``CausalEdge``），再交给
``controller.sufficiency.evaluate_sufficiency`` 出门禁结论，供 review 的
「定向补证」循环使用（P0-RK-04 接线）。

为什么单独一层：``sufficiency.py`` 只认 V4 契约，不认 review 的 trace/snapshot；
映射若散落在 review worker 里，门禁就无法离线回放与单测。本模块是纯函数层。

不变量（硬约束）：
- 确定性：排序固定，不读系统时间、不用随机；同一输入逐字节一致。
- ``as_of`` / ``data_cutoff`` 一律取 ``snapshot.captured_at``。
- 证据来源 = ``snapshot.sources ∪ extra_sources``；不新增、不丢证据。
- 只读 trace / snapshot，不修改入参。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import structlog

from aistock_agent.research.contracts.evidence import EvidenceItem
from aistock_agent.research.contracts.research import CausalEdge, Hypothesis, ResearchGap
from aistock_agent.research.controller.sufficiency import SufficiencyReport, evaluate_sufficiency
from aistock_agent.research.local_revision import candidate_to_hypothesis, chain_to_edges
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)

logger = structlog.get_logger()

#: 进入门禁的候选状态。
#:
#: 只映射仍「可被补证影响」的候选：rejected / insufficient 已经是「本日不成立」或
#: 「证据不足到无法解释」，把它们也当成 hypothesis 会让门禁的 alternative 判据被
#: 已排除的候选满足（单一故事也能过关），且必然产生永远无法补齐的 missing_evidence。
_LIVE_STATUSES: frozenset[str] = frozenset({"supported", "weak"})
#: 适配器尚未真正评估的检查维度（见 ``evaluate_review_sufficiency`` 注释）。
_UNSUPPORTED_GAP_TYPES: frozenset[str] = frozenset({"magnitude", "invalidator"})
#: 映射到 V4 契约时统一用版本 1（回改版本化由 local_revision 负责，这里只做首次映射）。
_VERSION = 1


@dataclass(frozen=True)
class ReviewContractBundle:
    """一次 review → 研究契约映射的结果（全部排序固定，可直接比较/回放）。"""

    hypotheses: tuple[Hypothesis, ...]
    evidence: tuple[EvidenceItem, ...]
    edges: tuple[CausalEdge, ...]


def _live_candidates(trace: MarketTraceResult) -> list[CandidateExplanation]:
    """按 id 排序、只保留 supported/weak 的候选（稳定顺序 = 确定性前提）。"""
    return [
        candidate
        for candidate in sorted(trace.candidates, key=lambda item: item.id)
        if candidate.status in _LIVE_STATUSES
    ]


def _to_evidence_item(
    *,
    source_id: str,
    source: SourceRecord,
    candidates: Sequence[CandidateExplanation],
    snapshot: MarketTraceSnapshot,
) -> EvidenceItem:
    """``SourceRecord`` → ``EvidenceItem``（三时间、质量、摘要全部确定性推导）。

    - 事件时间缺失时退回抓取时间，并把时间置信度降为 medium（不假装精确）；
    - ``evidence_kind``：快照事实算直接证据，资讯类算间接证据（需要机制链解释）；
    - ``response_digest`` 取正文 sha1 前 16 位，用于同内容去重与回放核对。
    """
    supports: list[str] = []
    contradicts: list[str] = []
    for candidate in candidates:
        ref = f"{candidate.id}:v{_VERSION}"
        if source_id in candidate.supporting_evidence_ids:
            supports.append(ref)
        if source_id in candidate.counter_evidence_ids:
            contradicts.append(ref)
    event_time = source.occurred_at or source.captured_at
    digest = hashlib.sha1(source.content.encode("utf-8")).hexdigest()[:16]
    return EvidenceItem(
        evidence_id=source_id,
        source=source.provider,
        source_type=source.kind,
        event_time=event_time,
        # 资讯没有独立发布时间字段：以事件时间代替，两者都在快照冻结前采集。
        published_at=event_time,
        fetched_at=source.captured_at,
        as_of=snapshot.captured_at,
        evidence_kind="direct" if source.kind == "market_fact" else "indirect",
        supports_hypothesis_refs=supports,
        contradicts_hypothesis_refs=contradicts,
        data_quality=source.quality or "medium",
        time_confidence="high" if source.occurred_at is not None else "medium",
        tool=source.provider,
        response_digest=digest,
        snapshot_id=snapshot.snapshot_id,
    )


def build_review_contracts(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> ReviewContractBundle:
    """trace + 冻结快照 + 检索登记表 → 门禁可直接消费的 V4 契约包。

    Args:
        trace: review 产出的溯源结果（只读）。
        snapshot: 冻结快照；``captured_at`` 同时充当 as_of 与 data_cutoff。
        extra_sources: A2 按需检索登记的来源（``SEARCH_*``），与快照来源合并。

    Returns:
        ``ReviewContractBundle``：hypotheses 按 id 排序、evidence 按 source_id 排序、
        edges 按候选 id 后按链阶段顺序排列。
    """
    candidates = _live_candidates(trace)
    hypotheses = tuple(
        candidate_to_hypothesis(candidate, version=_VERSION, confidence=trace.confidence)
        for candidate in candidates
    )
    # review 适配器暂不评估量级/反事实：清空 chain_to_edges 的占位文本，让
    # evaluate_sufficiency 如实产出 magnitude/invalidator 缺口，再由
    # evaluate_review_sufficiency 统一过滤并记 review_sufficiency_unsupported_checks，
    # 避免占位文本伪装成「已通过」。实现真实量级/反事实检查后，连同过滤一起删除。
    edges = tuple(
        edge.model_copy(
            update={"magnitude_check": "", "counterfactual_check": ""}
        )
        for candidate in candidates
        for edge in chain_to_edges(
            candidate,
            version=_VERSION,
            confidence=trace.confidence,
            valid_time=snapshot.captured_at,
        )
    )
    sources: dict[str, SourceRecord] = {**snapshot.sources, **(extra_sources or {})}
    evidence = tuple(
        _to_evidence_item(
            source_id=source_id,
            source=source,
            candidates=candidates,
            snapshot=snapshot,
        )
        for source_id, source in sorted(sources.items(), key=lambda item: item[0])
    )
    return ReviewContractBundle(hypotheses=hypotheses, evidence=evidence, edges=edges)


def evaluate_review_sufficiency(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> SufficiencyReport:
    """对一次 review 结果跑确定性充分性门禁（不写叙述文本）。"""
    bundle = build_review_contracts(trace, snapshot, extra_sources=extra_sources)
    report = evaluate_sufficiency(
        run_id=snapshot.snapshot_id,
        issue_id=f"review:{snapshot.trade_date}",
        as_of=snapshot.captured_at,
        data_cutoff=snapshot.captured_at,
        hypotheses=bundle.hypotheses,
        evidence=bundle.evidence,
        causal_edges=bundle.edges,
    )
    # review 适配器目前把 chain_to_edges 的占位文本（"局部回改未评估量级/反事实"）
    # 当作 magnitude_check / counterfactual_check，等于这两个维度**从未真正被评估**：
    # 它们的"通过"只是占位字符串非空造成的假阳性，不能用来抬高 passed。
    # 过滤掉这两类缺口；等适配器能映射真实的量级/反事实判断后再放开。
    filtered = [gap for gap in report.gaps if gap.gap_type in _UNSUPPORTED_GAP_TYPES]
    kept = [gap for gap in report.gaps if gap.gap_type not in _UNSUPPORTED_GAP_TYPES]
    if filtered:
        logger.info(
            "review_sufficiency_unsupported_checks",
            count=len(filtered),
            types=sorted({gap.gap_type for gap in filtered}),
        )
    return report.model_copy(update={"gaps": kept, "passed": not kept})


def high_materiality_gaps(report: SufficiencyReport) -> tuple[ResearchGap, ...]:
    """只挑「高重要性且未处理」的缺口：低价值缺口不该花一轮检索预算。"""
    return tuple(
        gap for gap in report.gaps if gap.materiality == "high" and gap.status == "open"
    )


def render_gap_query_block(gaps: Sequence[ResearchGap]) -> str:
    """把缺口渲染成检索提示块（确定性文本：同一组缺口逐字节一致）。"""
    lines = ["请只补以下研究缺口，不要重复已有结论："]
    for gap in gaps:
        targets = "、".join(gap.target_hypothesis_refs) or "-"
        lines.append(f"- [{gap.gap_type}] {gap.description}（目标：{targets}）")
    return "\n".join(lines)
