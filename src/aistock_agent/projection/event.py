"""event 附加 judgment：把事件投资结论 + 传导反证收敛为投影契约。

反证（event_transmission_counter）必须透出到 judgment，供前端上屏；
不改变 analysis_reports 既有字段与 final_response。

2026-12-02（EVENT-D1-01）：新增 ``build_event_report_artifact``——把
``analysis_reports`` 映射为规范 §5.6 的 ``ReportArtifact``（1 档-A 契约）。
纯映射、无 IO、不写库；旧 ``build_event_judgment`` 保留不动，零行为变化。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime

from aistock_agent.projection.contract import EvidenceRef
from aistock_agent.projection.judgment import Judgment
from aistock_agent.research.contracts import ReportArtifact, ReportSection

_VALID_CONFIDENCE = frozenset({"high", "medium", "low"})
_DEFAULT_CONFIDENCE = "medium"

#: 契约投影目标（§5.6：ReportArtifact → app / web）。
_RENDER_TARGETS: tuple[str, ...] = ("app", "web")


def _clean_text(value: object) -> str:
    """非空字符串 → strip 后文本；其余 → 空串。"""
    return value.strip() if isinstance(value, str) else ""


def _text_list(value: object) -> list[str]:
    """收敛为去重、去空、保序的字符串列表。"""
    if not isinstance(value, list):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        text = _clean_text(item)
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _as_mapping(value: object) -> Mapping[str, object]:
    """只接受字符串键映射，其他值按空映射处理（LLM 输出不可信）。"""
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return value
    return {}


def _focus_industries(value: object) -> list[dict[str, object]]:
    """保留 investment.focusIndustries 的原始结构（前端直接消费）。"""
    if not isinstance(value, list):
        return []
    return [
        dict(item)
        for item in value
        if isinstance(item, Mapping) and all(isinstance(key, str) for key in item)
    ]


def build_event_judgment(
    analysis_reports: Mapping[str, object],
    *,
    event_meta: Mapping[str, object],
    report_date: str,
) -> Judgment:
    """从 analysis_reports 构建 event judgment（字段缺失逐项降级）。"""
    investment = _as_mapping(analysis_reports.get("event_investment"))
    counter = _as_mapping(analysis_reports.get("event_transmission_counter"))
    understanding = _as_mapping(analysis_reports.get("event_understanding"))

    conclusion = _clean_text(investment.get("conclusion"))
    summary = _clean_text(understanding.get("summary"))
    primary_cause = conclusion or summary or None

    counter_points = _text_list(counter.get("counter_points"))
    counter_evidence = tuple(
        EvidenceRef(
            source_id=f"counter_{index}",
            provider="",
            title=point,
            url=None,
        )
        for index, point in enumerate(counter_points)
    )

    transmission_confidence = _clean_text(
        counter.get("transmission_confidence")
    ).lower()
    confidence = (
        transmission_confidence
        if transmission_confidence in _VALID_CONFIDENCE
        else _DEFAULT_CONFIDENCE
    )

    key_points = _text_list(investment.get("keyPoints"))
    opportunities = _text_list(investment.get("opportunities"))
    # 下一步 = 核心逻辑要点 + 投资机会（去重保序）
    next_steps: list[str] = []
    seen_steps: set[str] = set()
    for item in [*key_points, *opportunities]:
        if item not in seen_steps:
            seen_steps.add(item)
            next_steps.append(item)

    source = _clean_text(event_meta.get("source"))
    title = _clean_text(event_meta.get("title"))
    sources: tuple[EvidenceRef, ...]
    if source:
        sources = (
            EvidenceRef(
                source_id="event_source",
                provider=_clean_text(event_meta.get("source_name")),
                title=title,
                url=source,
            ),
        )
    else:
        sources = ()

    return Judgment(
        kind="event",
        trade_date=report_date,
        card_title="事件研判",
        notification_prefix="事件",
        status="ok",
        primary_cause=primary_cause,
        counter_evidence=counter_evidence,
        confidence=confidence,
        next_steps=tuple(next_steps),
        sources=sources,
        extra={
            "event_id": _clean_text(event_meta.get("eventId"))
            or _clean_text(investment.get("id")),
            "title": title,
            "key_points": key_points,
            "focus_industries": _focus_industries(investment.get("focusIndustries")),
            "opportunities": opportunities,
            "risks": _text_list(investment.get("risks")),
            "rating": _clean_text(investment.get("rating")),
            "counter_points": counter_points,
            "counter_note": _clean_text(counter.get("counter_note")),
            "transmission_confidence": transmission_confidence,
        },
    )


# ─────────────────────────────────────────────────────────────────────────────
# EVENT-D1-01：1 档-A 契约（ReportArtifact）
# ─────────────────────────────────────────────────────────────────────────────


def event_lineage_fields(event_id: str) -> dict[str, object]:
    """落库副本必须写入的血缘字段（§5.7 规则 2/13/16）。

    只用于 ``persist_event_report`` 的落库 content 顶层，**不进内存报告与缓存**
    （避免污染影子/缓存口径）。event 无强制父：``parent_status=ok`` + ``relation=None``，
    不伪造 ``parent_missing``（§5.8 wind_leader 同款约定）。
    """
    return {
        "judgment_id": f"event:{event_id}",
        "artifact_id": f"report_event:{event_id}",
        "judgment_profile": "event",
        "parent_judgment_ids": [],
        "parent_status": "ok",
        "relation": None,
    }


def event_gate_structured(
    analysis_reports: Mapping[str, object],
    artifact: ReportArtifact,
) -> dict[str, object]:
    """给 ``flag_gate`` 的确定性事实（口径问题修复，见 PR 说明）。

    **为什么需要**：`event_analyst` 的 ``ground_truth_kind="attribution"``，默认评分器
    优先读 ``structured["sectors"]`` 做板块维（0.3 权重），缺失时退回由
    ``final_response``（播报摘要，150–200 字，不含板块清单）LLM 抽取 → 板块维必然为 0。
    这里把 worker 自己产出的传导链行业**原样**透出，属确定性事实，不是新增结论。

    Returns:
        ``sectors``：传导链行业 + 核心行业（按 impactStrength 原顺序去重）；
        ``confidence``/``status``/``judgment_id``：审计与错误标签用；
        ``report_text``：完整报告正文（标题 + 五段），供平台按 ReportArtifact
        口径评分（目前默认评分器只读 ``final_response``，这是平台待补的口径）。
    """
    transmission = _as_mapping(analysis_reports.get("event_transmission"))
    sectors: list[str] = []
    seen: set[str] = set()

    core_name = _clean_text(_as_mapping(transmission.get("coreIndustry")).get("name"))
    if core_name and core_name not in seen:
        seen.add(core_name)
        sectors.append(core_name)

    for item in _as_list(transmission.get("chain")):
        if not isinstance(item, Mapping):
            continue
        industry = _clean_text(item.get("industry"))
        if industry and industry not in seen:
            seen.add(industry)
            sectors.append(industry)

    report_lines = [f"## {artifact.title}", "", artifact.summary, ""]
    for section in artifact.sections:
        report_lines.append(f"### {section.heading}")
        body_lines = [line for line in section.body.split("\n") if line.strip()]
        if body_lines:
            report_lines.append(body_lines[0])
            for extra in body_lines[1:]:
                report_lines.append(f"- {extra}")
        report_lines.append("")

    return {
        "sectors": sectors,
        "confidence": artifact.confidence,
        "status": artifact.status,
        "judgment_id": artifact.judgment_id,
        "report_date": artifact.report_date.isoformat(),
        "report_text": "\n".join(report_lines).strip(),
    }


def _as_list(value: object) -> list[object]:
    """只接受 list，其余按空列表处理（LLM 输出不可信）。"""
    return list(value) if isinstance(value, Sequence) and not isinstance(value, str) else []


def _understanding_section(understanding: Mapping[str, object]) -> str:
    """事件理解段落正文：summary + 核心变量变化。"""
    lines: list[str] = []
    summary = _clean_text(understanding.get("summary"))
    if summary:
        lines.append(summary)
    for item in _as_list(understanding.get("coreChanges")):
        if not isinstance(item, Mapping):
            continue
        variable = _clean_text(item.get("variable"))
        before = _clean_text(item.get("before"))
        after = _clean_text(item.get("after"))
        if variable:
            lines.append(f"{variable}：{before} → {after}")
    return "\n".join(lines)


def _transmission_section(transmission: Mapping[str, object]) -> str:
    """传导路径段落正文：机制 + 产业链条目（按已有顺序，不再排序）。"""
    lines: list[str] = []
    mechanism = _clean_text(transmission.get("mechanism"))
    if mechanism:
        lines.append(mechanism)
    core = _as_mapping(transmission.get("coreIndustry"))
    core_name = _clean_text(core.get("name"))
    if core_name:
        lines.append(f"核心行业：{core_name}（{_clean_text(core.get('impact'))}）")
    for item in _as_list(transmission.get("chain")):
        if not isinstance(item, Mapping):
            continue
        industry = _clean_text(item.get("industry"))
        if not industry:
            continue
        relation = _clean_text(item.get("relation")) or "相关行业"
        direction = _clean_text(item.get("direction"))
        reason = _clean_text(item.get("reason"))
        suffix = f"，{reason}" if reason else ""
        lines.append(f"{industry}（{relation}，{direction}）{suffix}")
    return "\n".join(lines)


def _history_section(history: object) -> str:
    """历史复盘段落正文：每条历史事件一行。"""
    lines: list[str] = []
    for item in _as_list(history):
        if not isinstance(item, Mapping):
            continue
        title = _clean_text(item.get("title"))
        if not title:
            continue
        year = _clean_text(item.get("year"))
        sentiment = _clean_text(item.get("sentiment"))
        change = _clean_text(item.get("industryChange"))
        head = f"{year} {title}".strip()
        tail = "，".join(part for part in (sentiment, change) if part)
        lines.append(f"{head}（{tail}）" if tail else head)
    return "\n".join(lines)


def _investment_section(investment: Mapping[str, object]) -> str:
    """投资研判段落正文：结论 + 要点 + 机会 + 风险。"""
    lines: list[str] = []
    conclusion = _clean_text(investment.get("conclusion"))
    if conclusion:
        lines.append(conclusion)
    for label, key in (("要点", "keyPoints"), ("机会", "opportunities"), ("风险", "risks")):
        items = _text_list(investment.get(key))
        if items:
            lines.append(f"{label}：" + "；".join(items))
    return "\n".join(lines)


def _counter_section(counter: Mapping[str, object]) -> str:
    """反证段落正文（仅 C+ 链路有）：反证要点 + 备注。"""
    lines = _text_list(counter.get("counter_points"))
    note = _clean_text(counter.get("counter_note"))
    if note:
        lines.append(note)
    return "\n".join(lines)


def _artifact_status(
    *,
    has_understanding: bool,
    has_transmission: bool,
    has_investment: bool,
    has_summary: bool,
) -> str:
    """契约状态：理解缺失即 insufficient；传导/研判/摘要任一缺失降 partial。"""
    if not has_understanding:
        return "insufficient"
    if not (has_transmission and has_investment and has_summary):
        return "partial"
    return "ok"


def build_event_report_artifact(
    analysis_reports: Mapping[str, object],
    *,
    event_meta: Mapping[str, object],
    report_date: date,
    run_started_at: datetime,
    run_id: str,
) -> ReportArtifact:
    """把 event 的 ``analysis_reports`` 映射为 §5.6 的 ``ReportArtifact``。

    纯映射：不读网络、不写库、不改 ``analysis_reports``；失败由调用方兜底。

    Notes:
        ``evidence_ids`` 留空——1 档不建证据账本，evidence_id 属 2 档产出
        （规范 §5.9.3 `ReportArtifact` 行 + §11.1）。此处不伪造证据 ID。
    """
    understanding = _as_mapping(analysis_reports.get("event_understanding"))
    transmission = _as_mapping(analysis_reports.get("event_transmission"))
    investment = _as_mapping(analysis_reports.get("event_investment"))
    counter = _as_mapping(analysis_reports.get("event_transmission_counter"))
    history = analysis_reports.get("event_history")

    event_id = (
        _clean_text(event_meta.get("eventId"))
        or _clean_text(investment.get("id"))
        or "unknown"
    )
    title = _clean_text(event_meta.get("title")) or _clean_text(understanding.get("title"))
    primary_cause = (
        _clean_text(investment.get("conclusion"))
        or _clean_text(understanding.get("summary"))
    )
    summary = _clean_text(analysis_reports.get("event_podcast_brief")) or primary_cause

    transmission_confidence = _clean_text(counter.get("transmission_confidence")).lower()
    confidence = (
        transmission_confidence
        if transmission_confidence in _VALID_CONFIDENCE
        else _DEFAULT_CONFIDENCE
    )

    status = _artifact_status(
        has_understanding=bool(understanding),
        has_transmission=bool(transmission),
        has_investment=bool(investment),
        has_summary=bool(summary),
    )

    sections: list[ReportSection] = []
    for heading, body in (
        ("事件理解", _understanding_section(understanding)),
        ("传导路径", _transmission_section(transmission)),
        ("历史复盘", _history_section(history)),
        ("投资研判", _investment_section(investment)),
        ("传导反证", _counter_section(counter)),
    ):
        if body:
            sections.append(ReportSection(heading=heading, body=body))

    return ReportArtifact(
        artifact_id=f"report_event:{event_id}",
        profile="event",
        report_date=report_date,
        as_of=run_started_at,
        data_cutoff=run_started_at,
        run_id=run_id,
        status=status,  # type: ignore[arg-type]
        confidence=confidence,  # type: ignore[arg-type]
        evidence_ids=[],
        render_targets=list(_RENDER_TARGETS),
        judgment_id=f"event:{event_id}",
        # §5.7：event 无强制父；无上游时 parent_status=ok + relation=None（不伪造 parent_missing）。
        parent_judgment_ids=[],
        parent_status="ok",
        relation=None,
        title=title or f"事件 {event_id}",
        summary=summary or "（无摘要）",
        sections=sections,
    )

