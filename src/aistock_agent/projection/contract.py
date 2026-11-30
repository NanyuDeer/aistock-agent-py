"""投影层产物契约：把结构化判断收敛为统一 source。

同一 ``MarketTraceResult`` 可以投影成长文 / 卡片 / 通知，但各形态只应读取
同一份契约字段（来源 / 主因 / 反证 / 置信度 / 下一步），不各自手写格式。

本模块纯派生：不调用 LLM、不取数、不产生副作用，也不复制 review 的 markdown 渲染。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)


@dataclass(frozen=True)
class EvidenceRef:
    """来源引用：只暴露投影需要的四个字段。"""

    source_id: str
    provider: str
    title: str
    url: str | None


def _dedupe(ids: Iterable[str]) -> list[str]:
    """去重并保持出现顺序（空串丢弃）。"""
    seen: set[str] = set()
    out: list[str] = []
    for source_id in ids:
        if source_id and source_id not in seen:
            seen.add(source_id)
            out.append(source_id)
    return out


def _dedupe_text(values: Iterable[str]) -> list[str]:
    """文本去重、去空串、保持顺序。"""
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _to_ref(source_id: str, sources: Mapping[str, SourceRecord]) -> EvidenceRef:
    """解析 source_id；解析不到时保留 id 作为 title，不虚构 provider。"""
    record = sources.get(source_id)
    if record is None:
        return EvidenceRef(source_id=source_id, provider="", title=source_id, url=None)
    return EvidenceRef(
        source_id=source_id,
        provider=record.provider,
        title=record.title,
        url=record.url,
    )


def _candidates_in_priority_order(
    trace: MarketTraceResult,
) -> list[CandidateExplanation]:
    """主因候选排最前，其余保持原顺序。

    卡片/通知只展示前几条来源；主因证据若按 LLM 候选原始顺序排在后面，
    会出现「主因是降准，来源却先列美股/搜索」的错位。
    """
    primary_id = trace.primary_chain_id
    if not primary_id:
        return list(trace.candidates)
    ordered = [candidate for candidate in trace.candidates if candidate.id == primary_id]
    if not ordered:
        return list(trace.candidates)
    ordered.extend(
        candidate for candidate in trace.candidates if candidate.id != primary_id
    )
    return ordered


@dataclass(frozen=True)
class ProjectionSource:
    """投影唯一输入：结构化判断 trace + 冻结快照（可选检索登记表）。"""

    trace: MarketTraceResult
    snapshot: MarketTraceSnapshot
    extra_sources: Mapping[str, SourceRecord] = field(default_factory=dict)

    @property
    def trade_date(self) -> str:
        return self.snapshot.trade_date

    @property
    def card_title(self) -> str:
        """卡片标题（review 语义固定；midday/event 由各自 judgment 提供）。"""
        return "A股收盘溯源"

    @property
    def notification_prefix(self) -> str:
        """通知首行前缀（review 语义固定）。"""
        return "A股收盘"

    @property
    def status(self) -> str:
        return self.trace.attribution_status

    @property
    def confidence(self) -> str:
        return self.trace.confidence

    @property
    def summary(self) -> str | None:
        """一句话主因；空串视为未生成。"""
        summary = (self.trace.attribution_summary or "").strip()
        return summary or None

    @property
    def primary_cause(self) -> str | None:
        """主因：summary 优先，其次 primary 候选 verdict，再次首个 supported 候选。"""
        summary = self.summary
        if summary:
            return summary
        primary_id = self.trace.primary_chain_id
        if primary_id:
            for candidate in self.trace.candidates:
                if candidate.id == primary_id and candidate.verdict.strip():
                    return candidate.verdict
        for candidate in self.trace.candidates:
            if candidate.status == "supported" and candidate.verdict.strip():
                return candidate.verdict
        return None

    @property
    def counter_evidence(self) -> list[EvidenceRef]:
        """所有候选反证的并集（去重保序）。"""
        ids = _dedupe(
            source_id
            for candidate in _candidates_in_priority_order(self.trace)
            for source_id in candidate.counter_evidence_ids
        )
        return self._resolve(ids)

    @property
    def sources(self) -> list[EvidenceRef]:
        """trace 中所有被引用 id 的并集：支持证据 + 反证 + 链节点证据（主因优先）。"""
        ids: list[str] = []
        for candidate in _candidates_in_priority_order(self.trace):
            ids.extend(candidate.supporting_evidence_ids)
            ids.extend(candidate.counter_evidence_ids)
            if candidate.chain is not None:
                for node in candidate.chain.nodes:
                    ids.extend(node.evidence_ids)
        return self._resolve(_dedupe(ids))

    @property
    def next_steps(self) -> list[str]:
        """下一步：观察项 + 未解问题（去重保序）。"""
        return _dedupe_text(
            [*self.trace.observation_items, *self.trace.unresolved_questions]
        )

    @property
    def scenarios(self) -> list[str]:
        return list(self.trace.scenarios)

    @property
    def invalidation_conditions(self) -> list[str]:
        return list(self.trace.invalidation_conditions)

    def _resolve(self, ids: Iterable[str]) -> list[EvidenceRef]:
        known: dict[str, SourceRecord] = {**self.snapshot.sources, **self.extra_sources}
        return [_to_ref(source_id, known) for source_id in ids]


def build_projection_source(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> ProjectionSource:
    """构造投影输入（检索登记表可选）。"""
    return ProjectionSource(
        trace=trace,
        snapshot=snapshot,
        extra_sources=extra_sources or {},
    )
