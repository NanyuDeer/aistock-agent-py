"""市场溯源事实快照构建服务 — 冻结事实、来源与现象发现。

本模块只做事实冻结和确定性现象发现，不调用 LLM，不输出因果判断。
因果归因由后续 Task 4 的 review agent 在 JSON 契约约束下完成。

设计要点：
- ``collect_global_market_facts`` 从 ``market_tools`` 导入，使 mock 路径
  ``aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts``
  能拦截本模块内的本地引用。
- ``TavilyService`` 同理，mock 路径
  ``aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search`` 可拦截。
- ``build_market_trace_snapshot`` 不 import 任何 Agent 模块，不调用 LLM。
"""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Literal
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.config import settings
from aistock_agent.domain.attribution.market_move import build_market_move_profile
from aistock_agent.domain.attribution.phenomenon_discovery import discover_market_phenomenon
from aistock_agent.domain.briefing.morning_forecast_extractor import extract_morning_forecast
from aistock_agent.domain.event.event_store import (
    EventRecord,
    published_at_from_payload,
    published_at_from_value,
)
from aistock_agent.memory.facts import derive_quality
from aistock_agent.schemas.market_trace import (
    DataAvailability,
    MarketTraceSnapshot,
    SourceCollectionStatus,
    SourceRecord,
)
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.data.tavily import TavilyService
from aistock_agent.tools.market_tools import collect_global_market_facts

logger = structlog.get_logger()

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")


def annotate_source_quality(
    snapshot: MarketTraceSnapshot,
    *,
    fresh_hours: int | None = None,
    stale_hours: int | None = None,
) -> MarketTraceSnapshot:
    """C9：给快照内所有 ``SourceRecord`` 补 quality（确定性、零 LLM、幂等）。

    以 ``snapshot.captured_at`` 为 as_of（冻结快照即分析知识时刻）；阈值默认读
    config，可显式覆盖（测试/回放用）。返回同一实例，便于在 return 处链式调用。
    """
    fresh = settings.fact_quality_fresh_hours if fresh_hours is None else fresh_hours
    stale = settings.fact_quality_stale_hours if stale_hours is None else stale_hours
    for source in snapshot.sources.values():
        source.quality = derive_quality(
            source.source_level,
            captured_at=source.captured_at,
            as_of=snapshot.captured_at,
            fresh_hours=fresh,
            stale_hours=stale,
        )
    return snapshot


def _event_evidence_time_exclusion(
    source: SourceRecord,
    *,
    market_start: datetime,
    snapshot_captured_at: datetime,
) -> str | None:
    """事件证据的时间准入：只看**首次公开时间**（S13/F2 修正）。

    三条判定，按顺序：

    1. 缺 ``published_at`` → 排除。``occurred_at`` 在事件库分支来自 ``scrape_at``，
       那是抓取时间，用它顶替会把盘后消息说成盘中已知；
    2. ``published_at`` 晚于行情启动 → 排除（公开时间决定「市场是否已知」，
       与 ``occurred_at`` 无关：occurred_at 再早也救不回来）；
    3. ``captured_at`` 晚于快照时刻 → 排除（该数据没进入本次冻结快照）。

    注意第 3 条只与快照时刻比较：``captured_at`` 晚于行情启动但早于快照时刻是
    正常的（收盘后抓取当日盘中已公开的消息），不能因此排除。
    """
    if source.published_at is None:
        return (
            f"{source.source_id} 缺首次公开时间（published_at），"
            "无法判定行情启动前是否已知；已按保守口径排除"
        )
    if source.published_at > market_start:
        return (
            f"{source.source_id} 首次公开时间晚于行情启动"
            f"（{source.published_at.isoformat()}），不作为归因证据"
        )
    if source.captured_at > snapshot_captured_at:
        return f"{source.source_id} 抓取时间晚于快照，不可用"
    return None


def _other_evidence_time_exclusion(
    source: SourceRecord,
    *,
    market_start: datetime,
    snapshot_captured_at: datetime,
) -> str | None:
    """非事件证据（market_fact 等）沿用原有语义：``occurred_at`` 即业务时点。"""
    if source.occurred_at is None:
        return f"{source.source_id} 缺首次公开时间，无法判定是否为盘中已知；已按保守口径排除"
    if source.occurred_at > market_start:
        return (
            f"{source.source_id} 发生于行情启动之后（{source.occurred_at.isoformat()}），"
            "不作为归因证据"
        )
    if source.captured_at > snapshot_captured_at:
        return f"{source.source_id} 抓取时间晚于快照，不可用"
    return None


def filter_sources_by_time(
    sources: dict[str, SourceRecord],
    *,
    market_start: datetime,
    snapshot_captured_at: datetime,
) -> tuple[dict[str, SourceRecord], list[str]]:
    """只保留「行情启动前市场已知」且「快照前已抓到」的证据（S12/M5 → S13/F2）。

    为什么必须做：归因不能用盘后消息解释盘中走势。

    口径按证据类型分开：

    - ``event_evidence``：用 ``published_at``（首次公开时间）判断市场是否已知；
      缺 ``published_at`` 一律排除，不用 ``occurred_at``/``captured_at`` 顶替；
    - 其他（``market_fact`` 等）：维持原有语义——``occurred_at`` 是数据时点，
      拿它当「公开时间」会把 ``GLOBAL_*`` 等行情事实误剔。

    返回 ``(保留的 sources, 排除原因列表)``。排除原因会落到快照的
    ``time_exclusion_notes``（不是 ``missing_fields``——后者是字段名枚举）。
    """
    kept: dict[str, SourceRecord] = {}
    notes: list[str] = []
    for sid, src in sources.items():
        if src.kind == "event_evidence":
            reason = _event_evidence_time_exclusion(
                src, market_start=market_start, snapshot_captured_at=snapshot_captured_at
            )
        else:
            reason = _other_evidence_time_exclusion(
                src, market_start=market_start, snapshot_captured_at=snapshot_captured_at
            )
        if reason is not None:
            notes.append(reason)
            continue
        kept[sid] = src
    return kept, notes


def apply_event_time_admission(
    sources: dict[str, SourceRecord],
    *,
    market_start: datetime,
    snapshot_captured_at: datetime,
) -> tuple[list[str], list[str]]:
    """就地剔除不合格的 ``event_evidence``，返回 ``(被排除的 source_id, 原因)``。

    幂等：已经剔除过的证据不在 ``sources`` 里，再调一次不会重复产出原因。
    非事件证据（market_fact 等）不动。
    """
    event_sources = {sid: src for sid, src in sources.items() if src.kind == "event_evidence"}
    kept, notes = filter_sources_by_time(
        event_sources, market_start=market_start, snapshot_captured_at=snapshot_captured_at
    )
    excluded = [sid for sid in event_sources if sid not in kept]
    for sid in excluded:
        del sources[sid]
    return excluded, notes


def downgrade_fully_excluded_statuses(
    collection_status: dict[str, SourceCollectionStatus],
    emitted: Mapping[str, list[str]],
    excluded_ids: list[str],
    *,
    reason: str = "all_items_excluded_by_time",
    reasons: Mapping[str, str] | None = None,
) -> list[str]:
    """把「产出的证据全被时间准入排除」的来源状态从 available 降为 degraded。

    为什么必须做：``available`` 表示「有可用证据」。全被排除后仍报 available，
    会让上游以为这条链路正常，实际归因里一条新闻都没有。

    ``reasons`` 可按 status key 覆盖默认原因（如检索链路用
    ``published_at_precision_unverified`` 说明「为什么全被排除」）。

    返回被降级的 status key（供日志/测试）。
    """
    excluded = set(excluded_ids)
    downgraded: list[str] = []
    for key, ids in emitted.items():
        if not ids or not all(item in excluded for item in ids):
            continue
        status = collection_status.get(key)
        if status is None or status.state != "available":
            continue
        effective = (reasons or {}).get(key, reason)
        collection_status[key] = status.model_copy(
            update={"state": "degraded", "reason": effective}
        )
        downgraded.append(key)
    return downgraded


def record_search_time_admission_gap(
    excluded_ids: list[str], notes: list[str]
) -> list[str]:
    """把检索证据「因精度不可证被排除」记成一条可审计的原因（幂等）。

    检索结果照旧入 ``sources``（保留展示与人工核验），但它们的 ``published_at`` 一律
    为空 → 时间准入会全部排除。这里补一条汇总说明，避免只看到一条条
    「缺首次公开时间」而不知道是**系统性**的精度缺口。

    只看被排除的 id 前缀（``SEARCH_``），不依赖 ``sources``——调用时它们已被剔除。
    返回被排除的检索 source_id。
    """
    search_ids = sorted(sid for sid in excluded_ids if sid.startswith("SEARCH_"))
    if search_ids and not any(SEARCH_TIME_ADMISSION_REASON in note for note in notes):
        notes.append(
            f"检索证据的发布时间精度未经核验（{SEARCH_TIME_ADMISSION_REASON}）："
            f"共享服务无法区分绝对时间与相对时间换算，暂不纳入严格归因 —— "
            f"{', '.join(search_ids)}"
        )
    return search_ids


async def _fetch_direct_cls_news(
    report_date: str, *, snapshot_kind: str
) -> tuple[dict[str, object] | None, Exception | None, str]:
    """直采财联社：telegraph 优先，失败降级 latest。

    返回 ``(原始响应, 抓取异常, 来源标记)``。来源标记用于归一化区分 telegraph/latest
    的字段差异（latest 有 link，telegraph 用详情页兜底）。
    """
    telegraph_error: Exception | None = None
    try:
        telegraph_data = await node_api.get(
            f"/internal/news/telegraph?date={report_date}&limit=200"
        )
        if telegraph_data is not None:
            _log_telegraph_response(telegraph_data, report_date, snapshot_kind=snapshot_kind)
            return telegraph_data, None, "telegraph"
    except Exception as e:  # noqa: BLE001 — 直采失败降级 latest，不阻断快照
        logger.warning("cls_telegraph_fetch_failed", error_class=type(e).__name__)
        telegraph_error = e

    try:
        latest_data = await node_api.get("/internal/news/latest")
        logger.info("cls_telegraph_fallback_to_latest", report_date=report_date)
        return latest_data, None, "latest"
    except Exception as e:  # noqa: BLE001
        logger.warning("cls_news_fetch_failed", error_class=type(e).__name__)
        return None, telegraph_error or e, "latest"


class MarketTraceSnapshotUnavailable(Exception):  # noqa: N818
    """当日 A 股收盘事实快照不可用。

    Node 返回 None、status 非 complete 或 coverage 不完整时抛出。
    不产出部分快照，由上层返回降级文本。

    命名保留 brief 中定义的 ``MarketTraceSnapshotUnavailable``（不带 Error
    后缀），与 Node.js 侧 ``MarketSnapshotUnavailableError`` 对应但非同一类。
    """


# ============================================================================
# 辅助函数
# ============================================================================


def _parse_yyyymmdd(date_str: object) -> datetime | None:
    """将 YYYYMMDD 字符串解析为 UTC datetime。"""
    if not isinstance(date_str, str) or len(date_str) != 8:
        return None
    try:
        return datetime.strptime(date_str, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def _parse_datetime(value: object) -> datetime | None:
    """从多种字符串格式解析 datetime，无时区时假设 UTC。"""
    if not isinstance(value, str) or not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


def _parse_news_datetime(value: object) -> datetime | None:
    """解析财联社/新闻时间字段。

    与 :func:`_parse_datetime` 的区别（为什么不能复用）：
    财联社 telegraph 的 ``time`` 是**上海无时区**格式 ``"2026-08-05 14:30:00"``，
    若按 UTC 解析会比真实 UTC 晚 8 小时，导致 ``occurred_at > captured_at``
    被误判为未来数据而全部跳过（晚报 cls_news 失效根因之一）。

    - unix 秒（telegraph 的 ``timestamp`` 字段）→ UTC datetime
    - ISO 字符串：带时区直接解析；无时区按 Asia/Shanghai（UTC+8）解析
    """
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC)
        except (ValueError, OverflowError, OSError):
            return None
    if not isinstance(value, str) or not value:
        return None
    try:
        cleaned = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        # 财联社 time 为上海时钟；假设 UTC+8
        dt = dt.replace(tzinfo=timezone(timedelta(hours=8)))
    return dt


def _market_start_time(
    trade_date: datetime | None,
    snapshot_captured_at: datetime,
) -> datetime:
    """行情启动时点的保守上限：当日收盘（15:00 Asia/Shanghai）对应的 UTC。

    设计口径（S12/M5）：行情启动时点应取「当日首个 15 分钟累计跌幅超阈值」的
    分钟线时点；但 ``MarketTraceSnapshot`` 只冻结收盘事实、没有分钟级序列，
    因此按设计规定的退化口径取「当日收盘」——判据是「首次公开时间晚于收盘
    才算盘后消息」。**这不是真实的行情启动时刻**，只是可用信息下的保守上限；
    拿不到可靠交易日时退化为 ``snapshot_captured_at``。
    """
    if trade_date is None:
        return snapshot_captured_at
    day = trade_date.date()
    close_local = datetime(day.year, day.month, day.day, 15, 0, tzinfo=_SHANGHAI_TZ)
    return close_local.astimezone(UTC)


def _safe_str(value: object, default: str = "") -> str:
    """安全转换为 str。"""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    return str(value)


def _safe_optional_str(value: object) -> str | None:
    """安全转换为 ``str | None``。

    配合 mypy 类型收窄：直接 ``item.get("url") if isinstance(item.get("url"), str) else None``
    会让 mypy 推断为 ``object | None``（因为两次 ``get`` 调用结果分别判定），
    通过本函数一次性收窄，避免 ``type: ignore``。
    """
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _has_numeric_fields(record: dict[str, object], fields: tuple[str, ...]) -> bool:
    """仅当一组聚合事实的关键数值全部真实存在时返回 True。"""
    return all(
        isinstance(record.get(field), int | float) and not isinstance(record.get(field), bool)
        for field in fields
    )


def _has_any_numeric_field(record: dict[str, object], fields: tuple[str, ...]) -> bool:
    """至少一个关键字段包含真实数值时返回 True。"""
    return any(
        isinstance(record.get(field), int | float) and not isinstance(record.get(field), bool)
        for field in fields
    )


def _sector_item_count(record: dict[str, object], field: str) -> int:
    items = record.get(field)
    if not isinstance(items, list):
        return 0
    return sum(isinstance(item, dict) and bool(item) for item in items)


def _append_missing(missing_fields: list[str], field: str) -> None:
    if field not in missing_fields:
        missing_fields.append(field)


def _log_telegraph_response(
    telegraph_data: object, report_date: str, *, snapshot_kind: str
) -> None:
    """记录 telegraph 接口返回的条目数，便于定位 cls_news 缺失根因。

    telegraph 接口返回 ``{date, items, total, degraded}``（app-api 侧），
    也可能返回 ``{code, data}`` 包装（node_api 透传）。兼容两种结构。
    """
    if not isinstance(telegraph_data, dict):
        logger.info(
            "cls_telegraph_response",
            snapshot_kind=snapshot_kind,
            report_date=report_date,
            item_count=0,
            raw_type=type(telegraph_data).__name__,
        )
        return
    items = telegraph_data.get("items")
    if not isinstance(items, list) and isinstance(telegraph_data.get("data"), dict):
        items = telegraph_data["data"].get("items")
    item_count = len(items) if isinstance(items, list) else 0
    logger.info(
        "cls_telegraph_response",
        snapshot_kind=snapshot_kind,
        report_date=report_date,
        item_count=item_count,
        total=telegraph_data.get("total") if isinstance(telegraph_data, dict) else None,
        degraded=telegraph_data.get("degraded") if isinstance(telegraph_data, dict) else None,
    )


def _quick_availability(close_data: dict[str, object]) -> dict[str, DataAvailability]:
    """Parse Node quick availability without trusting malformed metadata."""
    raw_availability = close_data.get("quick_data_availability")
    if not isinstance(raw_availability, dict):
        return {}

    availability: dict[str, DataAvailability] = {}
    for field, raw_value in raw_availability.items():
        if not isinstance(field, str) or not isinstance(raw_value, dict):
            continue
        try:
            value = dict(raw_value)
            if "reason" in value:
                value["reason"] = _safe_availability_reason(value.get("reason"))
            availability[field] = DataAvailability.model_validate(value)
        except ValueError:
            availability[field] = DataAvailability(
                state="unavailable", reason="invalid_availability_metadata"
            )
    return availability


_SAFE_AVAILABILITY_REASONS = {
    "prior_day_amount_unavailable",
    "limit_pool_unavailable",
    "moneyflow_ths_unavailable",
    "provider_empty",
    "availability_not_declared",
    "invalid_availability_metadata",
}


def _safe_availability_reason(value: object) -> str:
    if isinstance(value, str) and value in _SAFE_AVAILABILITY_REASONS:
        return value
    return "provider_reported_unavailable"


def _fact_is_usable(availability: DataAvailability | None) -> bool:
    return availability is None or availability.state in {"available", "partial"}


def _availability_allows_fact(availability: DataAvailability | None, is_quick: bool) -> bool:
    if is_quick:
        return availability is not None and _fact_is_usable(availability)
    return _fact_is_usable(availability)


def _finalize_fact_availability(
    data_availability: dict[str, DataAvailability],
    field: str,
    usable: bool,
    missing_fields: list[str],
    missing_field: str,
) -> None:
    if usable:
        data_availability.setdefault(field, DataAvailability(state="available"))
        return
    if data_availability.get(field) is None or data_availability[field].state != "unavailable":
        data_availability[field] = DataAvailability(
            state="unavailable", reason="aggregate_fact_invalid_or_missing"
        )
    _append_missing(missing_fields, missing_field)


def _normalize_date_yyyymmdd(value: object) -> str | None:
    """把 YYYYMMDD 或 YYYY-MM-DD 字符串规范化为 ``YYYY-MM-DD``，无效时返回 None。

    Node 端 ``trade_date`` 可能是 ``20260719`` 或 ``2026-07-19``；
    本函数统一为 ``YYYY-MM-DD`` 形式，便于与 ``report_date`` 比较。
    """
    if not isinstance(value, str):
        return None
    s = value.strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
    if (
        len(s) == 10
        and s[0:4].isdigit()
        and s[4] == "-"
        and s[5:7].isdigit()
        and s[7] == "-"
        and s[8:10].isdigit()
    ):
        return s
    return None


_TUSHARE_INDEX_CODE_RE = re.compile(r"^(\d{6})\.(SH|SZ)$", re.IGNORECASE)
_TENCENT_INDEX_CODE_RE = re.compile(r"^(sh|sz)(\d{6})$", re.IGNORECASE)


def _parse_index_ts_code(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    if match := _TUSHARE_INDEX_CODE_RE.fullmatch(value):
        code, exchange = match.groups()
        return code, exchange.upper()
    if match := _TENCENT_INDEX_CODE_RE.fullmatch(value):
        exchange, code = match.groups()
        return code, exchange.upper()
    return None


def normalize_a_share(close_data: dict[str, object]) -> dict[str, object]:
    """复制并规范化 Node A 股快照，不修改调用方持有的原始对象。"""
    normalized = dict(close_data)
    normalized_indexes: dict[str, dict[str, object]] = {}
    raw_indexes = close_data.get("indexes")
    if isinstance(raw_indexes, list):
        for raw_index in raw_indexes:
            if not isinstance(raw_index, dict):
                continue
            ts_code = raw_index.get("ts_code")
            parsed_code = _parse_index_ts_code(ts_code)
            if parsed_code is None:
                continue
            code, exchange = parsed_code
            normalized_index = dict(raw_index)
            normalized_index["ts_code"] = f"{code}.{exchange}"
            normalized_index["change_pct"] = normalized_index.pop(
                "pct_chg", normalized_index.get("change_pct")
            )
            normalized_index["source_id"] = f"INDEX_{code}_{exchange}"
            normalized_indexes[f"{exchange}{code}"] = normalized_index
    normalized["indexes"] = normalized_indexes
    return normalized


# ============================================================================
# 快照构建
# ============================================================================


# ============================================================================
# 归一化辅助函数（从 build_market_trace_snapshot 内联逻辑提取，
# 供 build_market_trace_snapshot 和 build_quick_snapshot 共用）
# ============================================================================


def _normalize_index_facts(
    normalized_a_share: dict[str, object],
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    trade_date_dt: datetime,
    captured_at: datetime,
) -> None:
    """A 股指数事实 → SourceRecord"""
    indexes_map = normalized_a_share.get("indexes")
    if isinstance(indexes_map, dict):
        for idx in indexes_map.values():
            if not isinstance(idx, dict):
                continue
            ts_code = _safe_str(idx.get("ts_code"))
            if not ts_code:
                continue
            source_id = f"INDEX_{ts_code.replace('.', '_')}"
            sources[source_id] = SourceRecord(
                source_id=source_id,
                kind="market_fact",
                provider=_safe_str(idx.get("source"), "tushare:index_daily"),
                title=_safe_str(idx.get("name"), ts_code),
                content=(
                    f"trade_date={idx.get('trade_date')}, "
                    f"close={idx.get('close')}, "
                    f"change_pct={idx.get('change_pct')}, "
                    f"amount={idx.get('amount')}"
                ),
                url=None,
                occurred_at=trade_date_dt,
                captured_at=captured_at,
                source_level="market_data",
            )


def _normalize_aggregate_facts(
    normalized_a_share: dict[str, object],
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    trade_date_dt: datetime,
    captured_at: datetime,
    data_availability: dict[str, DataAvailability],
    *,
    is_quick: bool,
) -> None:
    """A 股聚合事实（广度/成交额/涨跌停/主力资金/板块）→ SourceRecord"""
    # 市场广度
    breadth_dict = normalized_a_share.get("breadth")
    breadth_availability = data_availability.get("breadth")
    breadth_fields = (
        "total_count",
        "advance_count",
        "decline_count",
        "flat_count",
        "advance_ratio",
    )
    valid_breadth = (
        _availability_allows_fact(breadth_availability, is_quick)
        and isinstance(breadth_dict, dict)
        and _has_numeric_fields(breadth_dict, breadth_fields)
        and all(
            math.isfinite(float(breadth_dict[field]))
            and float(breadth_dict[field]).is_integer()
            and float(breadth_dict[field]) >= 0
            for field in ("total_count", "advance_count", "decline_count", "flat_count")
        )
        and float(breadth_dict["total_count"]) > 0
        and float(breadth_dict["advance_count"]) <= float(breadth_dict["total_count"])
        and float(breadth_dict["decline_count"]) <= float(breadth_dict["total_count"])
        and float(breadth_dict["flat_count"]) <= float(breadth_dict["total_count"])
        and math.isfinite(float(breadth_dict["advance_ratio"]))
        and 0 <= float(breadth_dict["advance_ratio"]) <= 1
        and float(breadth_dict["advance_count"])
        + float(breadth_dict["decline_count"])
        + float(breadth_dict["flat_count"])
        == float(breadth_dict["total_count"])
        and math.isclose(
            float(breadth_dict["advance_ratio"]),
            float(breadth_dict["advance_count"]) / float(breadth_dict["total_count"]),
            rel_tol=1e-6,
            abs_tol=1e-6,
        )
    )
    if valid_breadth and isinstance(breadth_dict, dict):
        sources["BREADTH_ALL"] = SourceRecord(
            source_id="BREADTH_ALL",
            kind="market_fact",
            provider=_safe_str(breadth_dict.get("source"), "tushare:daily"),
            title="全市场涨跌家数",
            content=(
                f"total={breadth_dict.get('total_count')}, "
                f"advance={breadth_dict.get('advance_count')}, "
                f"decline={breadth_dict.get('decline_count')}, "
                f"flat={breadth_dict.get('flat_count')}, "
                f"advance_ratio={breadth_dict.get('advance_ratio')}"
            ),
            url=None,
            occurred_at=trade_date_dt,
            captured_at=captured_at,
            source_level="market_data",
        )
    _finalize_fact_availability(
        data_availability,
        "breadth",
        valid_breadth,
        missing_fields,
        "a_share.breadth",
    )

    # 成交额
    turnover_dict = normalized_a_share.get("turnover")
    turnover_availability = data_availability.get("turnover")
    turnover_fields = (
        set(turnover_availability.available_fields)
        if turnover_availability is not None and turnover_availability.state == "partial"
        else {"amount_yuan", "previous_amount_yuan", "change_pct"}
    )
    valid_turnover = (
        _availability_allows_fact(turnover_availability, is_quick)
        and isinstance(turnover_dict, dict)
        and any(
            field in turnover_fields and _has_numeric_fields(turnover_dict, (field,))
            for field in ("amount_yuan", "previous_amount_yuan", "change_pct")
        )
    )
    if valid_turnover and isinstance(turnover_dict, dict):
        turnover_content = ", ".join(
            f"{field}={turnover_dict.get(field)}"
            for field in ("amount_yuan", "previous_amount_yuan", "change_pct")
            if field in turnover_fields and _has_numeric_fields(turnover_dict, (field,))
        )
        sources["TURNOVER_ALL"] = SourceRecord(
            source_id="TURNOVER_ALL",
            kind="market_fact",
            provider=_safe_str(turnover_dict.get("source"), "tushare:daily"),
            title="全市场成交额",
            content=turnover_content,
            url=None,
            occurred_at=trade_date_dt,
            captured_at=captured_at,
            source_level="market_data",
        )
    _finalize_fact_availability(
        data_availability,
        "turnover",
        valid_turnover,
        missing_fields,
        "a_share.turnover",
    )

    # 涨跌停与连板
    limits_dict = normalized_a_share.get("limits")
    limits_availability = data_availability.get("limits")
    limit_fields = (
        set(limits_availability.available_fields)
        if limits_availability is not None and limits_availability.state == "partial"
        else {"up_count", "down_count", "broken_count", "highest_board"}
    )
    valid_limits = (
        _availability_allows_fact(limits_availability, is_quick)
        and isinstance(limits_dict, dict)
        and any(
            field in limit_fields and _has_numeric_fields(limits_dict, (field,))
            for field in ("up_count", "down_count", "broken_count", "highest_board")
        )
    )
    if valid_limits and isinstance(limits_dict, dict):
        limit_content = ", ".join(
            f"{field}={limits_dict.get(field)}"
            for field in ("up_count", "down_count", "broken_count", "highest_board")
            if field in limit_fields and _has_numeric_fields(limits_dict, (field,))
        )
        if limits_availability is not None and limits_availability.approximate:
            limit_content += ", approximate=true"
        sources["LIMITS_ALL"] = SourceRecord(
            source_id="LIMITS_ALL",
            kind="market_fact",
            provider="tushare:limit_list_ths",
            title="涨跌停与连板统计",
            content=limit_content,
            url=None,
            occurred_at=trade_date_dt,
            captured_at=captured_at,
            source_level="market_data",
        )
    _finalize_fact_availability(
        data_availability,
        "limits",
        valid_limits,
        missing_fields,
        "a_share.limits",
    )

    # 主力资金
    main_force_dict = normalized_a_share.get("main_force")
    main_force_availability = data_availability.get("main_force")
    valid_main_force = (
        _availability_allows_fact(main_force_availability, is_quick)
        and isinstance(main_force_dict, dict)
        and (
            main_force_availability is None
            or main_force_availability.state != "partial"
            or "large_and_extra_large_net_yuan" in main_force_availability.available_fields
        )
        and _has_numeric_fields(
            main_force_dict,
            ("large_and_extra_large_net_yuan",),
        )
    )
    if not valid_main_force:
        # 诊断日志：定位 main_force 缺失的具体原因（quick 快照下 Tushare 数据未就绪属预期）
        logger.info(
            "main_force_invalid",
            is_quick=is_quick,
            availability_state=main_force_availability.state if main_force_availability else None,
            availability_reason=main_force_availability.reason if main_force_availability else None,
            has_dict=isinstance(main_force_dict, dict),
            value=main_force_dict.get("large_and_extra_large_net_yuan")
            if isinstance(main_force_dict, dict)
            else None,
        )
    if valid_main_force and isinstance(main_force_dict, dict):
        sources["MAIN_FORCE_ALL"] = SourceRecord(
            source_id="MAIN_FORCE_ALL",
            kind="market_fact",
            provider=_safe_str(main_force_dict.get("source"), "tushare:moneyflow_ths"),
            title="大单加特大单净额",
            content=(
                f"large_and_extra_large_net_yuan="
                f"{main_force_dict.get('large_and_extra_large_net_yuan')}"
            ),
            url=None,
            occurred_at=trade_date_dt,
            captured_at=captured_at,
            source_level="market_data",
        )
    _finalize_fact_availability(
        data_availability,
        "main_force",
        valid_main_force,
        missing_fields,
        "a_share.main_force.large_and_extra_large_net_yuan",
    )

    # 板块
    sectors_dict = normalized_a_share.get("sectors")
    sector_fields = ("top_gainers", "top_losers", "top_inflows", "top_outflows")
    sectors_availability = data_availability.get("sectors")
    usable_sector_fields = (
        set(sectors_availability.available_fields)
        if sectors_availability is not None and sectors_availability.state == "partial"
        else set(sector_fields)
    )
    valid_sectors = (
        _availability_allows_fact(sectors_availability, is_quick)
        and isinstance(sectors_dict, dict)
        and any(
            field in usable_sector_fields and _sector_item_count(sectors_dict, field) > 0
            for field in sector_fields
        )
    )
    if valid_sectors and isinstance(sectors_dict, dict):
        sector_content = ", ".join(
            f"{field}_count={_sector_item_count(sectors_dict, field)}"
            for field in sector_fields
            if field in usable_sector_fields
        )
        sources["SECTORS_ALL"] = SourceRecord(
            source_id="SECTORS_ALL",
            kind="market_fact",
            provider="tushare:moneyflow_cnt_ths",
            title="概念板块涨跌与资金流排序",
            content=sector_content,
            url=None,
            occurred_at=trade_date_dt,
            captured_at=captured_at,
            source_level="market_data",
        )
    _finalize_fact_availability(
        data_availability,
        "sectors",
        valid_sectors,
        missing_fields,
        "a_share.sectors",
    )


def _normalize_global_facts(
    global_facts: list[dict[str, object]],
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    captured_at: datetime,
    fetch_error: Exception | None = None,
) -> SourceCollectionStatus:
    """境外行情事实 → SourceRecord"""
    global_counter = 0
    for fact in global_facts:
        if not isinstance(fact, dict):
            continue
        global_counter += 1
        source_id = f"GLOBAL_{global_counter:03d}"
        occurred_at = _parse_datetime(fact.get("observed_at"))
        sources[source_id] = SourceRecord(
            source_id=source_id,
            kind="market_fact",
            provider="tencent:quote",
            title=_safe_str(fact.get("name"), _safe_str(fact.get("ticker"))),
            content=(
                f"ticker={fact.get('ticker')}, "
                f"price={fact.get('price')}, "
                f"change_pct={fact.get('change_pct')}, "
                f"observed_at={fact.get('observed_at')}"
            ),
            url=None,
            occurred_at=occurred_at,
            captured_at=captured_at,
            source_level="market_data",
        )
    if fetch_error is not None:
        _append_missing(missing_fields, "global_markets")
        return SourceCollectionStatus(
            state="unavailable",
            provider="tencent:quote",
            reason=type(fetch_error).__name__,
        )
    if global_counter == 0:
        _append_missing(missing_fields, "global_markets")
        return SourceCollectionStatus(
            state="empty",
            provider="tencent:quote",
            reason="provider_returned_no_items",
        )
    return SourceCollectionStatus(
        state="available", provider="tencent:quote", item_count=global_counter
    )


# ---- 来源级「首次公开时间」适配（S13/F2 收口）----
# 通用严格键清单（event_store.FIRST_PUBLISHED_AT_KEYS）保持不变；这里处理的是
# **本来源自己的字段语义**：适配器知道财联社的哪个字段就是快讯发布时间。

_CLS_PROVIDER_HINTS: tuple[str, ...] = ("cls", "财联社", "cailianpress")

# 财联社快讯发布时间的字段（按可信度排序）：
# - ``timestamp``：app-api ``ClsTelegraphItem.timestamp``（原始 ctime 的 unix 秒）；
# - ``time``：app-api ``ClsTelegraphItem.time`` / ``ClsStockNewsItem.time``
#   （``formatToChinaTime`` → ``YYYY-MM-DD HH:mm:ss``，上海时区）；
# - ``ctime``：财联社原始条目的发布秒（上面两个字段都由它派生）。
_CLS_PUBLISH_TIME_VALUE_KEYS: tuple[str, ...] = ("timestamp", "time", "ctime")

# 检索类证据的准入原因（机器可读，落到 SourceCollectionStatus.reason 与快照缺口）。
# 为什么整条检索链路都暂不纳入严格归因：共享服务只给一个 ``published_at``，不区分
# 「页面写明的绝对时间」「只有日期被补成 23:59:59」「相对时间按调用时刻换算」三种
# 来源——下层无法证明它是首次公开时刻，宁缺不猜。检索能力本身保留（结果照样入
# sources 供展示/后续人工核验），只是不参与「行情启动前是否已知」的判定。
SEARCH_TIME_ADMISSION_REASON = "published_at_precision_unverified"
# 已知的共享服务精度瑕疵（写在这里供接缝评审参考，本轮不修共享服务）：
# - anysearch 只知道到天时补成 23:59:59（见 search_providers._parse_anysearch_published_at）；
# - 相对时间（N days ago）按调用时刻换算成具体时间。


def _is_cls_provider(provider: str) -> bool:
    """判断 provider 是否财联社（事件库里的 source 可能是 cls / 财联社 / cailianpress）。"""
    lowered = provider.strip().lower()
    return any(hint in lowered for hint in _CLS_PROVIDER_HINTS)


def _cls_published_at(item: object) -> datetime | None:
    """财联社快讯的首次公开时间（来源自带、必须带时分）。

    ``item`` 可以是 telegraph/latest 的条目，也可以是事件库 payload（同为原始条目）。
    取不到带时分的时间就返回 None —— 日粒度不足以证明「盘中已知」。
    """
    if not isinstance(item, Mapping):
        return None
    for key in _CLS_PUBLISH_TIME_VALUE_KEYS:
        published = published_at_from_value(item.get(key))
        if published is not None:
            return published
    return None


def _event_store_published_at(event: Mapping[str, object]) -> datetime | None:
    """事件库事件的首次公开时间。

    先走通用严格键（``published_at`` / ``publish_time`` / ``public_date``）；
    不是严格键时，**只有财联社来源**才认它自己的 ``timestamp`` / ``time`` / ``ctime``
    ——那是该来源的快讯发布时间，不是通用键白名单的扩张。
    """
    payload = event.get("payload")
    published = published_at_from_payload(payload)
    if published is not None:
        return published
    if _is_cls_provider(str(event.get("source") or "")):
        return _cls_published_at(payload)
    return None


def _search_published_at(item: Mapping[str, object], provider: str) -> datetime | None:
    """检索结果的首次公开时间 —— **当前一律不认**，返回 None。

    原因（2026-12-09 收口）：共享搜索服务只把 provider 的时间归一到 ``published_at``
    一个字段，没有精度/语义标记，无法区分下面三种来源：

    - 结果页面写明的绝对时间（可当首次公开时刻）；
    - 只有日期、被共享服务补成 ``23:59:59`` 的日粒度值（不是真实时刻）；
    - 相对时间（``N days ago``）按**调用时刻**换算出来的估算值（不是发布时刻）。

    其中后两种一旦被当成首次公开时间，就会把盘后稿件说成盘中已知。因此在共享服务
    补上 ``published_at_precision``（exact/day/estimated）之前，检索证据一律不进严格
    归因；检索本身照旧执行、结果照旧入 ``sources``（保留可展示与人工核验能力），
    准入原因记进 :data:`SEARCH_TIME_ADMISSION_REASON`。

    参考（历史判断，不再使用）：tavily 的 ``published_date`` 官方语义是「发布/最后
    更新的最佳估计」，可能给的是更新时间；doubao 无该字段。
    """
    del item, provider  # 语义与精度都不可证，参数保留以固定调用契约
    return None


def _event_evidence_source(
    *,
    source_id: str,
    provider: str,
    title: str,
    content: str,
    url: str | None,
    occurred_at: datetime | None,
    captured_at: datetime,
    source_level: Literal["primary", "reporting", "market_data"],
    origin: Literal["domestic", "peripheral"],
    published_at: datetime | None = None,
) -> SourceRecord:
    """event_evidence 的 SourceRecord 共享构造器：origin 必填（漏传即 mypy 报错）。

    ``published_at`` 只承载**来源自带的首次公开时间**（S13/F2）；拿不到就是 None，
    不拿 ``captured_at`` 顶替——顶替会让盘后消息看起来盘前就已知。
    """
    return SourceRecord(
        source_id=source_id,
        kind="event_evidence",
        provider=provider,
        title=title,
        content=content,
        url=url,
        occurred_at=occurred_at,
        captured_at=captured_at,
        published_at=published_at,
        source_level=source_level,
        origin=origin,
    )


def _normalize_news_facts(
    news_data: dict[str, object] | None,
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    captured_at: datetime,
    fetch_error: Exception | None = None,
    source_kind: str = "latest",
    emitted: list[str] | None = None,
) -> SourceCollectionStatus:
    """财联社快讯 → SourceRecord（event_evidence）

    支持两种数据结构（由 ``source_kind`` 标记，归一化时统一处理）：
    - ``telegraph``: ``{items: [{id, title, content, time, timestamp}]}``（无 link 字段）
    - ``latest``: ``{items: [{id, link, title, time, content}]}``（有 link 字段）

    occurred_at 统一用 ``time`` 字段解析；URL 优先取 ``link``（latest 流），
    兼容旧 ``url`` 字段；telegraph 流无 URL 字段时为 None。

    S13/F2 起额外写 ``published_at``：财联社的 ``timestamp``（原始 ctime 的 unix 秒）
    或 ``time``（``YYYY-MM-DD HH:mm:ss``）就是该快讯的发布时间，由
    :func:`_cls_published_at` 取值；只有日粒度时保持 None（进不了严格归因）。
    ``emitted`` 记录本次产出的 source_id，供调用方在时间准入后修正来源状态。
    """
    news_items: list[dict[str, object]] = []
    if isinstance(news_data, dict):
        raw_items = news_data.get("items", news_data.get("news", []))
        if isinstance(raw_items, list):
            news_items = [item for item in raw_items if isinstance(item, dict)]

    news_counter = 0
    causal_ready_count = 0
    skipped_future = 0  # occurred_at > captured_at（未来数据）
    skipped_no_time = 0  # occurred_at 解析失败
    for item in news_items:
        # 时间：telegraph 优先用 timestamp（unix 秒）；否则 time（上海无时区，按 UTC+8 解析）
        raw_ts = item.get("timestamp")
        occurred_at = _parse_news_datetime(raw_ts) if raw_ts is not None else None
        if occurred_at is None:
            occurred_at = _parse_news_datetime(item.get("time", item.get("ctime", "")))
        if occurred_at is not None and occurred_at > captured_at:
            skipped_future += 1
            continue
        if occurred_at is None:
            skipped_no_time += 1
            continue
        # URL：latest 用 link 字段，telegraph 无 URL；同时兼容旧 url 字段。
        # telegraph 无 URL 时用财联社详情页兜底，保证可溯源（否则被判 invalid_for_causality）。
        url = _safe_optional_str(item.get("link")) or _safe_optional_str(item.get("url"))
        if not url:
            item_id = item.get("id")
            if isinstance(item_id, str | int) and str(item_id).strip().isdigit():
                url = f"https://www.cls.cn/detail/{item_id}"
        news_counter += 1
        source_id = f"NEWS_{news_counter:03d}"
        sources[source_id] = _event_evidence_source(
            source_id=source_id,
            provider="cls",
            title=_safe_str(item.get("title"), "无标题"),
            content=_safe_str(item.get("brief", item.get("content", "")))[:500],
            url=url,
            occurred_at=occurred_at,
            captured_at=captured_at,
            published_at=_cls_published_at(item),
            source_level="reporting",
            origin="domestic",
        )
        if emitted is not None:
            emitted.append(source_id)
        if url:
            causal_ready_count += 1
    if fetch_error is not None:
        _append_missing(missing_fields, "cls_news")
        logger.warning(
            "cls_news_missing_fetch_error",
            source_kind=source_kind,
            raw_item_count=len(news_items),
            error_class=type(fetch_error).__name__,
        )
        return SourceCollectionStatus(
            state="unavailable",
            provider="cls",
            reason=type(fetch_error).__name__,
        )
    if not news_items:
        _append_missing(missing_fields, "cls_news")
        logger.warning(
            "cls_news_missing_empty",
            source_kind=source_kind,
            raw_item_count=0,
        )
        return SourceCollectionStatus(
            state="empty", provider="cls", reason="provider_returned_no_items"
        )
    if causal_ready_count == 0:
        _append_missing(missing_fields, "cls_news")
        logger.warning(
            "cls_news_missing_invalid_for_causality",
            source_kind=source_kind,
            raw_item_count=len(news_items),
            kept_count=news_counter,
            skipped_future=skipped_future,
            skipped_no_time=skipped_no_time,
            causal_ready_count=0,
        )
        return SourceCollectionStatus(
            state="invalid_for_causality",
            provider="cls",
            item_count=len(news_items),
            # 状态原因要说清是「缺时间」还是「缺 URL」：前者意味着严格 PIT 下
            # 这条链路整体不可用，后者只是可溯源性问题。
            reason=(
                "items_missing_publish_time"
                if news_counter == 0 and skipped_no_time
                else "items_missing_url_or_occurred_at"
            ),
        )
    logger.info(
        "cls_news_available",
        source_kind=source_kind,
        raw_item_count=len(news_items),
        kept_count=news_counter,
        skipped_future=skipped_future,
        skipped_no_time=skipped_no_time,
        causal_ready_count=causal_ready_count,
    )
    return SourceCollectionStatus(state="available", provider="cls", item_count=news_counter)


def _map_event_store_source_level(level: str) -> Literal["primary", "reporting"]:
    """事件库 source_level（A/B/C/D）→ review SourceRecord 档位。

    事件库 A 级（官方/一手来源）→ primary；B/C/D → reporting。
    review 的 ``SourceRecord.source_level`` 是
    ``Literal[primary/reporting/market_data]``，与事件库 A/B/C/D 不是同一套
    枚举——简报 Step 3 的"原样透传 source_level"在 Pydantic Literal 校验下
    不可行（Task 7 记录偏差）。
    """
    return "primary" if level == "A" else "reporting"


def _normalize_event_store_facts(
    events: list[EventRecord],
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    captured_at: datetime,
    emitted: list[str] | None = None,
) -> SourceCollectionStatus:
    """统一事件库 → SourceRecord（event_evidence）

    大盘溯源证据源优先读事件库（统一事件抓取中台，2026-08-12）：事件库有
    当日数据时直接用事件库做 news_facts（读库优先），缺库才走原
    telegraph/latest 直采。

    字段映射（简报 Step 3）：source_id=EVENT_{event_id[:19]}（日期+hash 前 8 位，
    可读且可追溯；不用序号——评审 Minor 1，事件库 event_id 可溯源）、
    kind=event_evidence、provider=source、title、content=summary[:500]（空则
    title）、url、occurred_at=scrape_at（解析失败兜底 captured_at）、
    source_level 映射。

    S13/F2 起时间三分离：

    - ``occurred_at`` = 事件时间（沿用 scrape_at，仅作展示/排序）；
    - ``published_at`` = 首次公开时间：通用严格键优先，财联社来源再认它自己的
      ``timestamp``/``time``/``ctime``；都没有就是 None（进不了严格归因）；
    - ``captured_at`` = 该事件被系统获得的时间（真实 ``scrape_at``），用于
      「是否在本次冻结截止前拿到」的判定，不再用快照时刻顶替。
    """
    if not events:
        _append_missing(missing_fields, "cls_news")
        logger.warning("event_store_missing_empty", item_count=0)
        return SourceCollectionStatus(
            state="empty", provider="event_store", reason="provider_returned_no_items"
        )
    event_counter = 0
    causal_ready_count = 0
    for ev in events:
        event_counter += 1
        # event_id 形如 "{score_date}-{content_hash[:16]}"（event_store.normalize_event）；
        # [:8] 只含日期段（"2026-07-"）同日全碰撞会互相覆盖，[:19] 保留日期 + hash 前 8 位，
        # 兼顾可读与可追溯且唯一（Task 7 Fix Round Minor 1 偏差，见报告）。
        source_id = f"EVENT_{ev['event_id'][:19]}"
        summary = ev["summary"]
        url = _safe_optional_str(ev["url"])
        occurred_at = _parse_news_datetime(ev["scrape_at"])
        if occurred_at is None:
            occurred_at = captured_at
        sources[source_id] = _event_evidence_source(
            source_id=source_id,
            provider=_safe_str(ev["source"], "event_store"),
            title=_safe_str(ev["title"], "无标题"),
            content=summary[:500] if summary else _safe_str(ev["title"], "无标题"),
            url=url,
            occurred_at=occurred_at,
            # 真实 scrape_at：这条证据是什么时候被系统拿到的（不是快照时刻）
            captured_at=occurred_at,
            source_level=_map_event_store_source_level(ev["source_level"]),
            origin=(
                "peripheral" if ev.get("event_origin") == "peripheral" else "domestic"
            ),
            # S13/F2：首次公开时间；严格键优先，财联社来源认它自己的时间字段。
            published_at=_event_store_published_at(ev),
        )
        if emitted is not None:
            emitted.append(source_id)
        if url:
            causal_ready_count += 1
    if causal_ready_count == 0:
        # 事件非空但全部无 URL：与 _normalize_news_facts 语义对齐（评审 Important 1）。
        # 事件库 occurred_at 必兜底 captured_at（非 None），故仅 URL 决定因果就绪。
        # 防御性补强：正常数据事件库事件均有 URL（cls 无 URL 时 normalize 已兜底详情页），
        # 该分支当前实际不可达，但状态语义必须与直采路径一致，避免误报 available。
        _append_missing(missing_fields, "cls_news")
        logger.warning(
            "event_store_missing_invalid_for_causality",
            item_count=event_counter,
            causal_ready_count=0,
        )
        return SourceCollectionStatus(
            state="invalid_for_causality",
            provider="event_store",
            item_count=event_counter,
            reason="items_missing_url",
        )
    logger.info(
        "review_event_store_used",
        item_count=event_counter,
        causal_ready_count=causal_ready_count,
    )
    return SourceCollectionStatus(
        state="available", provider="event_store", item_count=event_counter
    )


def _normalize_search_facts(
    tavily_result_1: dict[str, object],
    tavily_result_2: dict[str, object],
    sources: dict[str, SourceRecord],
    missing_fields: list[str],
    captured_at: datetime,
    fetch_errors: tuple[Exception | None, Exception | None] = (None, None),
    trade_date: datetime | None = None,
    emitted: dict[str, list[str]] | None = None,
) -> dict[str, SourceCollectionStatus]:
    """检索结果 → SourceRecord（event_evidence）。

    时间口径（S13/F2）：

    - ``occurred_at`` 只作展示/排序，来自共享服务的 ``published_at``（无则捕获时刻兜底）；
    - ``published_at``（首次公开时间）走 :func:`_search_published_at` 的双闸门：
      provider 语义（只认 anysearch 的页面 date 元数据）+ 精度（拒绝 23:59:59 日粒度哨兵）。
      旧键 ``published_date`` 不再读取——共享服务早已统一输出 ``published_at``。

    ``emitted`` 按来源状态键记录产出的 source_id，供时间准入后修正状态。
    """
    search_counter = 0
    statuses: dict[str, SourceCollectionStatus] = {}
    for label, status_key, tavily_result, fetch_error in [
        ("tavily_search_1", "tavily_domestic_policy", tavily_result_1, fetch_errors[0]),
        ("tavily_search_2", "tavily_global_risk", tavily_result_2, fetch_errors[1]),
    ]:
        results = tavily_result.get("results") if isinstance(tavily_result, dict) else None
        # T4：溯源透传 — 读 result 的 provider 键（failover 命中 doubao/anysearch 时
        # 保留真实命中源）；fetch 失败路径 result 为 {}，兜底回 "tavily"。
        provider = (
            str(tavily_result.get("provider", "tavily"))
            if isinstance(tavily_result, dict)
            else "tavily"
        )
        if fetch_error is not None:
            _append_missing(missing_fields, label)
            statuses[status_key] = SourceCollectionStatus(
                state="unavailable",
                provider=provider,
                reason=type(fetch_error).__name__,
            )
            continue
        if not isinstance(results, list) or not results:
            _append_missing(missing_fields, label)
            statuses[status_key] = SourceCollectionStatus(
                state="empty",
                provider=provider,
                reason="provider_returned_no_items",
            )
            continue
        source_count = 0
        causal_ready_count = 0
        for item in results:
            if not isinstance(item, dict):
                continue
            # 共享搜索服务统一输出 published_at（ISO 或 None）；旧 published_date 不再读取
            occurred_at = _parse_datetime(item.get("published_at"))
            # 未来数据防呆：发布时间有效且晚于捕获时刻才跳过
            if occurred_at is not None and occurred_at > captured_at:
                continue
            # 历史回补（目标交易日早于捕获日）下，无发布时间的结果无法
            # 确认是目标日新闻（2026-08-28 存储狙击测试：query 带 '2026-07-16'
            # 但 anysearch 返回 8-28 近期新闻，缺时间戳 → 兜底捕获时刻混入切片），
            # 直接过滤；当日链路（trade_date 同日/未传）不受影响，仍按捕获时刻兜底。
            if occurred_at is None and trade_date is not None and trade_date.date() < captured_at.date():
                continue
            # 检索结果常缺发布时间（doubao 无该字段、tavily 不给具体时刻）；
            # 不丢弃，用捕获时刻兜底（仅要求 URL 可溯源）。兜底值**不进** published_at。
            if occurred_at is None:
                occurred_at = captured_at
            url = _safe_optional_str(item.get("url"))
            search_counter += 1
            source_count += 1
            source_id = f"SEARCH_{search_counter:03d}"
            sources[source_id] = _event_evidence_source(
                source_id=source_id,
                provider=provider,
                title=_safe_str(item.get("title"), "无标题"),
                content=_safe_str(item.get("content", ""))[:500],
                url=url,
                occurred_at=occurred_at,
                captured_at=captured_at,
                published_at=_search_published_at(item, provider),
                source_level="reporting",
                origin=(
                    "peripheral" if status_key == "tavily_global_risk" else "domestic"
                ),
            )
            if emitted is not None:
                emitted.setdefault(status_key, []).append(source_id)
            if url:
                causal_ready_count += 1
        if causal_ready_count == 0:
            _append_missing(missing_fields, label)
            statuses[status_key] = SourceCollectionStatus(
                state="invalid_for_causality",
                provider=provider,
                item_count=len(results),
                reason="items_missing_url",
            )
        else:
            outcome = (
                tavily_result.get("outcome") if isinstance(tavily_result, dict) else "ok"
            )
            # T4：仅低质 fallback（outcome=degraded 且 provider != tavily）标记
            # state=degraded；其余保持既有语义 available（内联三元保持 Literal 窄化，
            # 中间变量会被 mypy 拓宽为 str）。
            statuses[status_key] = SourceCollectionStatus(
                state=(
                    "degraded"
                    if outcome == "degraded" and provider != "tavily"
                    else "available"
                ),
                provider=provider,
                item_count=source_count,
            )
    return statuses


def _build_sector_queries(
    normalized_a_share: dict[str, object], report_date: str
) -> list[str]:
    """从领跌板块（top_losers 前 3）构造定向事件检索 query。

    2026-08-28 存储狙击测试暴露：固定通用 query（'2026-07-16 中国 资本市场
    政策 产业 公告'）搜不到具体产业事件（韩国检方突击搜查存储三巨头），
    溯源止步板块层。定向 query 补上 '{date} {板块} 板块 下跌 原因'，
    为溯源提供事件级证据。无领跌板块时返回空（增强功能，不改变既有行为）。
    """
    sectors = normalized_a_share.get("sectors")
    if not isinstance(sectors, dict):
        return []
    losers = sectors.get("top_losers")
    if not isinstance(losers, list):
        return []
    queries: list[str] = []
    for sector in losers[:3]:
        if not isinstance(sector, dict):
            continue
        name = str(sector.get("name") or "").strip()
        if name:
            queries.append(f"{report_date} {name} 板块 下跌 原因")
    return queries


def _normalize_targeted_search_facts(
    targeted_results: list[tuple[str, dict[str, object]]],
    sources: dict[str, SourceRecord],
    captured_at: datetime,
    trade_date_dt: datetime,
) -> int:
    """定向搜索结果 → SourceRecord（event_evidence），source_id 前缀 SEARCH_S。

    与 _normalize_search_facts 的 SEARCH_ 前缀隔离（避免 source_id 冲突）；
    失败/空结果已在上游过滤，此处只做结构转换。返回并入条数（供观测日志）。

    ``occurred_at`` 只是交易日（定向 query 自带日期），**不是**发布时间；
    首次公开时间同样走 :func:`_search_published_at` 的双闸门，取不到就是 None。
    """
    counter = 0
    for _query, result in targeted_results:
        results = result.get("results") if isinstance(result, dict) else None
        if not isinstance(results, list):
            continue
        provider = str(result.get("provider", "anysearch"))
        for item in results:
            if not isinstance(item, dict):
                continue
            title = _safe_str(item.get("title"), "无标题")
            content = _safe_str(item.get("content", ""))[:500]
            url = _safe_optional_str(item.get("url"))
            counter += 1
            source_id = f"SEARCH_S{counter:02d}"
            sources[source_id] = _event_evidence_source(
                source_id=source_id,
                provider=provider,
                title=title,
                content=content,
                url=url,
                occurred_at=trade_date_dt,
                captured_at=captured_at,
                # 定向检索结果同样只认「能证明的公开时刻」：anysearch 页面时间且带时分
                published_at=_search_published_at(item, provider),
                source_level="reporting",
                origin="domestic",
            )
    return counter


async def build_market_trace_snapshot(report_date: str) -> MarketTraceSnapshot:
    """构建市场溯源事实快照。

    顺序固定（brief Step 5）：
    1. 获取 Node 收盘快照；没有 status=complete 时立即失败。
    2. 以同一个 captured_at 收集境外行情、财联社快讯和两组固定 Tavily 检索。
    3. 将所有输入归一化为 SourceRecord，递增 source_id，不可用项写入 missing_fields。
    4. 只用规范化 a_share、真实 sources 和缺失字段运行确定性 discovery。
    5. 返回事实快照；不调用 LLM，不输出因果判断。
    """
    captured_at = datetime.now(UTC)

    # ── 1. 获取 Node 收盘快照（带 last-close 降级） ──
    # 先尝试 close-snapshot（要求 >= 15:30）；若不可用（盘中/凌晨），
    # 降级到 last-close-snapshot（返回最近一个已完成交易日数据）。
    # 三期：按目标交易日回补（date=report_date 对任意目标日走 Node 伪时刻重建；
    # 非交易日/数据缺失 → Node 409 → data_client.get 返回 None → 现有降级链
    # last-close + trade_date 校验行为不变）。
    close_data = await node_api.get(f"/internal/market/close-snapshot?date={report_date}")
    used_last_close = False
    if close_data is None:
        close_data = await node_api.get_last_close_snapshot()
        if close_data is not None:
            used_last_close = True
            actual = _normalize_date_yyyymmdd(close_data.get("trade_date"))
            # 三期 C2 修复：历史回补时 last-close 兜底数据日 ≠ 请求日 → fail-loud
            # （否则快照盖章为请求日但数据是最近交易日，产错日 case 进闭环）。
            # 用 _normalize_date_yyyymmdd 规范化比较，兼容 Node 的 YYYYMMDD/YYYY-MM-DD
            # 两种格式；no-date 路径 report_date 即最近交易日，兜底 actual == report_date
            # 正常通过，每日产片零影响。
            if actual is not None and actual != report_date:
                raise MarketTraceSnapshotUnavailable(
                    f"last-close 兜底数据日 {actual} 与请求日期 {report_date} "
                    "不一致（非交易日或数据缺失，拒绝产片）"
                )
            logger.info(
                "build_snapshot_fell_back_to_last_close",
                report_date=report_date,
                trade_date=close_data.get("trade_date"),
            )
    if close_data is None:
        raise MarketTraceSnapshotUnavailable(
            "Node close-snapshot returned None (market not closed or service unavailable)"
        )
    if close_data.get("status") != "complete":
        raise MarketTraceSnapshotUnavailable(
            f"Node close-snapshot status is not complete: {close_data.get('status')}"
        )
    coverage = close_data.get("coverage")
    coverage_dict = coverage if isinstance(coverage, dict) else {}
    current_daily = coverage_dict.get("current_daily")
    current_daily_dict = current_daily if isinstance(current_daily, dict) else {}
    if current_daily_dict.get("complete") is not True:
        raise MarketTraceSnapshotUnavailable(
            "Node close-snapshot coverage.current_daily.complete is not True"
        )
    # 同时校验 previous_daily.complete — 防止 Node 把"今日已收盘"伪装成 complete、
    # 但 previous_daily 仍滞后的场景；当日 facts 必须与 previous_daily 共同完整。
    previous_daily = coverage_dict.get("previous_daily")
    previous_daily_dict = previous_daily if isinstance(previous_daily, dict) else {}
    if previous_daily_dict.get("complete") is not True:
        raise MarketTraceSnapshotUnavailable(
            "Node close-snapshot coverage.previous_daily.complete is not True"
        )

    # ── 2. 校验 Node trade_date 与 report_date 一致 ──
    # 必须在 collect_global_market_facts、node 新闻接口和 Tavily 调用之前完成，
    # 不一致时立即抛 MarketTraceSnapshotUnavailable，避免浪费外部 API 配额。
    # 场景：周末/节假日调用时 Node 没有当日数据，trade_date 仍是上一交易日；
    # 不能把旧事实写入新日期快照。
    # 例外：used_last_close=True 时 trade_date 是最近交易日而非 report_date，
    # 此时 snapshot 以 Node 返回的 trade_date 为准。
    trade_date_node = _safe_str(close_data.get("trade_date"))
    trade_date_normalized = _normalize_date_yyyymmdd(trade_date_node)
    if trade_date_normalized is None:
        raise MarketTraceSnapshotUnavailable(
            f"Node close-snapshot trade_date is not a valid YYYYMMDD/YYYY-MM-DD: "
            f"{trade_date_node!r}"
        )
    trade_date_dt = _parse_yyyymmdd(trade_date_normalized.replace("-", ""))
    if trade_date_dt is None:
        raise MarketTraceSnapshotUnavailable(
            f"Node close-snapshot trade_date is not a valid calendar date: {trade_date_node!r}"
        )
    if not used_last_close and trade_date_normalized != report_date:
        raise MarketTraceSnapshotUnavailable(
            f"Node close-snapshot trade_date {trade_date_normalized} != report_date "
            f"{report_date}; refusing to write stale facts into a new-date snapshot"
        )

    normalized_a_share = normalize_a_share(close_data)

    # ── 3. 收集外部来源（同一 captured_at）──
    # 只有 status/coverage/date 三重校验全部通过，才允许调用 yfinance、财联社、Tavily。

    # 境外行情（异步函数，腾讯行情源经 app-api 聚合）
    global_fetch_error: Exception | None = None
    try:
        global_facts = await collect_global_market_facts(captured_at)
    except Exception as e:
        logger.warning("collect_global_market_facts_failed", error_class=type(e).__name__)
        global_facts = []
        global_fetch_error = e

    # 财联社当日全量电报（优先），降级到最新快讯
    # 电报接口返回当日全量快讯（含 timestamp 字段），适合溯源；
    # 失败时降级到 latest（仅最近若干条，含 link 字段）。
    # ── 统一事件抓取中台：证据源优先读事件库，缺库降级到直采（2026-08-12）──
    # 事件库（report_type=event_scrape）有当日数据时，用事件库事实做
    # news_facts（读库优先）；空/读失败（load_event_scrape 内部已吞异常返回
    # []）时，完整回到原 telegraph/latest 直采（缺库降级，P0 功能保护）。
    from aistock_agent.domain.event.event_store import load_event_scrape  # noqa: PLC0415

    # 防御：load_event_scrape 内部已吞异常返回 []，此处再兜一层——
    # 即使契约被违反（未预期异常），也降级到原直采，保证 P0 功能保护。
    try:
        event_store_events = await load_event_scrape(report_date)
    except Exception as e:  # noqa: BLE001
        logger.warning("event_store_read_failed_fallback_to_direct", error_class=type(e).__name__)
        event_store_events = []
    news_data = None
    news_fetch_error: Exception | None = None
    news_source_kind: str = "telegraph"  # 标记数据来源，供归一化区分字段差异
    if event_store_events:
        logger.info("review_event_store_used", count=len(event_store_events))
        news_source_kind = "event_store"
    else:
        # 缺库降级：走原 telegraph/latest 直采
        news_data, news_fetch_error, news_source_kind = await _fetch_direct_cls_news(
            report_date, snapshot_kind="full"
        )

    # 两组固定 Tavily 检索
    tavily_query_1 = f"{report_date} 中国 资本市场 政策 产业 公告"
    tavily_query_2 = f"{report_date} 全球股市 利率 汇率 大宗商品 地缘风险"
    tavily_error_1: Exception | None = None
    tavily_error_2: Exception | None = None
    try:
        tavily_result_1 = await asyncio.to_thread(
            TavilyService.search,
            query=tavily_query_1,
            topic="news",
            max_results=5,
            scope="domestic",
        )
    except Exception as e:
        logger.warning("tavily_search_1_failed", error_class=type(e).__name__)
        tavily_result_1 = {}
        tavily_error_1 = e
    try:
        tavily_result_2 = await asyncio.to_thread(
            TavilyService.search,
            query=tavily_query_2,
            topic="news",
            max_results=5,
            scope="global",
        )
    except Exception as e:
        logger.warning("tavily_search_2_failed", error_class=type(e).__name__)
        tavily_result_2 = {}
        tavily_error_2 = e

    # ── 3.5 定向搜索增强（2026-08-28）──
    # 针对领跌板块（top_losers 前 3）追加事件检索，补足固定通用 query 搜不到
    # 具体产业事件的盲区（存储狙击测试暴露）。失败/空结果静默降级，不阻断快照。
    targeted_search_results: list[tuple[str, dict[str, object]]] = []
    for targeted_query in _build_sector_queries(normalized_a_share, report_date):
        try:
            targeted_result = await asyncio.to_thread(
                TavilyService.search,
                query=targeted_query,
                topic="news",
                max_results=5,
                scope="domestic",
            )
            if isinstance(targeted_result, dict) and targeted_result.get("results"):
                targeted_search_results.append((targeted_query, targeted_result))
        except Exception as e:  # noqa: BLE001 — 定向搜索失败不影响快照主链
            logger.warning(
                "targeted_search_failed",
                query=targeted_query,
                error_class=type(e).__name__,
            )
    if targeted_search_results:
        logger.info("targeted_search_done", count=len(targeted_search_results))

    # ── 4. 归一化为 SourceRecord ──
    sources: dict[str, SourceRecord] = {}
    missing_fields: list[str] = []
    data_availability: dict[str, DataAvailability] = {}

    # ── 3.5. 读取当日晨报预测（失败不阻断）──
    # 放在 missing_fields 初始化后，便于失败/缺失时直接写入 missing_fields。
    # extract_morning_forecast 内部已处理缓存/Node 读取/LLM 提取的异常并返回 None，
    # 这里再兜一层 try 防止未预期异常阻断 snapshot 构建。
    morning_forecast = None
    try:
        morning_forecast = await extract_morning_forecast(report_date)
    except Exception as e:
        logger.warning("morning_forecast_inject_failed", error_class=type(e).__name__)
    if morning_forecast is None:
        _append_missing(missing_fields, "morning_forecast")

    _normalize_index_facts(normalized_a_share, sources, missing_fields, trade_date_dt, captured_at)
    _normalize_aggregate_facts(
        normalized_a_share,
        sources,
        missing_fields,
        trade_date_dt,
        captured_at,
        data_availability,
        is_quick=False,
    )
    # 记录各来源本轮产出的 source_id：时间准入后据此把「全被排除」的状态降级
    news_emitted: list[str] = []
    search_emitted: dict[str, list[str]] = {}
    if news_source_kind == "event_store":
        cls_news_status = _normalize_event_store_facts(
            event_store_events, sources, missing_fields, captured_at, emitted=news_emitted
        )
    else:
        cls_news_status = _normalize_news_facts(
            news_data,
            sources,
            missing_fields,
            captured_at,
            news_fetch_error,
            source_kind=news_source_kind,
            emitted=news_emitted,
        )
    collection_status = {
        "global_markets": _normalize_global_facts(
            global_facts, sources, missing_fields, captured_at, global_fetch_error
        ),
        "cls_news": cls_news_status,
    }
    collection_status.update(
        _normalize_search_facts(
            tavily_result_1,
            tavily_result_2,
            sources,
            missing_fields,
            captured_at,
            (tavily_error_1, tavily_error_2),
            trade_date_dt,
            emitted=search_emitted,
        )
    )
    targeted_count = _normalize_targeted_search_facts(
        targeted_search_results, sources, captured_at, trade_date_dt
    )
    if targeted_count:
        logger.info("targeted_search_facts_added", count=targeted_count)

    # ── 4.5 事件证据时间准入（S12/M5 → S13/F2）──
    # event_evidence 判「首次公开时间」（published_at）是否早于行情启动；
    # 缺 published_at 一律排除，不用 occurred_at（事件库分支可能是 scrape_at）顶替。
    # captured_at 只用于确认该证据进了本次冻结快照，不参与「市场是否已知」。
    # market_fact 不走这条规则（其 occurred_at 是数据时点，如 trade_date）。
    market_start = _market_start_time(trade_date_dt, captured_at)
    time_excluded_sources, time_exclusion_notes = apply_event_time_admission(
        sources, market_start=market_start, snapshot_captured_at=captured_at
    )
    if time_excluded_sources:
        logger.info(
            "event_evidence_time_excluded",
            path="full",
            excluded_count=len(time_excluded_sources),
            kept_count=len(sources),
            market_start=market_start.isoformat(),
        )
    # 事件库非空、但严格时间准入后一条不剩 → 降级直采，避免合法直采证据被遮蔽
    if news_source_kind == "event_store" and not any(
        sid.startswith("EVENT_") for sid in sources
    ):
        logger.info(
            "event_store_all_time_excluded_fallback_to_direct",
            path="full",
            event_count=len(news_emitted),
            excluded_count=len(time_excluded_sources),
        )
        direct_data, direct_error, direct_kind = await _fetch_direct_cls_news(
            report_date, snapshot_kind="full"
        )
        news_emitted.clear()
        if direct_data is not None:
            collection_status["cls_news"] = _normalize_news_facts(
                direct_data,
                sources,
                missing_fields,
                captured_at,
                direct_error,
                source_kind=direct_kind,
                emitted=news_emitted,
            )
            news_source_kind = direct_kind
            more_excluded, more_notes = apply_event_time_admission(
                sources, market_start=market_start, snapshot_captured_at=captured_at
            )
            time_excluded_sources = [*time_excluded_sources, *more_excluded]
            time_exclusion_notes = [*time_exclusion_notes, *more_notes]
            # 缺口只在「直采最终确实留下合格证据」时才清除：空响应、全部被时间
            # 准入排除时 cls_news 依旧是缺的（不能因为拿到过响应就撤缺口）。
            if any(sid.startswith("NEWS_") for sid in sources):
                if "cls_news" in missing_fields:
                    missing_fields.remove("cls_news")
            else:
                _append_missing(missing_fields, "cls_news")
        else:
            # 事件库全被排除、直采也失败：cls_news 必须降级，不能沿用事件库的 available
            previous = collection_status.get("cls_news")
            collection_status["cls_news"] = SourceCollectionStatus(
                state="degraded",
                provider=(previous.provider if previous is not None else "cls"),
                item_count=(previous.item_count if previous is not None else 0),
                reason="event_store_all_excluded_and_direct_unavailable",
            )
            _append_missing(missing_fields, "cls_news")
            time_exclusion_notes = [
                *time_exclusion_notes,
                "事件库当日记录全部未通过时间准入，直采也不可用：本快照没有可用新闻证据",
            ]
    # 来源状态修正：产出的证据全被时间准入排除时不得继续报 available
    search_excluded = record_search_time_admission_gap(
        time_excluded_sources, time_exclusion_notes
    )
    downgraded = downgrade_fully_excluded_statuses(
        collection_status,
        {"cls_news": news_emitted, **search_emitted},
        time_excluded_sources,
        # 检索链路全被排除是「精度不可证」，不是普通的时间越界
        reasons={key: SEARCH_TIME_ADMISSION_REASON for key in search_emitted},
    )
    if downgraded:
        for key in downgraded:
            _append_missing(missing_fields, key)
        logger.info("source_status_downgraded_all_excluded", path="full", keys=downgraded)
    if search_excluded:
        logger.info(
            "search_evidence_time_excluded",
            path="full",
            excluded_count=len(search_excluded),
            reason=SEARCH_TIME_ADMISSION_REASON,
        )

    # ── 4.9 行情现象定义（S13/F1）──
    # 只读已冻结的 a_share + sources，和快照一起落盘；F2–F4 回放不再查库。
    market_move = build_market_move_profile(normalized_a_share, sources, report_date)

    # ── 5. 在冻结事实和真实来源上确定性发现市场现象 ──
    # 罕见度必须从快照数据里取（已随 close-snapshot 冻结），不能在这里查库：
    # review 会重算 discovery 并与快照比对，任何实时输入都会让重算不可复现。
    rarity_parsed = phenomenon_rarity_detail(close_data, report_date)
    rarity = rarity_parsed.rarity
    if rarity_parsed.skipped:
        logger.info(
            "phenomenon_rarity_not_same_day",
            report_date=report_date,
            rarity_as_of=rarity_parsed.as_of,
            reason=rarity_parsed.skipped,
        )
    discovery = discover_market_phenomenon(
        normalized_a_share,
        sources,
        captured_at,
        missing_fields,
        rarity=rarity,
    )

    # ── 5. 返回事实快照 ──
    # snapshot_id 包含 captured_at 时间戳（微秒精度），支持同日失败后的安全重试：
    # 同一 captured_at 的重试产生相同 snapshot_id → facts 文件不可覆盖（FileExistsError），
    # 不同 captured_at 的重试产生不同 snapshot_id → 允许新建 facts 文件，不阻断后续重试。
    trade_date_yyyymmdd = trade_date_node.replace("-", "")
    captured_at_suffix = captured_at.strftime("%Y%m%dT%H%M%S%fZ")
    snapshot_id = f"trace-{trade_date_yyyymmdd}-{captured_at_suffix}"

    snapshot = MarketTraceSnapshot(
        snapshot_id=snapshot_id,
        trade_date=report_date,
        captured_at=captured_at,
        a_share=normalized_a_share,
        market_move=market_move,
        sources=sources,
        missing_fields=missing_fields,
        time_excluded_sources=time_excluded_sources,
        time_exclusion_notes=time_exclusion_notes,
        phenomenon_discovery=discovery,
        phenomenon_rarity=rarity,
        phenomenon_rarity_as_of=rarity_parsed.as_of,
        phenomenon_rarity_skipped=rarity_parsed.skipped,
        data_availability=data_availability,
        collection_status=collection_status,
        morning_forecast=morning_forecast,
    )
    return annotate_source_quality(snapshot)



# ============================================================================
# 现象罕见度（rule -> 分位）
# ============================================================================

# 规则 → state_rarity_daily 的列。sector_concentration 没有可回放的历史口径
# （需要概念板块资金流，2026-03 才有），故不给 rarity，保持旧阈值行为。
@dataclass(frozen=True)
class RarityParseResult:
    """罕见度解析结果：分位 + 用于判定是否同日 + 未采用的原因。"""

    rarity: dict[str, float]
    as_of: str | None
    skipped: str | None


_RARITY_KEY_BY_RULE: dict[str, str] = {
    "broad_rally": "breadth_rank",
    "broad_decline": "decline_rank",
    "style_divergence": "style_rank",
    "sentiment_extreme": "limit_rank",
}

# 窗口内交易日数低于此值时，分位不可比（2016 年初预热期），按"无判据"处理
_MIN_RARITY_WINDOW_DAYS = 250


def phenomenon_rarity_detail(
    close_data: dict[str, object] | None, trade_date: str | None = None
) -> RarityParseResult:
    """从收盘快照的 state_rarity 块解析 rule -> 分位，并判「是不是同日分位」。

    只让**同日**分位参与判断（2026-12-04 裁决）：分位是「今天这个现象在近三年里有多
    罕见」，用 T-2 的分位评 T 日的现象，等于拿上周的分布当今天的尺子。实测 2026-12-04
    快照里装的是 12-02 的分位（app-api 15:35 建快照，当日 rarity 要等日链 18:20），
    于是「跌停 104 家」被旧分位判成「今天没有现象」，连带把预判也饿死了。

    同日分位未就绪时返回空 dict + `skipped` 说明，上层退回绝对阈值 —— 宁可退回旧规则，
    也不要一个看起来正常的陈旧判据。

    ``trade_date`` 为 None 时走兼容路径（只看窗口与值域，不做同日校验），供不掌握
    交易日的单元测试与旧调用方使用；生产两个构建入口都必传。
    """
    if not isinstance(close_data, dict):
        return RarityParseResult(rarity={}, as_of=None, skipped="no_close_data")
    raw = close_data.get("state_rarity")
    if not isinstance(raw, dict):
        return RarityParseResult(rarity={}, as_of=None, skipped="missing")
    try:
        window = int(float(str(raw.get("window_days") or 0)))
    except (TypeError, ValueError):
        window = 0
    if window < _MIN_RARITY_WINDOW_DAYS:
        return RarityParseResult(rarity={}, as_of=None, skipped="window_short")

    as_of_raw = raw.get("as_of")
    as_of = as_of_raw if isinstance(as_of_raw, str) and as_of_raw else None
    if trade_date is not None:
        if as_of is None:
            # app-api 一直会带 as_of；缺了说明接缝退化了，不能当同日用
            return RarityParseResult(rarity={}, as_of=None, skipped="missing_as_of")
        if as_of != trade_date:
            return RarityParseResult(rarity={}, as_of=as_of, skipped="stale_same_day_missing")

    out: dict[str, float] = {}
    for rule, key in _RARITY_KEY_BY_RULE.items():
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float):
            continue
        val = float(value)
        if 0.0 <= val <= 1.0:
            out[rule] = val
    return RarityParseResult(rarity=out, as_of=as_of, skipped=None if out else "no_rule_parsed")


def phenomenon_rarity_from_close(close_data: dict[str, object] | None) -> dict[str, float]:
    """兼容入口：只返回分位 dict（不做同日校验）。新代码请用 ``phenomenon_rarity_detail``。"""
    return phenomenon_rarity_detail(close_data).rarity


# ============================================================================
# Quick Snapshot（15:30 腾讯实时行情）
# ============================================================================


async def build_quick_snapshot(report_date: str) -> MarketTraceSnapshot:
    """构建 quick 版市场溯源事实快照（15:30 腾讯实时行情）。

    与 build_market_trace_snapshot 的区别：
    - 调用 /internal/market/quick-snapshot（腾讯行情）而非
      /internal/market/close-snapshot（Tushare）
    - 不校验 coverage.current_daily.complete（quick 版 coverage 不完整是正常的）
    - 需校验 coverage.previous_daily.complete（编排缺口 #3：quick 改进版替代 full，
      Node 已用 Tushare 前日填充；前日缺失即 fail-loud，不伪造"已收盘"）
    - 其余归一化、discovery 逻辑与 full 版一致

    Raises:
        MarketTraceSnapshotUnavailable: Node quick-snapshot 不可用或 trade_date 不匹配。
    """
    captured_at = datetime.now(UTC)

    # ── 1. 获取 Node quick snapshot ──
    close_data = await node_api.get_quick_snapshot()
    if close_data is None:
        raise MarketTraceSnapshotUnavailable(
            "Node quick-snapshot returned None (market not closed or service unavailable)"
        )
    if close_data.get("status") != "complete":
        raise MarketTraceSnapshotUnavailable(
            f"Node quick-snapshot status is not complete: {close_data.get('status')}"
        )

    # 校验 coverage.previous_daily.complete（编排缺口 #3）。
    # 为什么与 current_daily 分开：quick 版当日 coverage 不完整是正常的（腾讯近似），
    # 但前日必须已由 Node 用 Tushare 填充并 complete，否则拒绝产片——与 full 硬门槛对齐，
    # 让 quick 改进版能替代 full 而不会在 previous_daily 滞后的场景产错日报告。
    coverage = close_data.get("coverage")
    coverage_dict = coverage if isinstance(coverage, dict) else {}
    previous_daily = coverage_dict.get("previous_daily")
    previous_daily_dict = previous_daily if isinstance(previous_daily, dict) else {}
    if previous_daily_dict.get("complete") is not True:
        raise MarketTraceSnapshotUnavailable(
            "Node quick-snapshot coverage.previous_daily.complete is not True"
        )

    # ── 2. 校验 trade_date ──
    trade_date_node = _safe_str(close_data.get("trade_date"))
    trade_date_normalized = _normalize_date_yyyymmdd(trade_date_node)
    if trade_date_normalized is None:
        raise MarketTraceSnapshotUnavailable(
            f"Node quick-snapshot trade_date invalid: {trade_date_node!r}"
        )
    trade_date_dt = _parse_yyyymmdd(trade_date_normalized.replace("-", ""))
    if trade_date_dt is None:
        raise MarketTraceSnapshotUnavailable(
            f"Node quick-snapshot trade_date is not a valid calendar date: {trade_date_node!r}"
        )
    if trade_date_normalized != report_date:
        raise MarketTraceSnapshotUnavailable(
            f"Node quick-snapshot trade_date {trade_date_normalized} != report_date {report_date}"
        )

    normalized_a_share = normalize_a_share(close_data)

    # ── 3. 收集外部来源（与 full 版相同逻辑）──
    global_fetch_error: Exception | None = None
    try:
        global_facts = await collect_global_market_facts(captured_at)
    except Exception as e:
        logger.warning("collect_global_market_facts_failed", error_class=type(e).__name__)
        global_facts = []
        global_fetch_error = e

    # 财联社当日全量电报（优先），降级到最新快讯（与 full 版相同逻辑）
    # ── 统一事件抓取中台：证据源优先读事件库，缺库降级到直采（2026-08-12）──
    from aistock_agent.domain.event.event_store import load_event_scrape  # noqa: PLC0415

    # 防御：同 full 版，load_event_scrape 意外抛异常也降级直采（P0 保护）。
    try:
        event_store_events = await load_event_scrape(report_date)
    except Exception as e:  # noqa: BLE001
        logger.warning("event_store_read_failed_fallback_to_direct", error_class=type(e).__name__)
        event_store_events = []
    news_data = None
    news_fetch_error: Exception | None = None
    news_source_kind: str = "telegraph"  # 标记数据来源，供归一化区分字段差异
    if event_store_events:
        logger.info("review_event_store_used", count=len(event_store_events))
        news_source_kind = "event_store"
    else:
        # 缺库降级：走原 telegraph/latest 直采
        news_data, news_fetch_error, news_source_kind = await _fetch_direct_cls_news(
            report_date, snapshot_kind="quick"
        )

    tavily_query_1 = f"{report_date} 中国 资本市场 政策 产业 公告"
    tavily_query_2 = f"{report_date} 全球股市 利率 汇率 大宗商品 地缘风险"
    tavily_error_1: Exception | None = None
    tavily_error_2: Exception | None = None
    try:
        tavily_result_1 = await asyncio.to_thread(
            TavilyService.search,
            query=tavily_query_1,
            topic="news",
            max_results=5,
            scope="domestic",
        )
    except Exception as e:
        logger.warning("tavily_search_1_failed", error_class=type(e).__name__)
        tavily_result_1 = {}
        tavily_error_1 = e
    try:
        tavily_result_2 = await asyncio.to_thread(
            TavilyService.search,
            query=tavily_query_2,
            topic="news",
            max_results=5,
            scope="global",
        )
    except Exception as e:
        logger.warning("tavily_search_2_failed", error_class=type(e).__name__)
        tavily_result_2 = {}
        tavily_error_2 = e

    # ── 4. 归一化为 SourceRecord（复用 full 版归一化逻辑）──
    sources: dict[str, SourceRecord] = {}
    missing_fields: list[str] = []
    data_availability = _quick_availability(close_data)

    # ── 3.5. 读取当日晨报预测（失败不阻断，与 full 版保持一致）──
    # quick 版与 full 版同样接入 morning_forecast，便于 15:30 quick snapshot
    # 也带上预判线索；失败/缺失时仅写入 missing_fields，不阻断 snapshot 构建。
    morning_forecast = None
    try:
        morning_forecast = await extract_morning_forecast(report_date)
    except Exception as e:
        logger.warning("morning_forecast_inject_failed", error_class=type(e).__name__)
    if morning_forecast is None:
        _append_missing(missing_fields, "morning_forecast")

    _normalize_index_facts(normalized_a_share, sources, missing_fields, trade_date_dt, captured_at)
    _normalize_aggregate_facts(
        normalized_a_share,
        sources,
        missing_fields,
        trade_date_dt,
        captured_at,
        data_availability,
        is_quick=True,
    )
    # 记录各来源本轮产出的 source_id：时间准入后据此把「全被排除」的状态降级
    news_emitted: list[str] = []
    search_emitted: dict[str, list[str]] = {}
    if news_source_kind == "event_store":
        cls_news_status = _normalize_event_store_facts(
            event_store_events, sources, missing_fields, captured_at, emitted=news_emitted
        )
    else:
        cls_news_status = _normalize_news_facts(
            news_data,
            sources,
            missing_fields,
            captured_at,
            news_fetch_error,
            source_kind=news_source_kind,
            emitted=news_emitted,
        )
    collection_status = {
        "global_markets": _normalize_global_facts(
            global_facts, sources, missing_fields, captured_at, global_fetch_error
        ),
        "cls_news": cls_news_status,
    }
    collection_status.update(
        _normalize_search_facts(
            tavily_result_1,
            tavily_result_2,
            sources,
            missing_fields,
            captured_at,
            (tavily_error_1, tavily_error_2),
            trade_date_dt,
            emitted=search_emitted,
        )
    )

    # ── 4.5 事件证据时间准入（S12/M5 → S13/F2，与 full 版同一函数）──
    # 判据是 published_at（首次公开时间），不是 occurred_at；market_fact 不受影响。
    market_start = _market_start_time(trade_date_dt, captured_at)
    time_excluded_sources, time_exclusion_notes = apply_event_time_admission(
        sources, market_start=market_start, snapshot_captured_at=captured_at
    )
    if time_excluded_sources:
        logger.info(
            "event_evidence_time_excluded",
            path="quick",
            excluded_count=len(time_excluded_sources),
            kept_count=len(sources),
            market_start=market_start.isoformat(),
        )
    # 事件库非空但无合格证据 → 降级直采（与 full 版同一策略）
    if news_source_kind == "event_store" and not any(
        sid.startswith("EVENT_") for sid in sources
    ):
        logger.info(
            "event_store_all_time_excluded_fallback_to_direct",
            path="quick",
            event_count=len(news_emitted),
            excluded_count=len(time_excluded_sources),
        )
        direct_data, direct_error, direct_kind = await _fetch_direct_cls_news(
            report_date, snapshot_kind="quick"
        )
        news_emitted.clear()
        if direct_data is not None:
            collection_status["cls_news"] = _normalize_news_facts(
                direct_data,
                sources,
                missing_fields,
                captured_at,
                direct_error,
                source_kind=direct_kind,
                emitted=news_emitted,
            )
            news_source_kind = direct_kind
            more_excluded, more_notes = apply_event_time_admission(
                sources, market_start=market_start, snapshot_captured_at=captured_at
            )
            time_excluded_sources = [*time_excluded_sources, *more_excluded]
            time_exclusion_notes = [*time_exclusion_notes, *more_notes]
            # 缺口只在「直采最终确实留下合格证据」时才清除：空响应、全部被时间
            # 准入排除时 cls_news 依旧是缺的（不能因为拿到过响应就撤缺口）。
            if any(sid.startswith("NEWS_") for sid in sources):
                if "cls_news" in missing_fields:
                    missing_fields.remove("cls_news")
            else:
                _append_missing(missing_fields, "cls_news")
        else:
            # 事件库全被排除、直采也失败：cls_news 必须降级，不能沿用事件库的 available
            previous = collection_status.get("cls_news")
            collection_status["cls_news"] = SourceCollectionStatus(
                state="degraded",
                provider=(previous.provider if previous is not None else "cls"),
                item_count=(previous.item_count if previous is not None else 0),
                reason="event_store_all_excluded_and_direct_unavailable",
            )
            _append_missing(missing_fields, "cls_news")
            time_exclusion_notes = [
                *time_exclusion_notes,
                "事件库当日记录全部未通过时间准入，直采也不可用：本快照没有可用新闻证据",
            ]
    search_excluded = record_search_time_admission_gap(
        time_excluded_sources, time_exclusion_notes
    )
    downgraded = downgrade_fully_excluded_statuses(
        collection_status,
        {"cls_news": news_emitted, **search_emitted},
        time_excluded_sources,
        # 检索链路全被排除是「精度不可证」，不是普通的时间越界
        reasons={key: SEARCH_TIME_ADMISSION_REASON for key in search_emitted},
    )
    if downgraded:
        for key in downgraded:
            _append_missing(missing_fields, key)
        logger.info("source_status_downgraded_all_excluded", path="quick", keys=downgraded)
    if search_excluded:
        logger.info(
            "search_evidence_time_excluded",
            path="quick",
            excluded_count=len(search_excluded),
            reason=SEARCH_TIME_ADMISSION_REASON,
        )

    # ── 5. 确定性 discovery ──
    # quick 快照同样带罕见度，但**必须与同日校验**：15:30 时当日 state_rarity 还没算
    # 出来（日链 18:20），app-api 会回退到上一交易日并带 as_of。非同日的分位一律不参与
    # 判断（退回绝对阈值），否则「跌停 104 家」会被 T-2 的分位判成「今天没有现象」。
    rarity_parsed = phenomenon_rarity_detail(close_data, report_date)
    rarity = rarity_parsed.rarity
    if rarity_parsed.skipped:
        logger.info(
            "phenomenon_rarity_not_same_day",
            report_date=report_date,
            rarity_as_of=rarity_parsed.as_of,
            reason=rarity_parsed.skipped,
            path="quick",
        )
    discovery = discover_market_phenomenon(
        normalized_a_share,
        sources,
        captured_at,
        missing_fields,
        rarity=rarity,
    )

    # ── 6. 返回事实快照 ──
    trade_date_yyyymmdd = trade_date_node.replace("-", "")
    captured_at_suffix = captured_at.strftime("%Y%m%dT%H%M%S%fZ")
    snapshot_id = f"trace-quick-{trade_date_yyyymmdd}-{captured_at_suffix}"

    snapshot = MarketTraceSnapshot(
        snapshot_id=snapshot_id,
        trade_date=report_date,
        captured_at=captured_at,
        a_share=normalized_a_share,
        sources=sources,
        missing_fields=missing_fields,
        time_excluded_sources=time_excluded_sources,
        time_exclusion_notes=time_exclusion_notes,
        phenomenon_discovery=discovery,
        phenomenon_rarity=rarity,
        phenomenon_rarity_as_of=rarity_parsed.as_of,
        phenomenon_rarity_skipped=rarity_parsed.skipped,
        data_availability=data_availability,
        collection_status=collection_status,
        morning_forecast=morning_forecast,
    )
    return annotate_source_quality(snapshot)
