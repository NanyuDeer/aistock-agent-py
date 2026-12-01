"""晚报 → BriefingEnvelope 确定性适配器（EVENING-ENVELOPE-01 / 1 档-A）。

只做字段映射：不调 LLM、不新增事实、不二次解读归因。父判断与规范 ID 由调用方
（``projection/briefing.py:attach_evening_lineage``）传入，adapter 内不得再次解析父。
缺失字段用空串/空列表表达，并由 ``evening_body_missing_fields`` 显式列出，禁止编造。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.contracts.briefing import (
    BriefingEnvelope,
    BriefingRelation,
    EveningBody,
)

_SH = ZoneInfo("Asia/Shanghai")
_HEADLINE_MAX_CHARS = 80
_HEADLINE_FALLBACK = "晚报数据不足"
_AS_OF_HOUR = 18
_AS_OF_MINUTE = 30
_CUTOFF_HOUR = 15
_CUTOFF_MINUTE = 30


def _mapping(value: object) -> dict[str, object]:
    """仅接受字符串键 dict；其他类型按缺失处理（落库数据不可信）。"""
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    """仅接受字符串；其他类型按缺失处理（不把 None 变成 "None"）。"""
    return value if isinstance(value, str) else ""


def _string_items(value: object) -> list[str]:
    """提取列表中的非空字符串并去首尾空白。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _list_of_mappings(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _looks_like_raw_json(text: str) -> bool:
    """识别原始 JSON 片段：归因摘要只能是可读文本，不能展示 JSON。"""
    stripped = text.lstrip()
    if not stripped.startswith(("{", "[")):
        return False
    try:
        json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return False
    return True


def _summary(brief: dict[str, object]) -> str:
    """取第一条非空 conclusion（归因结论）；全空返回空串。"""
    items = brief.get("items")
    if not isinstance(items, list):
        return ""
    for item in items:
        conclusion = _text(_mapping(item).get("conclusion")).strip()
        if conclusion:
            return conclusion
    return ""


def _headline(summary: str) -> str:
    """summary 首行作为标题；空标题退回显式 fallback，超长截断 80 字。"""
    first_line = summary.splitlines()[0].strip() if summary else ""
    return first_line[:_HEADLINE_MAX_CHARS] if first_line else _HEADLINE_FALLBACK


def _evidence_ids(brief: dict[str, object]) -> list[str]:
    """从 brief item 的 evidence 提取报告 id（去重保序）。"""
    items = brief.get("items")
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        for entry in _list_of_mappings(_mapping(item).get("evidence")):
            report_id = _text(entry.get("id")).strip()
            if report_id and report_id not in ids:
                ids.append(report_id)
    return ids


def _review_content(review_report: dict[str, object] | None) -> dict[str, object]:
    return _mapping(_mapping(review_report).get("content"))


def _review_trace(review_report: dict[str, object] | None) -> dict[str, object]:
    return _mapping(_mapping(_review_content(review_report).get("market_trace")).get("trace"))


def _closing_attribution_ref(trace: dict[str, object]) -> str:
    """收盘归因引用：归因摘要优先，空则回退主因链 ID；都缺失返回空串。"""
    summary = _text(trace.get("attribution_summary")).strip()
    if summary and not _looks_like_raw_json(summary):
        return summary
    return _text(trace.get("primary_chain_id")).strip()


def _prediction_scorecard(trace: dict[str, object]) -> list[str]:
    """把 review 的预判对账结果映射为确定性文本行；无该字段返回空列表。"""
    validation = _mapping(trace.get("prediction_validation"))
    status = _text(validation.get("status")).strip()
    if not status:
        return []
    lines = [f"预判对账：{status}"]
    for hit in _list_of_mappings(validation.get("sector_hits")):
        sector = _text(hit.get("sector")).strip()
        morning = _text(hit.get("morning_direction")).strip()
        actual = _text(hit.get("actual_direction")).strip()
        result = _text(hit.get("result")).strip()
        if not (sector and morning and actual and result):
            continue
        line = f"板块 {sector}：早报 {morning} → 实际 {actual}，{result}"
        note = _text(hit.get("deviation_note")).strip()
        if note:
            line += f"（{note}）"
        lines.append(line)
    for hit in _list_of_mappings(validation.get("event_hits")):
        title = _text(hit.get("event_title")).strip()
        actual_impact = _text(hit.get("actual_impact")).strip()
        result = _text(hit.get("result")).strip()
        if not (title and actual_impact and result):
            continue
        line = f"事件 {title}：实际 {actual_impact}，{result}"
        note = _text(hit.get("note")).strip()
        if note:
            line += f"（{note}）"
        lines.append(line)
    overall_note = _text(validation.get("overall_note")).strip()
    if overall_note:
        lines.append(overall_note)
    return lines


def evening_body_missing_fields(body: EveningBody) -> list[str]:
    """列出 EveningBody 的缺失必填字段（按固定顺序），供影子层判 insufficient。"""
    missing: list[str] = []
    if not body.closing_attribution_ref.strip():
        missing.append("closing_attribution_ref")
    if not body.market_trace_judgment_id.strip():
        missing.append("market_trace_judgment_id")
    if not body.prediction_scorecard:
        missing.append("prediction_scorecard")
    if not body.errors_and_unresolved:
        missing.append("errors_and_unresolved")
    if not body.next_day_verification:
        missing.append("next_day_verification")
    return missing


def build_evening_envelope(
    *,
    brief: dict[str, object],
    review_report: dict[str, object] | None,
    report_date: str,
    parent_judgment_ids: list[str] | None = None,
    parent_status: ParentStatus | None = None,
    relation: BriefingRelation | None = None,
) -> BriefingEnvelope:
    """把 evening brief + review 落库报告映射为 BriefingEnvelope（不补造事实）。

    ``parent_judgment_ids`` / ``parent_status`` / ``relation`` 必须由调用方传入
    （来自 ``attach_evening_lineage``），本函数不解析父判断。
    """
    day = date.fromisoformat(report_date)
    as_of = datetime(day.year, day.month, day.day, _AS_OF_HOUR, _AS_OF_MINUTE, tzinfo=_SH)
    data_cutoff = datetime(
        day.year, day.month, day.day, _CUTOFF_HOUR, _CUTOFF_MINUTE, tzinfo=_SH
    )
    summary = _summary(brief)
    trace = _review_trace(review_report)
    parents = list(parent_judgment_ids or [])
    body = EveningBody(
        closing_attribution_ref=_closing_attribution_ref(trace),
        # 只引用调用方已确认落库的 review 父；父缺失时留空，禁止伪造。
        market_trace_judgment_id=parents[0] if parents and parent_status == "ok" else "",
        prediction_scorecard=_prediction_scorecard(trace),
        errors_and_unresolved=_string_items(trace.get("unresolved_questions")),
        next_day_verification=_string_items(trace.get("observation_items")),
    )

    return BriefingEnvelope(
        briefing_id=f"briefing_evening:{report_date}",
        artifact_id=f"briefing_evening:{report_date}",
        judgment_id=f"evening:{report_date}",
        trading_date=day,
        profile="briefing_evening",
        as_of=as_of,
        data_cutoff=data_cutoff,
        run_id=f"evening:{report_date}",
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
        headline=_headline(summary),
        summary=summary,
        evidence_ids=_evidence_ids(brief),
        risk_flags=[],
        body=body,
        render_targets=["app", "web", "podcast"],
        schema_version="briefing.v1",
    )
