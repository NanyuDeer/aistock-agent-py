"""晨报 T1 轻量研究链：证据账本 → 歧义识别 → 定向补搜 → 充分性 → 单写者。

P1 全部为影子模式：本模块不改变用户可见晨报。各 Stage 只读写
``StageContext.metadata["state"]`` 中的 ``MorningT1State``，时间口径由调用方
显式传入；禁止网络 / LLM / DB 调用（外部依赖以 stage 注入）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Literal, cast
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.research.contracts.artifact import ArtifactRelation
from aistock_agent.research.contracts.briefing import (
    BriefingEnvelope,
    MorningBody,
    Scenario,
)
from aistock_agent.research.contracts.evidence import (
    EvidenceItem,
    EvidenceLedger,
    QualityLevel,
)
from aistock_agent.research.kernel import Stage, StageContext, run_profile
from aistock_agent.research.token_meter import (
    TokenMeter,
    activate,
    current_meter,
    deactivate,
)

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
# 晨报标题截断长度与兜底文案（与确定性适配器一致）
_HEADLINE_MAX_CHARS = 80
_HEADLINE_FALLBACK = "盘前数据不足"
# 「无有效情景」的唯一豁免 id（允许空 evidence_ids）
_NO_SIGNAL_SCENARIO_ID = "morning_no_signal"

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
    fact_records: list[dict[str, object]] = field(default_factory=list)
    overnight_text: str = ""
    previous_review_summary: str = ""
    # 父判断由调用方（morning.run）经 research/lineage 解析后注入（§5.7）
    parent_judgment_ids: list[str] = field(default_factory=list)
    parent_status: Literal["ok", "parent_missing"] | None = None
    relation: ArtifactRelation | None = None
    evidence: EvidenceLedger | None = None
    ambiguities: list[Ambiguity] = field(default_factory=list)
    sufficiency: list[SufficiencyResult] = field(default_factory=list)
    envelope: BriefingEnvelope | None = None
    writer_payload: dict[str, object] | None = None


@dataclass(frozen=True)
class MorningT1Result:
    """一次 T1 影子运行的结果；失败/超时都不向上抛。"""

    status: Literal["ok", "timeout", "failed"]
    envelope: BriefingEnvelope | None
    state: MorningT1State
    error: str | None
    tokens: dict[str, object]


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
        if parsed is not None and parsed > as_of:
            # 严格 PIT：晚于 as_of 的事件属于未来信息，与定向补搜同规则不入账。
            continue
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


# 允许透传的质量等级；其余（含缺失/非法）一律降为 low，不猜来源权威性。
_FACT_QUALITY_LEVELS = ("high", "medium", "low")


def build_fact_items(
    records: list[dict[str, object]],
    *,
    report_date: str,
    as_of: datetime,
) -> list[EvidenceItem]:
    """把 L3 长期事实账本（``FactEntry.model_dump(mode="json")``）映射为证据条目。

    确定性转换，不触发网络/LLM/DB：
    - 必须有非空 ``fact_id``，否则跳过；重复 ``fact_id`` 只保留第一条；
    - ``occurred_at`` 缺失/非法/晚于 ``as_of`` → 跳过（严格 PIT）；
    - ``captured_at`` 缺失/非法 → 以 ``as_of`` 兜底（不冒充未来信息）。
    """
    snapshot_id = f"morning:{report_date}"
    items: list[EvidenceItem] = []
    seen: set[str] = set()

    for record in records:
        fact_id = _text(record.get("fact_id"))
        if not fact_id or fact_id in seen:
            continue
        seen.add(fact_id)

        occurred_at = _parse_dt(record.get("occurred_at"))
        if occurred_at is None or occurred_at > as_of:
            # 严格 PIT：无事件时间或晚于 as_of 的事实不入账。
            continue
        captured_at = _parse_dt(record.get("captured_at")) or as_of

        raw_quality = record.get("quality")
        quality: QualityLevel = (
            cast(QualityLevel, raw_quality)
            if isinstance(raw_quality, str) and raw_quality in _FACT_QUALITY_LEVELS
            else "low"
        )
        content = _text(record.get("content"))

        items.append(
            EvidenceItem(
                evidence_id=f"fact:{fact_id}",
                source=_text(record.get("provider")) or "fact_ledger",
                source_type="fact",
                event_time=occurred_at,
                published_at=occurred_at,
                fetched_at=captured_at,
                as_of=as_of,
                evidence_kind="direct",
                supports_hypothesis_refs=[],
                data_quality=quality,
                time_confidence="high",
                conflicts_with=[],
                tool="fact_ledger",
                tool_params={"fact_id": fact_id, "title": content[:80]},
                response_digest=_digest(content),
                snapshot_id=snapshot_id,
            )
        )

    return items


class MorningEvidenceStage:
    """证据账本阶段：把事件记录 + L3 事实 + 隔夜快照落成只追加的 EvidenceLedger。"""

    name = "morning_evidence"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        # 顺序固定：事件条目 → L3 事实 → 隔夜快照（既有条目相对顺序不变）。
        items = build_evidence_items(
            state.event_records,
            report_date=state.report_date,
            as_of=state.as_of,
        )
        items.extend(
            build_fact_items(
                state.fact_records,
                report_date=state.report_date,
                as_of=state.as_of,
            )
        )
        items.extend(
            build_evidence_items(
                [],
                report_date=state.report_date,
                as_of=state.as_of,
                overnight_text=state.overnight_text,
            )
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


def _string_list(value: object) -> list[str]:
    """提取列表中的非空字符串并去首尾空白（保序、不去重）。"""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _dedupe_strings(values: list[str]) -> list[str]:
    """保序去重（用于 evidence_ids / insufficient_evidence）。"""
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def _ledger_ids(state: MorningT1State) -> set[str]:
    """当前账本里所有合法 evidence_id。"""
    if state.evidence is None:
        return set()
    return {item.evidence_id for item in state.evidence.items}


def _event_title_index(state: MorningT1State) -> dict[str, str]:
    """``event:<id>`` → title，用于给补搜证据补显示标题。"""
    titles: dict[str, str] = {}
    for record in state.event_records:
        identity = _event_identity(record)
        if identity is None:
            continue
        event_id, title, _summary = identity
        titles.setdefault(f"{EVENT_REF_PREFIX}{event_id}", title)
    return titles


def _evidence_title(item: EvidenceItem, titles: dict[str, str]) -> str:
    """证据标题：补搜结果优先用 tool_params，其次事件标题，最后 evidence_id。"""
    raw = item.tool_params.get("title")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    for ref in item.supports_hypothesis_refs:
        title = titles.get(ref)
        if title:
            return title
    return item.evidence_id


def build_writer_payload(state: MorningT1State) -> dict[str, object]:
    """构造给单写者的 prompt payload（只读，不调模型）。

    ``evidence`` 是账本 registry：写者只能从这里挑 ``evidence_id``。
    """
    items = state.evidence.items if state.evidence is not None else []
    titles = _event_title_index(state)
    evidence = [
        {
            "evidence_id": item.evidence_id,
            "source": item.source,
            "title": _evidence_title(item, titles),
            "published_at": item.published_at.isoformat(),
            "quality": item.data_quality,
        }
        for item in items
    ]
    return {
        "report_date": state.report_date,
        "as_of": state.as_of.isoformat(),
        "evidence": evidence,
        "ambiguities": [asdict(ambiguity) for ambiguity in state.ambiguities],
        "sufficiency": [asdict(result) for result in state.sufficiency],
        "previous_review_summary": state.previous_review_summary,
    }


def parse_writer_json(text: str) -> dict[str, object]:
    """解析写者返回的 JSON 文本：容忍 markdown ```json 围栏与首尾空白。

    只接受 JSON 对象（dict）；非法 JSON 或非对象一律 ``ValueError``，避免把
    半截文本当结论写进信封。
    """
    cleaned = text.strip()
    if cleaned.startswith("```"):
        # 去掉开围栏（含 ``json`` 语言标记）与可能的闭围栏
        cleaned = cleaned[3:]
        _head, sep, rest = cleaned.partition("\n")
        if sep:
            cleaned = rest
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[:-3]
    cleaned = cleaned.strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError(f"writer output is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("writer output must be a JSON object")
    return cast(dict[str, object], data)


def _build_scenarios(raw_scenarios: object, ledger_ids: set[str]) -> list[Scenario]:
    """校验并映射写者返回的情景；任何越权引用都显式报错。"""
    if not isinstance(raw_scenarios, list) or not raw_scenarios:
        raise ValueError("T1 writer returned no scenarios")

    scenarios: list[Scenario] = []
    for index, raw in enumerate(raw_scenarios, start=1):
        if not isinstance(raw, dict):
            raise ValueError("T1 writer returned a malformed scenario")
        scenario_id = _text(raw.get("scenario_id")) or f"scenario_{index}"
        label = _text(raw.get("label"))
        if not label:
            raise ValueError("T1 scenario label must be non-empty")
        invalidator = _text(raw.get("invalidator"))
        if not invalidator:
            raise ValueError("T1 scenario invalidator must be non-empty")

        evidence_ids = _dedupe_strings(_string_list(raw.get("evidence_ids")))
        unknown = [eid for eid in evidence_ids if eid not in ledger_ids]
        if unknown:
            raise ValueError(f"T1 writer referenced unknown evidence id: {unknown[0]}")
        # 「无有效情景」只在账本确实没有任何证据时才允许空引用；
        # 有证据时必须引用证据，避免用一个固定 scenario_id 绕过绑定校验。
        if not evidence_ids and (
            scenario_id != _NO_SIGNAL_SCENARIO_ID or ledger_ids
        ):
            raise ValueError("T1 scenario must cite at least one evidence id")

        scenarios.append(
            Scenario(
                scenario_id=scenario_id,
                label=label,
                trigger_conditions=_string_list(raw.get("trigger_conditions")),
                expected_path=_text(raw.get("expected_path")),
                invalidator=invalidator,
                evidence_ids=evidence_ids,
            )
        )
    return scenarios


def _computed_insufficient_evidence(
    sufficiency: list[SufficiencyResult],
) -> list[str]:
    """把确定性充分性判断翻译成显式「证据不足」文案。"""
    return [
        f"{result.event_id} 证据不足：{'；'.join(result.reasons)}"
        for result in sufficiency
        if result.status == "insufficient"
    ]


def build_morning_t1_envelope(
    payload: dict[str, object],
    *,
    state: MorningT1State,
) -> BriefingEnvelope:
    """把写者 payload 校验并装配为晨报信封（失败一律 ``ValueError``）。

    硬约束：情景只能引用账本里已有的 ``evidence_id``；证据不足必须由确定性
    计算结果补齐，不能只靠模型自报。
    """
    if not isinstance(payload, dict):
        raise ValueError("T1 writer payload must be an object")

    ledger_ids = _ledger_ids(state)
    scenarios = _build_scenarios(payload.get("scenarios"), ledger_ids)

    summary = _text(payload.get("summary"))
    headline = _text(payload.get("headline"))
    if not headline:
        first_line = summary.splitlines()[0].strip() if summary else ""
        headline = first_line or _HEADLINE_FALLBACK
    headline = headline[:_HEADLINE_MAX_CHARS]

    invalidators = _string_list(payload.get("invalidators"))
    if not invalidators:
        invalidators = _dedupe_strings([scenario.invalidator for scenario in scenarios])
    if not invalidators:
        raise ValueError("T1 writer produced no invalidators")

    insufficient_evidence = _dedupe_strings(
        _string_list(payload.get("insufficient_evidence"))
        + _computed_insufficient_evidence(state.sufficiency)
    )

    key_event_ids = [
        eid for eid in _string_list(payload.get("key_event_ids")) if eid in ledger_ids
    ]
    scenario_ids = [eid for scenario in scenarios for eid in scenario.evidence_ids]
    evidence_ids = _dedupe_strings(scenario_ids + key_event_ids)

    as_of = datetime.fromisoformat(f"{state.report_date}T08:30:00+08:00")

    return BriefingEnvelope(
        briefing_id=f"briefing_morning:{state.report_date}",
        trading_date=date.fromisoformat(state.report_date),
        profile="briefing_morning",
        as_of=as_of,
        data_cutoff=as_of,
        run_id=f"morning:{state.report_date}",
        parent_judgment_ids=list(state.parent_judgment_ids),
        parent_status=state.parent_status,
        relation=state.relation,
        headline=headline,
        summary=summary,
        evidence_ids=evidence_ids,
        risk_flags=_string_list(payload.get("risk_flags")),
        body=MorningBody(
            overnight_changes=_string_list(payload.get("overnight_changes")),
            today_baseline=_text(payload.get("today_baseline")),
            key_event_ids=key_event_ids,
            style_sector_hypotheses=_string_list(
                payload.get("style_sector_hypotheses")
            ),
            scenarios=scenarios,
            invalidators=invalidators,
            insufficient_evidence=insufficient_evidence,
        ),
        render_targets=["app", "web", "podcast"],
        schema_version="briefing.v1",
    )


class MorningWriterStage:
    """单写者阶段：构造 payload → 调注入 writer → 校验并装配信封。"""

    name = "morning_writer"

    def enabled(self, context: StageContext) -> bool:
        return True

    async def run(self, context: StageContext) -> StageContext:
        state = _t1_state(context)
        writer = context.metadata.get("writer")
        if not callable(writer):
            raise ValueError("morning_writer requires a callable writer")
        write = cast(Writer, writer)

        payload = build_writer_payload(state)
        state.writer_payload = payload

        raw_result: object = await write(payload)
        if not isinstance(raw_result, dict):
            raise ValueError("T1 writer payload must be an object")
        state.envelope = build_morning_t1_envelope(
            cast(dict[str, object], raw_result),
            state=state,
        )
        return context


def _shanghai_now() -> datetime:
    return datetime.now(SHANGHAI)


async def run_morning_t1(
    *,
    report_date: str,
    as_of: datetime,
    event_records: list[dict[str, object]],
    fact_records: list[dict[str, object]] | None = None,
    searcher: Searcher,
    writer: Writer,
    overnight_text: str = "",
    previous_review_summary: str = "",
    parent_judgment_ids: list[str] | None = None,
    parent_status: Literal["ok", "parent_missing"] | None = None,
    relation: ArtifactRelation | None = None,
    deadline: datetime | None = None,
    token_budget: int = 0,
    max_searches: int = 5,
    impact_threshold: int = 4,
    now: Callable[[], datetime] | None = None,
) -> MorningT1Result:
    """跑完整 T1 影子链：5 stages 固定顺序 + 硬截止 + 独立 TokenMeter。

    任何失败/超时都折成 ``MorningT1Result``，不向上抛：影子链永远不能影响
    用户可见晨报。
    """
    clock = now or _shanghai_now
    meter = TokenMeter(name="morning_t1", budget=token_budget)
    state = MorningT1State(
        report_date=report_date,
        as_of=as_of,
        snapshot_id=f"morning:{report_date}",
        event_records=list(event_records),
        fact_records=list(fact_records or []),
        overnight_text=overnight_text,
        previous_review_summary=previous_review_summary,
        parent_judgment_ids=list(parent_judgment_ids or []),
        parent_status=parent_status,
        relation=relation,
    )

    # 截止已过：不跑任何 stage，直接超时返回（tokens 为空账本）
    if deadline is not None and clock() >= deadline:
        return MorningT1Result(
            status="timeout",
            envelope=None,
            state=state,
            error=None,
            tokens=meter.summary(),
        )

    stages: list[Stage] = [
        MorningEvidenceStage(),
        MorningAmbiguityStage(impact_threshold=impact_threshold),
        MorningTargetedSearchStage(max_searches=max_searches),
        MorningSufficiencyLiteStage(),
        MorningWriterStage(),
    ]
    context = StageContext(
        run_id=f"morning:{report_date}",
        profile="briefing_morning",
        as_of=as_of,
        data_cutoff=as_of,
        snapshot_id=f"morning:{report_date}",
        metadata={
            "state": state,
            "searcher": searcher,
            "writer": writer,
            "now": clock,
        },
    )

    previous = current_meter()
    activate(meter)
    try:
        timeout = None if deadline is None else (deadline - clock()).total_seconds()
        await asyncio.wait_for(run_profile(stages, context), timeout=timeout)
    except TimeoutError:
        return MorningT1Result(
            status="timeout",
            envelope=None,
            state=state,
            error=None,
            tokens=meter.summary(),
        )
    except Exception as exc:  # 影子失败不向上抛
        return MorningT1Result(
            status="failed",
            envelope=None,
            state=state,
            error=f"{type(exc).__name__}: {exc}",
            tokens=meter.summary(),
        )
    finally:
        # 恢复外层 meter（没有则清空），保证不污染主链
        if previous is not None:
            activate(previous)
        else:
            deactivate()

    if state.envelope is None:
        return MorningT1Result(
            status="failed",
            envelope=None,
            state=state,
            error="morning_t1 produced no envelope",
            tokens=meter.summary(),
        )
    return MorningT1Result(
        status="ok",
        envelope=state.envelope,
        state=state,
        error=None,
        tokens=meter.summary(),
    )
