"""午报 → BriefingEnvelope 确定性适配器（MIDDAY-01 / 1 档-A）。

只做字段映射：不调 LLM、不新增事实、不二次解读归因；缺失字段走显式 fallback，
保证任何输入都能产出合法信封。父判断只从 ``midday_judgment.lineage`` 读取，
缺失时标 ``parent_missing`` 且不写 relation（§5.7 规则 3/5，禁止伪造）。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import cast
from zoneinfo import ZoneInfo

from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.contracts.briefing import (
    BriefingEnvelope,
    BriefingRelation,
    MiddayBody,
)

_SH = ZoneInfo("Asia/Shanghai")
_HEADLINE_MAX_CHARS = 80
_HEADLINE_FALLBACK = "盘中数据不足"

_VALID_RELATIONS: frozenset[str] = frozenset(
    {"confirm", "weaken", "revise", "reverse", "explain", "verify", "carry_forward"}
)


def _mapping(value: object) -> dict[str, object]:
    """仅接受字符串键 dict；其他类型按缺失处理（LLM 输出不可信）。"""
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    """仅接受字符串；其他类型按缺失处理（不把 None 变成 "None"）。"""
    return value if isinstance(value, str) else ""


def _string_items(value: object) -> list[str]:
    """提取列表中的非空字符串并去首尾空白。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _opportunities(sections: object) -> list[str]:
    """「午后前瞻」段的 opportunities；无该段返回空列表。"""
    if not isinstance(sections, list):
        return []
    for section in sections:
        sec = _mapping(section)
        if "午后" in _text(sec.get("title")):
            return _string_items(sec.get("opportunities"))
    return []


def _headline(summary: str) -> str:
    """summary 首行作为标题；空标题退回显式 fallback，超长截断 80 字。"""
    lines = summary.splitlines()
    first_line = lines[0].strip() if lines else ""
    if not first_line:
        return _HEADLINE_FALLBACK
    return first_line[:_HEADLINE_MAX_CHARS]


def _lineage(
    report: dict[str, object],
) -> tuple[list[str], ParentStatus, BriefingRelation | None]:
    """从 midday_judgment.lineage 取父判断/状态/关系。

    §5.7 规则 9：父判断缺失时用 ``parent_status=parent_missing`` 表达，
    ``parent_judgment_ids`` 保持空列表，不写占位字符串。
    """
    judgment = _mapping(report.get("midday_judgment"))
    lineage = _mapping(judgment.get("lineage"))
    parents = _string_items(lineage.get("parent_judgment_ids"))
    if not parents:
        return [], "parent_missing", None
    parent_status: ParentStatus = (
        "parent_missing" if lineage.get("parent_status") == "parent_missing" else "ok"
    )
    raw_relation = lineage.get("relation")
    relation: BriefingRelation | None = None
    if isinstance(raw_relation, str) and raw_relation in _VALID_RELATIONS:
        relation = cast(BriefingRelation, raw_relation)
    return parents, parent_status, relation


def build_midday_envelope(
    *, report: dict[str, object], report_date: str
) -> BriefingEnvelope:
    """把既有午报 dict 确定性映射为 BriefingEnvelope（不调用 LLM、不补造事实）。"""
    display = _mapping(report.get("display_report"))
    judgment = _mapping(report.get("midday_judgment"))
    extra = _mapping(judgment.get("extra"))
    summary = _text(display.get("summary"))
    risks = _string_items(display.get("risks"))
    parents, parent_status, relation = _lineage(report)
    day = date.fromisoformat(report_date)
    as_of = datetime(day.year, day.month, day.day, 12, 5, tzinfo=_SH)

    return BriefingEnvelope(
        briefing_id=f"briefing_midday:{report_date}",
        artifact_id=f"briefing_midday:{report_date}",
        judgment_id=f"midday:{report_date}",
        trading_date=day,
        profile="briefing_midday",
        as_of=as_of,
        data_cutoff=as_of,
        run_id=f"midday:{report_date}",
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
        headline=_headline(summary),
        summary=summary,
        evidence_ids=[],
        risk_flags=risks,
        body=MiddayBody(
            confirmed_hypothesis_refs=[],
            falsified_hypothesis_refs=[],
            new_drivers=_string_items(extra.get("key_drivers")),
            afternoon_opportunities=_opportunities(display.get("sections")),
            afternoon_risks=risks,
        ),
        render_targets=["app", "web", "podcast"],
        schema_version="briefing.v1",
    )
