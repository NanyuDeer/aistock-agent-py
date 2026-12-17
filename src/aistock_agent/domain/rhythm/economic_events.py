# src/aistock_agent/domain/rhythm/economic_events.py
"""经济日历预告（任务 2 · 经济日历接入）。

定位（与 ``event_calendar.py`` 的 L1 交割日日历是两张不同的表，不可混用）：
- 本模块只读 ``economic_calendar``（044 迁移建的表），**只做「未来预告」**；
- 第三方日历不能证明「当时市场知道什么」，因此不参与 PIT 打分、不写回结果；
- ``time_precision='day'`` 的行只有日期没有时刻 —— 不得反推具体时刻，
  也不得把「待公布」说成「已公布」。

本模块是**纯函数、无 IO**：数据由调用方查好后以参数传入（与 ``market_state.py``
同风格，保持 domain 层可单测、可回放）。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import timedelta
from typing import Literal

from aistock_agent.schemas.rhythm_master import BreakSignal

__all__ = [
    "DEFAULT_UPCOMING_DAYS",
    "MAX_WEEK_EVENTS",
    "NO_TIME_PLACEHOLDER",
    "WEEK_MIN_IMPORTANCE",
    "EconomicEvent",
    "attach_upcoming_events",
    "economic_event_from_row",
    "economic_events_from_rows",
    "upcoming_this_week",
]

#: 破局条件挂窗口：默认前瞻 14 天（≈两个自然周，覆盖一个完整 FOMC 前观察窗）
DEFAULT_UPCOMING_DAYS = 14
#: 本周宏观日历最多返回 5 条（前端卡片高度有限，按 重要性 DESC、日期 ASC 取前 5）
MAX_WEEK_EVENTS = 5
#: 「本周要闻」只取高重要性事件（4 = 重要、5 = 顶级）
WEEK_MIN_IMPORTANCE = 4
#: time_precision='day' 时的时刻占位文案：显示「待公布」而非编造时刻
NO_TIME_PLACEHOLDER = "待公布"

TimePrecision = Literal["day", "exact"]


@dataclass(frozen=True, slots=True)
class EconomicEvent:
    """经济日历单行（对应 ``economic_calendar`` 表一行）。"""

    event_key: str
    title: str
    country: str
    importance: int
    event_date: date_cls
    time_precision: TimePrecision = "day"
    event_time: str | None = None
    timezone: str = "America/New_York"
    source: str = "jpm_2027"


def _parse_date(value: object) -> date_cls | None:
    """把 'YYYY-MM-DD' / date / datetime 解析成 date；无法解析返回 None。"""
    if isinstance(value, date_cls):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date_cls.fromisoformat(text[:10])
    except ValueError:
        return None


def economic_event_from_row(row: dict[str, object]) -> EconomicEvent | None:
    """把一行 dict（app-api 返回的 JSON 行）转成 ``EconomicEvent``。

    解析失败返回 None —— 调用方跳过该行，不抛异常（数据缺失不阻断主流程）。
    """
    event_date = _parse_date(row.get("event_date"))
    if event_date is None:
        return None
    raw_precision = str(row.get("time_precision") or "day").strip().lower()
    precision: TimePrecision = "exact" if raw_precision == "exact" else "day"
    raw_time = row.get("event_time")
    event_time = str(raw_time).strip() if raw_time else None
    # day 精度不允许带时刻：带上了说明数据源混入，按 day 处理并清掉时刻
    if precision != "exact":
        event_time = None
    raw_importance = row.get("importance")
    try:
        importance = int(str(raw_importance)) if raw_importance not in (None, "") else 0
    except (TypeError, ValueError):
        importance = 0
    return EconomicEvent(
        event_key=str(row.get("event_key") or "").strip(),
        title=str(row.get("title_raw") or "").strip(),
        country=str(row.get("country") or "").strip(),
        importance=importance,
        event_date=event_date,
        time_precision=precision,
        event_time=event_time,
        timezone=str(row.get("timezone") or "America/New_York").strip(),
        source=str(row.get("source") or "jpm_2027").strip(),
    )


def economic_events_from_rows(rows: Iterable[dict[str, object]]) -> list[EconomicEvent]:
    """批量转换并丢弃无法解析的行。"""
    events: list[EconomicEvent] = []
    for row in rows:
        event = economic_event_from_row(row)
        if event is not None:
            events.append(event)
    return events


def _event_label(event: EconomicEvent) -> str:
    """破局条件里引用事件时的可读名：优先标题，其次 key。"""
    title = event.title.strip()
    return title if title else event.event_key


def attach_upcoming_events(
    *,
    break_signals: Sequence[BreakSignal],
    upcoming: Sequence[EconomicEvent],
    as_of: date_cls,
    within_days: int = DEFAULT_UPCOMING_DAYS,
) -> list[BreakSignal]:
    """把未来经济事件挂到破局条件上（返回新列表，不改入参）。

    规则（确定性、无 LLM）：
    - 只处理 ``source='indicator'`` 且 ``expected_at is None`` 的信号 —— 已有
      日历锚点（``expected_at`` 非空）或来源不是指标的不动；
    - 在 ``[as_of, as_of + within_days]`` 窗口内找 ``importance >= 4`` 的事件；
    - 匹配口径：信号 ``watch`` 文案含事件关键词（如「降息」→ ``US_FOMC``）；
      无关键词命中时**不挂**，宁缺毋滥（避免把不相关事件硬塞给破局条件）；
    - 挂上后只填 ``expected_at``（信号本身是「指标阈值」不变），
      事件名写进 ``threshold`` 尾注，便于前端展示「附近有 X 事件」。
    """
    if not break_signals:
        return []
    upper = as_of + timedelta(days=max(0, within_days))
    window = [
        e for e in upcoming
        if as_of <= e.event_date <= upper and e.importance >= WEEK_MIN_IMPORTANCE
    ]
    if not window:
        return list(break_signals)

    out: list[BreakSignal] = []
    for signal in break_signals:
        if signal.source != "indicator" or signal.expected_at is not None:
            out.append(signal)
            continue
        matched = _match_event(signal, window)
        if matched is None:
            out.append(signal)
            continue
        out.append(
            signal.model_copy(
                update={
                    "expected_at": matched.event_date,
                    "threshold": f"{signal.threshold}（{_event_label(matched)} 待公布）",
                }
            )
        )
    return out


#: 破局条件 watch 文案 → 事件 key 的关键词表（顺序即优先级）
_EVENT_KEYWORDS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("降息", "加息", "议息", "利率决议", "联邦基金"), "US_FOMC"),
    (("CPI", "通胀", "消费者物价"), "US_CPI"),
    (("非农", "就业", "失业率"), "US_NFP"),
    (("PCE", "核心物价"), "US_PCE"),
    (("GDP", "国内生产总值"), "US_GDP"),
)


def _match_event(signal: BreakSignal, window: Sequence[EconomicEvent]) -> EconomicEvent | None:
    """按 watch 文案关键词匹配窗口内最早的事件；没有关键词命中返回 None。"""
    text = f"{signal.watch} {signal.threshold}"
    for keywords, event_key in _EVENT_KEYWORDS:
        if not any(k in text for k in keywords):
            continue
        candidates = [e for e in window if e.event_key == event_key]
        if candidates:
            return min(candidates, key=lambda e: e.event_date)
    return None


def upcoming_this_week(
    as_of: date_cls,
    events: Sequence[EconomicEvent],
    *,
    days: int = 7,
    min_importance: int = WEEK_MIN_IMPORTANCE,
    limit: int = MAX_WEEK_EVENTS,
) -> list[EconomicEvent]:
    """本周（``[as_of, as_of + days]``）重要宏观事件，最多 ``limit`` 条。

    排序：重要性降序 → 日期升序 → event_key 升序（确定性，便于快照比对）。
    只返回 ``importance >= min_importance`` 的事件（默认 4，即重要及以上）。
    """
    if not events:
        return []
    upper = as_of + timedelta(days=max(0, days))
    picked = [
        e for e in events
        if as_of <= e.event_date <= upper and e.importance >= min_importance
    ]
    picked.sort(key=lambda e: (-e.importance, e.event_date, e.event_key))
    return picked[: max(0, limit)]
