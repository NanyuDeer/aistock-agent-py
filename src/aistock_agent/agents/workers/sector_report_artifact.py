"""板块分析 → ReportArtifact 确定性适配器（T07 / 1 档）。

只做输出包装：不调 LLM、不改分析主逻辑、不新增 claim。证据 id 来自本轮 ReAct
实际执行过的工具消息（``tool:<name>:<content 摘要>``），保证每条引用都能回指到
本 run 的工具结果；无工具证据时显式 ``partial``，绝不编造来源。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import date

from aistock_agent.research.contracts.artifact import (
    ArtifactStatus,
    ConfidenceLevel,
    ReportArtifact,
    ReportSection,
)
from aistock_agent.utils.date import shanghai_now

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
_SUMMARY_CAP = 200
_QUOTE_CAP = 200
_DEGRADED_MARKERS = ("暂时不可用", "请稍后重试")
_FALLBACK_SUMMARY = "板块分析暂无可展示结论"


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _target_label(tag_code: str, name: str) -> str:
    return _text(tag_code) or _text(name) or "板块"


def _degraded(text: str) -> bool:
    return not text or any(marker in text for marker in _DEGRADED_MARKERS)


def _split_sections(text: str) -> tuple[str, str, list[ReportSection]]:
    """markdown → (title, summary, sections)；无标题时整篇作为一段。"""
    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        summary = text.strip()[:_SUMMARY_CAP] or _FALLBACK_SUMMARY
        return ("", summary, [ReportSection(heading="分析结论", body=text.strip())])

    title = matches[0].group(2).strip()
    preamble = text[: matches[0].start()].strip()
    sections: list[ReportSection] = []
    for index, match in enumerate(matches):
        heading = match.group(2).strip()
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        if body:
            sections.append(ReportSection(heading=heading, body=body))
    summary = preamble[:_SUMMARY_CAP] or (
        sections[0].body[:_SUMMARY_CAP] if sections else _FALLBACK_SUMMARY
    )
    if not sections:
        sections = [ReportSection(heading=title, body=text.strip())]
    return (title, summary, sections)


def _tool_evidence(messages: Sequence[object]) -> tuple[list[str], list[str]]:
    """从 ReAct 消息里收集工具结果 → (evidence_ids, evidence_quotes)。"""
    ids: list[str] = []
    quotes: list[str] = []
    for message in messages:
        name = getattr(message, "name", None)
        if not isinstance(name, str) or not name:
            continue
        content = _text(getattr(message, "content", ""))
        if not content:
            continue
        digest = hashlib.sha1(content.encode("utf-8")).hexdigest()[:10]
        ids.append(f"tool:{name}:{digest}")
        quotes.append(content[:_QUOTE_CAP])
    return ids, quotes


def build_sector_report_artifact(
    *,
    final_response: str,
    tag_code: str,
    report_date: str,
    run_id: str,
    messages: Sequence[object] = (),
    sector_name: str = "",
) -> ReportArtifact:
    """板块分析文本 → ReportArtifact（缺失/降级走显式状态）。"""
    text = final_response.strip()
    evidence_ids, _ = _tool_evidence(messages)
    target = _target_label(tag_code, sector_name)

    if _degraded(text):
        status: ArtifactStatus = "insufficient"
    elif not evidence_ids:
        status = "partial"
    else:
        status = "ok"
    confidence: ConfidenceLevel = "medium" if status == "ok" else "low"

    if text:
        title, summary, sections = _split_sections(text)
    else:
        title, summary, sections = "", _FALLBACK_SUMMARY, []
    title = title or f"板块分析：{target}"
    if not sections and text:
        sections = [ReportSection(heading="分析结论", body=text)]
    if sections and evidence_ids:
        # 工具证据挂在首段：artifact 顶层已列全量 id，段落级引用便于阅读端追溯。
        sections[0] = sections[0].model_copy(update={"evidence_ids": evidence_ids})

    as_of = shanghai_now()
    return ReportArtifact(
        artifact_id=f"report_sector:{report_date}:{target}",
        profile="sector",
        report_date=date.fromisoformat(report_date),
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence=confidence,
        evidence_ids=evidence_ids,
        render_targets=["app", "card"],
        schema_version="report.v1",
        judgment_id=f"sector:{report_date}:{target}",
        parent_judgment_ids=[],
        parent_status="ok",
        relation=None,
        title=title,
        summary=summary,
        sections=sections,
    )


def render_sector_report_markdown(artifact: ReportArtifact) -> str:
    """ReportArtifact → 可展示 markdown（影子 baseline/candidate 双栏用）。"""
    lines = [f"# {artifact.title}", "", artifact.summary]
    for section in artifact.sections:
        lines.extend(["", f"## {section.heading}", "", section.body])
    return "\n".join(lines).strip()
