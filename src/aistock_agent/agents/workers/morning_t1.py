"""晨报 T1 轻量研究链：证据账本 → 歧义识别 → 定向补搜 → 充分性 → 单写者。

P1 全部为影子模式：本模块不改变用户可见晨报。各 Stage 只读写
``StageContext.metadata["state"]`` 中的 ``MorningT1State``，时间口径由调用方
显式传入；禁止网络 / LLM / DB 调用（外部依赖以 stage 注入）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, cast
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.research.contracts.briefing import BriefingEnvelope
from aistock_agent.research.contracts.evidence import (
    EvidenceItem,
    EvidenceLedger,
    QualityLevel,
)
from aistock_agent.research.kernel import StageContext

logger = structlog.get_logger()

SHANGHAI = ZoneInfo("Asia/Shanghai")

EVENT_REF_PREFIX = "event:"
SEARCH_REF_PREFIX = "search:"

# 事件记录里可能承载 id 的键（按优先级取第一个非空值）
_EVENT_ID_KEYS = ("event_id", "id", "source_id")
# 定向补搜 query 长度上限
_MAX_QUERY_CHARS = 80
# 每个歧义事件最多入账的补搜结果数
_MAX_RESULTS_PER_EVENT = 3

# 注入依赖：一次 query → 结果 dict 列表；writer：payload → 模型输出 dict
Searcher = Callable[[str], Awaitable[list[dict[str, object]]]]
Writer = Callable[[dict[str, object]], Awaitable[dict[str, object]]]


@dataclass(frozen=True)
class Ambiguity:
    """一个需要定向补搜的高影响歧义事件。"""

    event_id: str  # event:<原始 id>
    title: str
    reason: Literal["insufficient_sources", "conflicting_sources"]
    impact_score: int
    query: str


@dataclass(frozen=True)
class SufficiencyResult:
    """单个歧义事件的轻量充分性判断。"""

    event_id: str
    status: Literal["sufficient", "insufficient"]
    source_count: int
    reasons: tuple[str, ...]


@dataclass
class MorningT1State:
    """T1 研究链跨阶段共享的状态（放在 ``StageContext.metadata["state"]``）。"""

    report_date: str
    as_of: datetime
    snapshot_id: str
    event_records: list[dict[str, object]]
    overnight_text: str = ""
    previous_review_summary: str = ""
    evidence: EvidenceLedger | None = None
    ambiguities: list[Ambiguity] = field(default_factory=list)
    sufficiency: list[SufficiencyResult] = field(default_factory=list)
    envelope: BriefingEnvelope | None = None
    writer_payload: dict[str, object] | None = None


def _t1_state(context: StageContext) -> MorningT1State:
    """收窄 metadata 里的 T1 状态（kernel 骨架刻意不依赖业务类型）。"""
    return cast(MorningT1State, context.metadata["state"])


def _digest(*parts: str) -> str:
    """稳定指纹：sha1(拼接内容) 前 12 位，用于事件 id 与响应摘要。"""
    return hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()[:12]


def _text(value: object) -> str:
    """仅接受字符串；其他类型按缺失处理（不把 None 变成 "None"）。"""
    return value.strip() if isinstance(value, str) else ""


def _impact_score(record: dict[str, object]) -> int:
    """读取影响分；缺失/非法类型按 0 处理（bool 不是有效分值）。"""
    raw = record.get("impact_score")
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int | float):
        return int(raw)
    return 0


def _quality_for_impact(score: int) -> QualityLevel:
    if score >= 4:
        return "high"
    if score >= 2:
        return "medium"
    return "low"


def _event_identity(record: dict[str, object]) -> tuple[str, str, str] | None:
    """解析 (event_id, title, summary)；title 为空返回 None（记录被跳过）。

    event_id 取值优先 ``event_id`` → ``id`` → ``source_id``；仍为空则用
    ``sha1(title+summary)[:12]``。
    """
    title = _text(record.get("title"))
    if not title:
        return None
    summary = _text(record.get("summary"))
    event_id = ""
    for key in _EVENT_ID_KEYS:
        raw = record.get(key)
        if isinstance(raw, str) and raw.strip():
            event_id = raw.strip()
            break
    if not event_id:
        event_id = _digest(title, summary)
    return event_id, title, summary


def _parse_dt(value: object) -> datetime | None:
    """解析 ISO 时间；无时区按 Asia/Shanghai 补齐；非法/缺失返回 None。"""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI)
    return parsed


def _conflicts(record: dict[str, object]) -> list[str]:
    """透传记录里的非空 ``conflict_ids`` 字符串列表。"""
    raw = record.get("conflict_ids")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item.strip()]


def build_evidence_items(
    records: list[dict[str, object]],
    *,
    report_date: str,
    as_of: datetime,
    overnight_text: str = "",
) -> list[EvidenceItem]:
    """把事件记录确定性映射为证据条目（不新增事实、不做网络调用）。

    - 无 title 的记录跳过；重复 event_id 只保留第一条；
    - 发布时间可解析 → 高时间置信度；缺失/非法 → 以 ``as_of`` 兜底并标低；
    - ``overnight_text`` 非空时追加一条市场快照证据。
    """
    snapshot_id = f"morning:{report_date}"
    items: list[EvidenceItem] = []
    seen: set[str] = set()

    for record in records:
        identity = _event_identity(record)
        if identity is None:
            continue
        event_id, title, summary = identity
        if event_id in seen:
            continue
        seen.add(event_id)

        parsed = _parse_dt(record.get("published_at") or record.get("event_time"))
        if parsed is not None:
            event_time = published_at = parsed
            time_confidence: QualityLevel = "high"
        else:
            event_time = published_at = as_of
            time_confidence = "low"

        items.append(
            EvidenceItem(
                evidence_id=f"evt:{event_id}",
                source=str(record.get("provider") or record.get("source") or "event_store"),
                source_type="event",
                event_time=event_time,
                published_at=published_at,
                fetched_at=as_of,
                as_of=as_of,
                evidence_kind="direct",
                supports_hypothesis_refs=[f"{EVENT_REF_PREFIX}{event_id}"],
                data_quality=_quality_for_impact(_impact_score(record)),
                time_confidence=time_confidence,
                conflicts_with=_conflicts(record),
                tool="event_store",
                response_digest=_digest(title, summary),
                snapshot_id=snapshot_id,
            )
        )

    if overnight_text.strip():
        items.append(
            EvidenceItem(
                evidence_id=f"overnight:{report_date}",
                source="get_global_markets",
                source_type="market_snapshot",
                event_time=as_of,
                published_at=as_of,
                fetched_at=as_of,
                as_of=as_of,
                evidence_kind="indirect",
                supports_hypothesis_refs=[],
                data_quality="medium",
                time_confidence="medium",
                conflicts_with=[],
                tool="get_global_markets",
                response_digest=_digest(overnight_text),
                snapshot_id=snapshot_id,
            )
        )

    return items


class MorningEvidenceStage:
    """证据账本阶段：把事件记录 + 隔夜快照落成只追加的 EvidenceLedger。"""

    name = "morning_evidence"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        items = build_evidence_items(
            state.event_records,
            report_date=state.report_date,
            as_of=state.as_of,
            overnight_text=state.overnight_text,
        )
        ledger = EvidenceLedger(
            run_id=f"morning:{state.report_date}",
            snapshot_id=f"morning:{state.report_date}",
            as_of=state.as_of,
            items=items,
        )
        state.evidence = ledger
        return context


def _items_for_event(items: list[EvidenceItem], event_id: str) -> list[EvidenceItem]:
    """取出支撑同一个 ``event:<id>`` 的账本条目。"""
    ref = f"{EVENT_REF_PREFIX}{event_id}"
    return [item for item in items if ref in item.supports_hypothesis_refs]


def select_ambiguities(
    items: list[EvidenceItem],
    records: list[dict[str, object]],
    *,
    impact_threshold: int = 4,
    max_events: int = 5,
) -> list[Ambiguity]:
    """确定性地挑出需要定向补搜的高影响歧义事件。

    - 只看 ``impact_score >= impact_threshold`` 的事件记录；
    - 任一账本条目存在 ``conflicts_with`` → ``conflicting_sources``；
    - 否则独立来源少于 2 → ``insufficient_sources``；
    - 多来源且无冲突 → 不算歧义。
    """
    candidates: dict[str, tuple[str, int]] = {}
    for record in records:
        identity = _event_identity(record)
        if identity is None:
            continue
        event_id, title, _summary = identity
        if event_id in candidates:
            continue
        impact = _impact_score(record)
        if impact < impact_threshold:
            continue
        candidates[event_id] = (title, impact)

    ambiguities: list[Ambiguity] = []
    for event_id, (title, impact) in candidates.items():
        related = _items_for_event(items, event_id)
        source_count = len({item.source for item in related})
        if any(item.conflicts_with for item in related):
            reason: Literal[
                "insufficient_sources", "conflicting_sources"
            ] = "conflicting_sources"
        elif source_count < 2:
            reason = "insufficient_sources"
        else:
            continue
        ambiguities.append(
            Ambiguity(
                event_id=f"{EVENT_REF_PREFIX}{event_id}",
                title=title,
                reason=reason,
                impact_score=impact,
                query=f"{title} 最新进展"[:_MAX_QUERY_CHARS],
            )
        )

    ambiguities.sort(key=lambda item: (-item.impact_score, item.event_id))
    return ambiguities[:max_events]


class MorningAmbiguityStage:
    """歧义识别阶段：从账本 + 事件记录中确定性选出补搜目标。"""

    name = "morning_ambiguity"

    def __init__(self, *, impact_threshold: int = 4, max_events: int = 5) -> None:
        self._impact_threshold = impact_threshold
        self._max_events = max_events

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        items = state.evidence.items if state.evidence is not None else []
        state.ambiguities = select_ambiguities(
            items,
            state.event_records,
            impact_threshold=self._impact_threshold,
            max_events=self._max_events,
        )
        return context


def _now_from(context: StageContext) -> datetime:
    """搜索发生时间：优先 ``metadata["now"]``，缺省上海当前时间。"""
    now = context.metadata.get("now")
    if callable(now):
        return cast(Callable[[], datetime], now)()
    return datetime.now(SHANGHAI)


def _search_item(
    *,
    ambiguity: Ambiguity,
    idx: int,
    title: str,
    url: str,
    summary: str,
    published_at: datetime,
    searched_at: datetime,
    state: MorningT1State,
) -> EvidenceItem:
    """把一条补搜结果映射为证据条目（严格 PIT 已在调用点校验）。"""
    tool_params: dict[str, str | int | float | bool] = {"title": title}
    if url:
        tool_params["url"] = url
    return EvidenceItem(
        evidence_id=f"{SEARCH_REF_PREFIX}{ambiguity.event_id}:{idx}",
        source="search:tavily",
        source_type="search",
        event_time=published_at,
        published_at=published_at,
        fetched_at=searched_at,
        as_of=state.as_of,
        evidence_kind="direct",
        supports_hypothesis_refs=[ambiguity.event_id],
        data_quality="medium",
        time_confidence="high",
        conflicts_with=[],
        tool="tavily_finance_search",
        tool_params=tool_params,
        response_digest=_digest(title, url or summary),
        snapshot_id=f"morning:{state.report_date}",
    )


class MorningTargetedSearchStage:
    """1 轮定向补搜：只搜歧义事件，每事件 1 次、最多 ``max_searches`` 次。

    补搜是加分项而非产出前提：搜索异常只告警不抛；结果严格 PIT——无发布
    时间或晚于 ``as_of`` 一律丢弃，同事件最多入账 3 条且 URL/title 去重。
    """

    name = "morning_targeted_search"

    def __init__(self, *, max_searches: int = 5) -> None:
        self._max_searches = max_searches

    def enabled(self, context: StageContext) -> bool:
        return bool(_t1_state(context).ambiguities)

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        ledger = state.evidence
        if ledger is None:
            return context

        searcher = context.metadata.get("searcher")
        if not callable(searcher):
            logger.warning("morning_t1_searcher_missing", profile=context.profile)
            return context
        search = cast(Searcher, searcher)
        searched_at = _now_from(context)

        seen_urls: set[str] = set()
        seen_titles: set[str] = set()

        for ambiguity in state.ambiguities[: self._max_searches]:
            try:
                results = await search(ambiguity.query)
            except Exception as exc:  # 定向补搜失败不阻断主链
                logger.warning(
                    "morning_t1_search_failed",
                    event_id=ambiguity.event_id,
                    error=str(exc),
                )
                continue
            if not isinstance(results, list):
                continue

            kept = 0
            for idx, result in enumerate(results, start=1):
                if kept >= _MAX_RESULTS_PER_EVENT:
                    break
                if not isinstance(result, dict):
                    continue

                title = _text(result.get("title"))
                url = _text(result.get("url"))
                if not title:
                    continue
                if (url and url in seen_urls) or title in seen_titles:
                    continue

                published_at = _parse_dt(
                    result.get("published_at") or result.get("event_time")
                )
                if published_at is None:
                    # 严格 PIT：无发布时间不入账（与 review A2 一致）
                    continue
                if published_at > state.as_of:
                    # 晚于 as_of 的结果视为未来信息，丢弃
                    continue

                ledger.items.append(
                    _search_item(
                        ambiguity=ambiguity,
                        idx=idx,
                        title=title,
                        url=url,
                        summary=_text(result.get("summary")),
                        published_at=published_at,
                        searched_at=searched_at,
                        state=state,
                    )
                )
                if url:
                    seen_urls.add(url)
                seen_titles.add(title)
                kept += 1

        return context


def evaluate_sufficiency(
    items: list[EvidenceItem],
    ambiguities: list[Ambiguity],
) -> list[SufficiencyResult]:
    """按事件聚合，判断每个歧义事件是否已有可验证的独立来源。

    - 有效来源：``source`` 非空 **且** ``time_confidence != "low"``；
    - 不同有效 source 数 ≥ 1 → ``sufficient``，否则 ``insufficient``；
    - ``reasons`` 用固定文案，可同时出现（无来源 + 来源缺时间）；
    - 输出顺序与 ``ambiguities`` 完全一致。
    """
    results: list[SufficiencyResult] = []
    for ambiguity in ambiguities:
        related = [
            item
            for item in items
            if ambiguity.event_id in item.supports_hypothesis_refs
        ]
        valid_sources = {
            item.source
            for item in related
            if item.source and item.time_confidence != "low"
        }
        if valid_sources:
            results.append(
                SufficiencyResult(
                    event_id=ambiguity.event_id,
                    status="sufficient",
                    source_count=len(valid_sources),
                    reasons=(),
                )
            )
            continue

        reasons: list[str] = ["无独立来源"]
        if any(item.source and item.time_confidence == "low" for item in related):
            reasons.append("来源缺少可验证时间")
        results.append(
            SufficiencyResult(
                event_id=ambiguity.event_id,
                status="insufficient",
                source_count=0,
                reasons=tuple(reasons),
            )
        )
    return results


class MorningSufficiencyLiteStage:
    """轻量充分性阶段：只做确定性来源计数，不调用模型自评。"""

    name = "morning_sufficiency_lite"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        items = state.evidence.items if state.evidence is not None else []
        state.sufficiency = evaluate_sufficiency(items, state.ambiguities)
        return context
