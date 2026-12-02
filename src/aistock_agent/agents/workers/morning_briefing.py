"""晨报 → BriefingEnvelope 确定性适配器（P1-3a 影子模式）。

只做字段映射，不调用 LLM、不新增事实；缺失字段走显式 fallback，
保证任何输入都能产出合法信封（供 RunArchive 对比旧输出）。
"""

from __future__ import annotations

from datetime import date, datetime

from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.contracts.briefing import (
    BriefingEnvelope,
    MorningBody,
    Scenario,
)
from aistock_agent.schemas.lineage import JudgmentRelation

_HEADLINE_MAX_CHARS = 80
_HEADLINE_FALLBACK = "盘前数据不足"
_DEFAULT_INVALIDATOR = "盘前数据不足或出现新事件"
_DEFAULT_SCENARIO_ID = "morning_no_signal"
# 走「无有效情景」兜底时，同一原因必须写进 insufficient_evidence：
# 否则契约会同时出现「数据不足无法判断」和「证据无缺口」的自相矛盾。
_DEFAULT_INSUFFICIENT_EVIDENCE = "盘前数据不足，无法形成可证伪判断"
# major_events 里可能承载事件 id 的键（按优先级取第一个非空值）
_EVENT_ID_KEYS = ("event_id", "id", "source_id")


def _display_report(report: dict[str, object]) -> dict[str, object]:
    """安全取 display_report；缺失/类型异常返回空 dict。"""
    display = report.get("display_report")
    return display if isinstance(display, dict) else {}


def _text(value: object) -> str:
    """仅接受字符串；其他类型按缺失处理（不把 None 变成 "None"）。"""
    return value if isinstance(value, str) else ""


def _string_items(value: object) -> list[str]:
    """提取列表中的非空字符串并去首尾空白。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _stock_names(value: object) -> list[str]:
    """股票列表 → 名称；仅接受 {name: str} 字典，纯代码字符串不视为名称。

    晨报 `stocks` 是股票代码列表，把它直接当"风格/板块假设"会制造无意义条目。
    只有结构化来源明确给出 name 时才映射，避免把 600519 之类的代码写进假设。
    """
    if not isinstance(value, list):
        return []
    names: list[str] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        raw = item.get("name")
        if isinstance(raw, str) and raw.strip():
            names.append(raw.strip())
    return names


def _dedupe_non_empty(values: list[str]) -> list[str]:
    """去首尾空白、丢弃空值并保序去重。"""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = value.strip()
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def _event_ids(major_events: list[dict[str, object]] | None) -> list[str]:
    """按 event_id → id → source_id 取第一个非空字符串 id。"""
    ids: list[str] = []
    for event in major_events or []:
        if not isinstance(event, dict):
            continue
        for key in _EVENT_ID_KEYS:
            raw = event.get(key)
            if isinstance(raw, str) and raw.strip():
                ids.append(raw.strip())
                break
    return ids


def _headline(summary: str) -> str:
    """summary 首行作为标题；空标题退回显式 fallback，超长截断 80 字。"""
    lines = summary.splitlines()
    first_line = lines[0].strip() if lines else ""
    if not first_line:
        return _HEADLINE_FALLBACK
    return first_line[:_HEADLINE_MAX_CHARS]


def _structured_scenarios(
    report: dict[str, object], display: dict[str, object]
) -> list[Scenario]:
    """映射报告自带的结构化情景；无效/缺失返回空列表（由调用方兜底）。"""
    raw = report.get("scenarios")
    if not isinstance(raw, list):
        raw = display.get("scenarios")
    if not isinstance(raw, list):
        return []

    scenarios: list[Scenario] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        if not isinstance(label, str) or not label.strip():
            continue
        raw_scenario_id = item.get("scenario_id")
        scenario_id = (
            raw_scenario_id.strip()
            if isinstance(raw_scenario_id, str) and raw_scenario_id.strip()
            else f"scenario_{index}"
        )
        scenarios.append(
            Scenario(
                scenario_id=scenario_id,
                label=label.strip(),
                trigger_conditions=_string_items(item.get("trigger_conditions")),
                expected_path=_text(item.get("expected_path")),
                invalidator=_text(item.get("invalidator")),
            )
        )
    return scenarios


def _default_scenario() -> Scenario:
    """无结构化情景时的唯一显式情景（不预测方向，只声明不交易）。"""
    return Scenario(
        scenario_id=_DEFAULT_SCENARIO_ID,
        label="无有效情景",
        trigger_conditions=["盘前数据不足，无法形成可证伪判断"],
        expected_path="不交易，等待盘中确认",
        invalidator="出现新的盘前事件或数据",
    )


def build_morning_envelope(
    *,
    report: dict[str, object],
    report_date: str,
    major_events: list[dict[str, object]] | None = None,
    parent_judgment_ids: list[str] | None = None,
    parent_status: ParentStatus | None = None,
    relation: JudgmentRelation | None = None,
) -> BriefingEnvelope:
    """把既有晨报 dict 确定性映射为 BriefingEnvelope。

    不调用 LLM、不补造事实：缺失字段使用显式 fallback，保证返回合法信封。
    ``parent_judgment_ids`` / ``relation`` 表达晨报承接了哪些前序判断，
    由调用方确定性传入；未提供时为空血缘，行为与旧版一致。
    """
    display = _display_report(report)
    summary = _text(display.get("summary"))
    risks = _string_items(display.get("risks"))
    event_ids = _event_ids(major_events)
    structured_scenarios = _structured_scenarios(report, display)
    scenarios = structured_scenarios or [_default_scenario()]
    # invalidators 是「判断被推翻的条件」，只能来自情景失效条件；
    # risks 是风险提示，混用会让可证伪性失真（review 反馈 P1-3a）。
    invalidators = _dedupe_non_empty([s.invalidator for s in scenarios]) or [
        _DEFAULT_INVALIDATOR
    ]
    as_of = datetime.fromisoformat(f"{report_date}T08:30:00+08:00")

    return BriefingEnvelope(
        briefing_id=f"briefing_morning:{report_date}",
        artifact_id=f"briefing_morning:{report_date}",
        judgment_id=f"morning:{report_date}",
        trading_date=date.fromisoformat(report_date),
        profile="briefing_morning",
        as_of=as_of,
        data_cutoff=as_of,
        run_id=f"morning:{report_date}",
        parent_judgment_ids=parent_judgment_ids or [],
        parent_status=parent_status,
        relation=relation,
        headline=_headline(summary),
        summary=summary,
        evidence_ids=event_ids,
        risk_flags=risks,
        body=MorningBody(
            overnight_changes=[],
            today_baseline=summary,
            key_event_ids=event_ids,
            style_sector_hypotheses=_stock_names(display.get("stocks")),
            scenarios=scenarios,
            invalidators=invalidators,
            insufficient_evidence=(
                [] if structured_scenarios else [_DEFAULT_INSUFFICIENT_EVIDENCE]
            ),
        ),
        render_targets=["app", "web", "podcast"],
        schema_version="briefing.v1",
    )
