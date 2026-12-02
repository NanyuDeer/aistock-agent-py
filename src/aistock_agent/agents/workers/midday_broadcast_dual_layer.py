"""午报播报 → DualLayerScript 确定性适配器（T06 / 1 档-A）。

只做字段映射：不调 LLM、不新增 claim、不二次解读午报；播报是投影而非新判断。
父判断只引用午报工件显式携带的 ``midday:<date>``（``content.midday_judgment.lineage``
或 content 顶层 ``judgment_id``），否则 ``parent_missing``（§5.7 规则 3/5，禁止伪造）。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

from aistock_agent.research.contracts.artifact import (
    ArtifactRelation,
    ArtifactStatus,
    ConfidenceLevel,
    ParentStatus,
)
from aistock_agent.research.contracts.dual_layer import DualLayerScript
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation

_SH = ZoneInfo("Asia/Shanghai")
_AS_OF_HOUR = 12
_AS_OF_MINUTE = 15
_DISPLAY_FALLBACK = "播报内容暂不可用"
_ROLE_LABELS = {"host": "主持人", "analyst": "分析师"}


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _render_dialogue(dialogue: object) -> str:
    """dialogue 数组 → 可展示文本；非法条目跳过，不编造角色。"""
    if not isinstance(dialogue, list):
        return ""
    lines: list[str] = []
    for item in dialogue:
        entry = _mapping(item)
        content = _text(entry.get("content"))
        if not content:
            continue
        label = _ROLE_LABELS.get(str(entry.get("role")), "主持人")
        lines.append(f"{label}：{content}")
    return "\n".join(lines)


def _as_of(report_date: str) -> datetime:
    """午报播报固定 12:15（不读系统当前时间）。"""
    day = date.fromisoformat(report_date)
    return datetime(
        day.year, day.month, day.day, _AS_OF_HOUR, _AS_OF_MINUTE, tzinfo=_SH
    )


def _midday_judgment_id(report: dict[str, object] | None) -> str:
    """从午报工件提取已落库的 judgment_id；缺失返回空串。"""
    content = _mapping((report or {}).get("content"))
    direct = _text(content.get("judgment_id"))
    if direct:
        return direct
    judgment = _mapping(content.get("midday_judgment"))
    lineage = _mapping(judgment.get("lineage"))
    return _text(lineage.get("judgment_id"))


def _parent(
    *, report: dict[str, object] | None, report_date: str
) -> tuple[list[str], ParentStatus, ArtifactRelation | None]:
    expected = f"midday:{report_date}"
    if _midday_judgment_id(report) != expected:
        return [], "parent_missing", None
    decision = select_relation(
        parent_judgment_ids=[expected],
        current=JudgmentSnapshot(),
        parent=None,
        intent="explain",
        parent_available=True,
    )
    return [expected], decision.parent_status, decision.relation


def build_midday_dual_layer(
    *,
    dialogue_text: str,
    dialogue: list[dict[str, str]],
    midday_report: dict[str, object] | None,
    audio_path: str | None,
    report_date: str,
    run_id: str,
) -> DualLayerScript:
    """午报播报产物 → DualLayerScript（缺失走显式降级）。"""
    rendered = _render_dialogue(dialogue)
    text = _text(dialogue_text)
    display_report = rendered or text
    podcast_brief = text or rendered

    if not display_report or not podcast_brief:
        status: ArtifactStatus = "insufficient"
    elif not _text(audio_path):
        status = "partial"
    else:
        status = "ok"
    confidence: ConfidenceLevel = "low" if status == "insufficient" else "medium"

    parents, parent_status, relation = _parent(
        report=midday_report, report_date=report_date
    )
    as_of = _as_of(report_date)
    return DualLayerScript(
        artifact_id=f"DualLayerScript:{report_date}:mid",
        profile="midday_broadcast",
        report_date=date.fromisoformat(report_date),
        as_of=as_of,
        data_cutoff=as_of,
        run_id=run_id,
        status=status,
        confidence=confidence,
        evidence_ids=[],
        render_targets=["app", "audio"],
        schema_version="dual_layer.v1",
        parent_judgment_ids=parents,
        parent_status=parent_status,
        relation=relation,
        display_report=display_report or _DISPLAY_FALLBACK,
        podcast_brief=podcast_brief or _DISPLAY_FALLBACK,
        audio_path=_text(audio_path) or None,
    )
