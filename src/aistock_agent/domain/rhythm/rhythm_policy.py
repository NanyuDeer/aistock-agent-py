"""政策催化判定（2026-11-30 spec §4.4）——确定性纯函数，无 IO。

**只做关键词白名单，不做主观定级**：给事件打分（「这条值 3 级还是 5 级」）
和判断持续性都是不可回测的人工判断，一旦引入就失去可归因性。

判定式：**同一事件记录**内，主体词 ≥1 且 主题词 ≥1 → 命中。

必须双命中，是为了挡掉「国常会研究安全生产」这类只含主体词的新闻。
文本范围含 title / summary / payload.content 三者：财联社标题常不含「国常会」，
只扫标题会漏（如「新华时评｜稳市场才能更好稳预期强信心」，正文里才有会议名）。
"""
from __future__ import annotations

from typing import Any

from aistock_agent.config import settings
from aistock_agent.schemas.rhythm_master import PolicyCatalyst

# 主体词：会议 / 机构层级
SUBJECT_WORDS: tuple[str, ...] = (
    "国常会",
    "国务院常务会议",
    "政治局会议",
    "中央经济工作会议",
    "中央金融工作会议",
)

# 主题词：必须与资本市场 / 流动性相关
THEME_WORDS: tuple[str, ...] = (
    "资本市场",
    "股票市场",
    "股市",
    "增量政策",
    "平准基金",
    "降准",
    "降息",
    "流动性",
    "汇金",
    "中长期资金",
    "增持回购",
)

_HEADLINE_MAX = 80


def _record_text(record: dict[str, Any]) -> str:
    """拼接 title / summary / payload.content —— 三者任一都可能含关键词。"""
    payload = record.get("payload")
    content = ""
    if isinstance(payload, dict):
        raw = payload.get("content")
        if isinstance(raw, str):
            content = raw
    return " ".join(
        part
        for part in (
            str(record.get("title") or ""),
            str(record.get("summary") or ""),
            content,
        )
        if part
    )


def detect_policy_catalyst(
    records: list[dict[str, Any]] | None,
    *,
    hit_date: str | None = None,
    version: str | None = None,
) -> PolicyCatalyst:
    """判定给定事件记录中是否存在资本市场级政策催化。

    Args:
        records: `load_event_scrape()` 的返回（EventRecord 列表）；None / [] 视为无事件。
        hit_date: 这些事件所属的交易日（YYYY-MM-DD），原样写入结果供审计。
        version: 阈值版本号，缺省取 settings。

    Returns:
        ``PolicyCatalyst``。无命中时 ``active=False``，不抛异常——事件库为空是常态。
    """
    version = version or settings.rhythm_reversal_threshold_version
    if not records:
        return PolicyCatalyst(active=False, threshold_version=version)

    for record in records:
        if not isinstance(record, dict):
            continue
        text = _record_text(record)
        if not text:
            continue
        subjects = [w for w in SUBJECT_WORDS if w in text]
        themes = [w for w in THEME_WORDS if w in text]
        if subjects and themes:
            headline = str(record.get("title") or "")[:_HEADLINE_MAX] or None
            return PolicyCatalyst(
                active=True,
                hit_date=hit_date,
                matched_subject=subjects,
                matched_theme=themes,
                headline=headline,
                threshold_version=version,
            )
    return PolicyCatalyst(active=False, threshold_version=version)
