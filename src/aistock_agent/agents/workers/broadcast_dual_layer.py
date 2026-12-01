"""晚报播报 → DualLayerScript 确定性适配器（BROADCAST-EVENING-01 / 1 档-A）。

只做字段映射：不调 LLM、不新增 claim、不二次解读 brief；播报是投影而非新判断。
父判断只在源 brief 工件显式携带 ``evening:<date>`` 时引用，否则 ``parent_missing``
（§5.7 规则 3/5，禁止伪造）。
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
from aistock_agent.utils.brief_contract import validate_brief_v1

_SH = ZoneInfo("Asia/Shanghai")
_AS_OF_FALLBACK_HOUR = 18
_AS_OF_FALLBACK_MINUTE = 30
_DISPLAY_FALLBACK = "播报内容暂不可用"
_ROLE_LABELS = {"host": "主持人", "analyst": "分析师"}


def _mapping(value: object) -> dict[str, object]:
    """仅接受字符串键 dict；其他类型按缺失处理。"""
    return value if isinstance(value, dict) else {}


def _text(value: object) -> str:
    """仅接受非空字符串；其他类型按缺失处理。"""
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


def _as_of(report_date: str, brief_content: dict[str, object]) -> datetime:
    """源 brief.as_of 优先；缺失/格式非法退回当日 18:30（不读系统当前时间）。"""
    raw = _text(brief_content.get("as_of"))
    if raw:
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            parsed = None
        if parsed is not None:
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=_SH)
    day = date.fromisoformat(report_date)
    return datetime(
        day.year, day.month, day.day, _AS_OF_FALLBACK_HOUR, _AS_OF_FALLBACK_MINUTE, tzinfo=_SH
    )


def _parent(
    *, brief_content: dict[str, object], report_date: str
) -> tuple[list[str], ParentStatus, ArtifactRelation | None]:
    """父判断只引用 brief 工件显式落库的 ``evening:<date>``。

    父存在时 relation 由 ``select_relation(intent="explain")`` 推导（§5.7 规则 10）；
    缺失时 ``parent_missing`` + 空列表 + relation=None。
    """
    expected = f"evening:{report_date}"
    if _text(brief_content.get("judgment_id")) != expected:
        return [], "parent_missing", None
    decision = select_relation(
        parent_judgment_ids=[expected],
        current=JudgmentSnapshot(),
        parent=None,
        intent="explain",
        parent_available=True,
    )
    return [expected], decision.parent_status, decision.relation


def build_evening_dual_layer(
    *,
    dialogue_text: str,
    dialogue: list[dict[str, str]],
    brief_report: dict[str, object] | None,
    audio_path: str | None,
    report_date: str,
    run_id: str,
    audio_expected: bool = False,
) -> DualLayerScript:
    """晚报播报产物 → DualLayerScript（确定性映射，缺失走显式降级）。"""
    raw_content = _mapping((brief_report or {}).get("content"))
    brief = validate_brief_v1(raw_content) or {}
    brief_ok = bool(brief) and not brief.get("degraded")
    missing_sources = brief.get("missing_sources")
    if isinstance(missing_sources, list) and missing_sources:
        brief_ok = False

    if not brief_ok:
        status: ArtifactStatus = "insufficient"
    elif audio_expected and not _text(audio_path):
        status = "partial"
    else:
        status = "ok"
    confidence: ConfidenceLevel = "low" if status == "insufficient" else "medium"

    rendered = _render_dialogue(dialogue)
    text = _text(dialogue_text)
    display_report = rendered or text or _DISPLAY_FALLBACK
    podcast_brief = text or rendered or _DISPLAY_FALLBACK
    parents, parent_status, relation = _parent(
        brief_content=brief, report_date=report_date
    )
    as_of = _as_of(report_date, brief)

    return DualLayerScript(
        artifact_id=f"DualLayerScript:{report_date}:post",
        profile="broadcast_evening",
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
        display_report=display_report,
        podcast_brief=podcast_brief,
        audio_path=_text(audio_path) or None,
    )
