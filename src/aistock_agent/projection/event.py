"""event 附加 judgment：把事件投资结论 + 传导反证收敛为投影契约。

反证（event_transmission_counter）必须透出到 judgment，供前端上屏；
不改变 analysis_reports 既有字段与 final_response。
"""

from __future__ import annotations

from collections.abc import Mapping

from aistock_agent.projection.contract import EvidenceRef
from aistock_agent.projection.judgment import Judgment

_VALID_CONFIDENCE = frozenset({"high", "medium", "low"})
_DEFAULT_CONFIDENCE = "medium"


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
