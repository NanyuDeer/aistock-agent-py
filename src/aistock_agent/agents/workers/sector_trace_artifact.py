"""板块溯源 → AttributionArtifact 确定性适配器（T08 / 1 档-B 契约层）。

只做字段映射与证据抽取：不调 LLM、不新增 claim、不二次解读归因链。
证据 id 取链内 ``stages[].evidence[].url``（``url:<url>``），保证每条结论都能
回指到本 run 的实际证据条目；缺失时显式 ``insufficient``，绝不编造来源。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aistock_agent.research.contracts.artifact import (
    ArtifactRelation,
    ArtifactStatus,
    AttributionArtifact,
    ConfidenceLevel,
    ParentStatus,
)

_SH = ZoneInfo("Asia/Shanghai")
_CLOSE_HOUR = 15
_CLOSE_MINUTE = 30
_FALLBACK_CAUSE = "归因证据不足"


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _stages(trace: Mapping[str, object]) -> list[dict[str, object]]:
    raw = trace.get("stages")
    return [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []


def _primary_cause(trace: Mapping[str, object]) -> str:
    conclusion = _text(trace.get("conclusion"))
    if conclusion:
        return conclusion
    for stage in _stages(trace):
        if stage.get("kind") == "trigger":
            headline = _text(stage.get("headline"))
            if headline:
                return headline
    return _FALLBACK_CAUSE


def _evidence(trace: Mapping[str, object]) -> tuple[list[str], list[str]]:
    """返回 (evidence_ids, evidence_quotes)，按 URL 去重并保持链内顺序。"""
    ids: list[str] = []
    quotes: list[str] = []
    seen: set[str] = set()
    for stage in _stages(trace):
        raw = stage.get("evidence")
        if not isinstance(raw, list):
            continue
        for ref in raw:
            item = _mapping(ref)
            url = _text(item.get("url"))
            if not url or url in seen:
                continue
            seen.add(url)
            ids.append(f"url:{url}")
            title = _text(item.get("title"))
            quotes.append(f"{title} | {url}" if title else url)
    return ids, quotes


def _as_of(report_date: str) -> datetime:
    """板块溯源按收盘 15:30 冻结（不读系统当前时间）。"""
    day = date.fromisoformat(report_date)
    return datetime(
        day.year, day.month, day.day, _CLOSE_HOUR, _CLOSE_MINUTE, tzinfo=_SH
    )


def build_sector_trace_artifact(
    *,
    sector: str,
    trace_result: Mapping[str, object],
    report_date: str,
    run_id: str,
    parent_judgment_ids: list[str],
    parent_status: ParentStatus,
    relation: ArtifactRelation | None,
) -> AttributionArtifact:
    """板块溯源结果 → AttributionArtifact（缺失/证据不足走显式降级）。"""
    evidence_ids, evidence_quotes = _evidence(trace_result)
    sufficient = trace_result.get("attribution_status") == "sufficient"
    status: ArtifactStatus = "ok" if sufficient and evidence_ids else "insufficient"

    raw_confidence = _text(trace_result.get("confidence"))
    if raw_confidence == "high":
        confidence: ConfidenceLevel = "high"
    elif raw_confidence == "medium":
        confidence = "medium"
    else:
        confidence = "low"
    as_of = _as_of(report_date)
    return AttributionArtifact(
        artifact_id=f"report_sector_trace:{report_date}:{sector}",
        profile="sector_trace",
        report_date=date.fromisoformat(report_date),
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence=confidence,
        evidence_ids=evidence_ids,
        render_targets=["card", "report"],
        schema_version="attribution.v1",
        judgment_id=f"sector_trace:{report_date}:{sector}",
        parent_judgment_ids=list(parent_judgment_ids),
        parent_status=parent_status,
        relation=relation,
        target=sector,
        primary_cause=_primary_cause(trace_result),
        evidence_quotes=evidence_quotes,
        source_level="market_fact+event_evidence" if evidence_ids else "market_fact",
    )
