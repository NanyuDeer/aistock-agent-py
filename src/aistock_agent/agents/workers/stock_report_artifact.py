"""个股分析 → ReportArtifact 的确定性适配器（T18 / STOCK-D1-01，1 档）。

只做输出包装：不调用 LLM、不改分析主逻辑、不新增 claim。证据 id 来自本轮
ReAct 实际执行过的工具消息（``tool:<name>:<content 摘要>``），保证每条引用
都能回指本 run 的工具结果；无工具证据时显式 ``partial``，绝不编造来源。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date

from aistock_agent.research.contracts.artifact import (
    ArtifactStatus,
    ConfidenceLevel,
    ReportArtifact,
    ReportSection,
)
from aistock_agent.utils.date import shanghai_now

_SUMMARY_CAP = 200
_DEGRADED_MARKERS = ("暂时不可用", "请稍后重试")
_FALLBACK_SUMMARY = "个股分析暂无可展示结论"


def _text(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _degraded(text: str) -> bool:
    return any(marker in text for marker in _DEGRADED_MARKERS)


def _split_sections(text: str) -> tuple[str, str, list[ReportSection]]:
    """拆标题 / 摘要 / 章节：``#`` 标题，``##`` 起章节。"""
    lines = text.splitlines()
    title = ""
    summary_lines: list[str] = []
    sections: list[ReportSection] = []
    current_heading: str | None = None
    current_body: list[str] = []

    def flush() -> None:
        if current_heading is None:
            return
        body = "\n".join(current_body).strip()
        if body:
            sections.append(ReportSection(heading=current_heading, body=body))

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("## "):
            flush()
            current_heading = stripped[3:].strip() or "结论"
            current_body = []
        elif stripped.startswith("# "):
            flush()
            title = stripped[2:].strip()
            current_heading = None
            current_body = []
        elif current_heading is None:
            if stripped:
                summary_lines.append(stripped)
        else:
            current_body.append(line)
    flush()

    summary = " ".join(summary_lines).strip() or _FALLBACK_SUMMARY
    return title, summary[:_SUMMARY_CAP], sections


def _tool_evidence(messages: Sequence[object]) -> tuple[list[str], list[str]]:
    """从工具消息提取 ``tool:<name>:<digest>`` 证据 id 与工具名（去重保序）。"""
    evidence_ids: list[str] = []
    tools: list[str] = []
    for message in messages:
        name = _text(getattr(message, "name", ""))
        content = _text(getattr(message, "content", ""))
        if not name or not content:
            continue
        digest = hashlib.sha1(content.encode("utf-8")).hexdigest()[:10]
        evidence_id = f"tool:{name}:{digest}"
        if evidence_id not in evidence_ids:
            evidence_ids.append(evidence_id)
        if name not in tools:
            tools.append(name)
    return evidence_ids, tools


def build_stock_report_artifact(
    *,
    final_response: str,
    symbol: str,
    report_date: str,
    run_id: str,
    messages: Sequence[object] = (),
) -> ReportArtifact:
    """把旧链最终文本确定性包装为 ReportArtifact.v1（无 LLM、无新增 claim）。"""
    text = final_response.strip()
    target = symbol.strip() or "个股"
    evidence_ids, _ = _tool_evidence(messages)

    status: ArtifactStatus
    if _degraded(text):
        status = "insufficient"
    elif not evidence_ids:
        status = "partial"
    else:
        status = "ok"
    confidence: ConfidenceLevel = "medium" if status == "ok" else "low"

    if text:
        title, summary, sections = _split_sections(text)
    else:
        title, summary, sections = "", _FALLBACK_SUMMARY, []
    title = title or f"个股分析：{target}"
    if text and not sections:
        sections = [ReportSection(heading="分析结论", body=text)]
    if sections and evidence_ids:
        sections[0] = sections[0].model_copy(update={"evidence_ids": evidence_ids})

    as_of = shanghai_now()
    return ReportArtifact(
        artifact_id=f"report_stock:{report_date}:{target}",
        profile="stock",
        report_date=date.fromisoformat(report_date),
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence=confidence,
        evidence_ids=evidence_ids,
        render_targets=["app", "card"],
        schema_version="report.v1",
        judgment_id=f"stock:{report_date}:{target}",
        parent_judgment_ids=[],
        parent_status="ok",
        relation=None,
        title=title,
        summary=summary,
        sections=sections,
    )


def render_stock_report_markdown(artifact: ReportArtifact) -> str:
    """把结构化 artifact 降级渲染回 Markdown（影子对照用，不进入用户响应）。"""
    lines = [f"# {artifact.title}", "", artifact.summary]
    for section in artifact.sections:
        lines.extend(["", f"## {section.heading}", "", section.body])
    if artifact.status != "ok":
        lines.extend(["", f"> status={artifact.status} confidence={artifact.confidence}"])
    return "\n".join(lines).strip()
