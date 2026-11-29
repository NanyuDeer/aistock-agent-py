"""midday 附加 judgment：从同一次 LLM 输出 + 代码侧机会/风险构建投影契约。

不新增 LLM 调用，不改动 display_report / podcast_brief；judgment 仅作为
附加字段供卡片/通知/午报播报消费。
"""

from __future__ import annotations

from collections.abc import Mapping

from aistock_agent.projection.contract import EvidenceRef
from aistock_agent.projection.judgment import Judgment

_VALID_MARKET_VIEWS = frozenset({"bullish", "bearish", "neutral"})
_VALID_CONFIDENCE = frozenset({"high", "medium", "low"})
_DEFAULT_MARKET_VIEW = "neutral"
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


def extract_midday_risk_opportunities(
    report: Mapping[str, object],
) -> tuple[list[str], list[str]]:
    """从已组装 report 中取「午后前瞻」机会与 display_report.risks。

    与 ``_build_midday_report`` 的注入逻辑一致：机会只在「午后前瞻」分段，
    风险在 display_report.risks。
    """
    display = _as_mapping(report.get("display_report"))
    risks = _text_list(display.get("risks"))
    opportunities: list[str] = []
    sections = display.get("sections")
    if isinstance(sections, list):
        for section in sections:
            sec = _as_mapping(section)
            if "午后" in _clean_text(sec.get("title")):
                opportunities = _text_list(sec.get("opportunities"))
                break
    return opportunities, risks


def build_midday_judgment(
    raw: Mapping[str, object] | None,
    *,
    report_date: str,
    summary: str,
    opportunities: list[str],
    risks: list[str],
) -> Judgment:
    """构建 midday judgment；缺失/非法字段逐项降级，不抛异常。"""
    data = _as_mapping(raw) if raw is not None else {}

    market_view = _clean_text(data.get("market_view")).lower()
    if market_view not in _VALID_MARKET_VIEWS:
        market_view = _DEFAULT_MARKET_VIEW

    primary_cause = _clean_text(data.get("primary_cause")) or _clean_text(summary) or None

    key_drivers = _text_list(data.get("key_drivers"))

    confidence = _clean_text(data.get("confidence")).lower()
    if confidence not in _VALID_CONFIDENCE:
        confidence = _DEFAULT_CONFIDENCE

    next_steps = _text_list(data.get("next_steps"))

    # 风险即反证：没有可追溯 URL，provider 留空，不编造来源
    counter_evidence = tuple(
        EvidenceRef(
            source_id=f"midday_risk_{index}",
            provider="",
            title=risk,
            url=None,
        )
        for index, risk in enumerate(_text_list(risks))
    )

    opportunities_clean = _text_list(opportunities)
    risks_clean = _text_list(risks)

    return Judgment(
        kind="midday",
        trade_date=report_date,
        card_title="盘中报",
        notification_prefix="盘中",
        status="ok",
        primary_cause=primary_cause,
        counter_evidence=counter_evidence,
        confidence=confidence,
        next_steps=tuple(next_steps),
        sources=(),
        extra={
            "market_view": market_view,
            "key_drivers": key_drivers,
            "opportunities": opportunities_clean,
            "risks": risks_clean,
            "summary": _clean_text(summary),
        },
    )
