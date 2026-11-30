"""长期事实账本（FACT）的模型层与质量派生。

六类记忆中的 FACT：跨 run 长期保存的事实账本。本模块只做**确定性转换**——
把 A2 短期证据账本（``EvidenceLedger.to_state()`` 产出的 dict 列表）转成
``FactEntry``，并按「来源权威性 + 新鲜度」确定性推导质量 ``quality``。

边界（刻意不做的事）：
- 不调 LLM、不做语义判断（质量是规则算出来的，不是模型自报）；
- 不取数、不联网、不读 settings；
- 不落盘——持久化由后续任务接入 ``common/archiver.py`` 落库通道完成。

粒度 = **一条证据**（每个 ledger entry 的 ``sources[]`` 每一项一条）；结论不在
这里（那是 JUDGMENT，另类记忆）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo

import structlog
from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from aistock_agent.common import archiver
from aistock_agent.common.archiver import read_fact_records

logger = structlog.get_logger()

FactQuality = Literal["high", "medium", "low"]

# 仓库内行情/发布时间口径统一上海（与 ``research.on_demand_search`` 一致），
# 故缺失时区一律按上海补，而不是按 UTC 猜。
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 可推导质量的来源权威性；其余（含未知）一律不猜 → quality=None。
_KNOWN_LEVELS = frozenset({"primary", "reporting", "market_data"})

# 权威性 × 新鲜度 → 质量。reporting 即使在 fresh 也只给 medium：
# 二手报道天然弱于原始来源/行情数据。
_QUALITY_BY_FRESHNESS: dict[str, dict[str, FactQuality]] = {
    "primary": {"fresh": "high", "stale": "medium", "expired": "low"},
    "market_data": {"fresh": "high", "stale": "medium", "expired": "low"},
    "reporting": {"fresh": "medium", "stale": "medium", "expired": "low"},
}


def _ensure_shanghai(value: datetime) -> datetime:
    """naive datetime 按 Asia/Shanghai 补 tzinfo；aware 原样保留。"""
    if value.tzinfo is None:
        return value.replace(tzinfo=_SHANGHAI)
    return value


class FactEntry(BaseModel):
    """一条长期事实（granularity = 一条证据）。

    字段即 provenance 三件套：来源（``source_id``/``provider``/``source_level``）、
    时间（``occurred_at``/``captured_at``）、质量（``quality``）。
    """

    model_config = ConfigDict(extra="forbid")

    fact_id: str
    source_id: str
    provider: str
    source_level: str
    occurred_at: datetime
    captured_at: datetime
    quality: FactQuality | None
    content: str
    query: str | None = None

    @field_validator("occurred_at", "captured_at", mode="after")
    @classmethod
    def _normalize_timezone(cls, value: datetime) -> datetime:
        """时间统一带时区（naive 按上海补，见模块常量说明）。"""
        return _ensure_shanghai(value)


def derive_quality(
    source_level: str,
    *,
    captured_at: datetime,
    as_of: datetime,
    fresh_hours: int = 24,
    stale_hours: int = 72,
) -> FactQuality | None:
    """由来源权威性 + 采集新鲜度确定性推导质量（禁 LLM、禁随机）。

    Args:
        source_level: 来源权威性（primary / reporting / market_data；大小写/空白容忍）
        captured_at: 采集时间
        as_of: 判定基准时刻
        fresh_hours: 新鲜阈值（小时）；``age <= fresh_hours`` 视为 fresh
        stale_hours: 过期阈值（小时）；``fresh_hours < age <= stale_hours`` 视为 stale

    Returns:
        质量等级；未知来源返回 ``None``（不猜）。
    """
    if fresh_hours < 0 or stale_hours < fresh_hours:
        raise ValueError(
            f"非法质量阈值：fresh_hours={fresh_hours}, stale_hours={stale_hours}"
            "（要求 fresh_hours >= 0 且 stale_hours >= fresh_hours）"
        )

    level = source_level.strip().lower()
    if level not in _KNOWN_LEVELS:
        return None

    age_hours = max(
        0.0,
        (_ensure_shanghai(as_of) - _ensure_shanghai(captured_at)).total_seconds() / 3600,
    )
    if age_hours <= fresh_hours:
        freshness = "fresh"
    elif age_hours <= stale_hours:
        freshness = "stale"
    else:
        freshness = "expired"

    return _QUALITY_BY_FRESHNESS[level][freshness]


def _parse_datetime(value: object) -> datetime | None:
    """解析 ISO 时间（支持 ``Z`` 结尾）；缺失或无法解析返回 ``None``。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _make_fact_id(
    *,
    source_id: str,
    occurred_at: datetime,
    captured_at: datetime,
    provider: str,
    content: str,
) -> str:
    """确定性 fact_id：同一输入必得同一 ID（append-only 可回放）。"""
    raw = "\x1f".join(
        [
            source_id,
            occurred_at.isoformat(),
            captured_at.isoformat(),
            provider,
            content,
        ]
    )
    return f"FACT_{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}"


def facts_from_evidence_ledger(
    entries: Sequence[Mapping[str, object]],
    *,
    as_of: datetime,
    fresh_hours: int = 24,
    stale_hours: int = 72,
) -> list[FactEntry]:
    """把 A2 短期证据账本（``EvidenceLedger.to_state()``）转成长期事实列表。

    - 粒度：每个 ledger entry 的 ``sources[]`` 每一项生成一个 ``FactEntry``；
    - ``source_id`` 复刻 A2 的稳定 ID 格式 ``SEARCH_{seq:02d}_{idx:02d}``
      （不改 ``on_demand_search.py``，只在测试里锁死两者一致）；
    - ``occurred_at`` 取 source 的 ``published_at``，``captured_at`` 取 entry 的
      ``searched_at``；任一缺失/无法解析 → 跳过该条并累计 warning（不静默丢）；
    - 返回顺序 = ledger 顺序 × sources 顺序（append-only 可回放）。

    纯函数：不写文件、不读 settings、不调 LLM。
    """
    facts: list[FactEntry] = []
    skipped = 0
    reasons: dict[str, int] = {}

    def _skip(reason: str) -> None:
        nonlocal skipped
        skipped += 1
        reasons[reason] = reasons.get(reason, 0) + 1

    for position, entry in enumerate(entries, start=1):
        # seq 缺失/非 int 时退化为 1-based 下标，保证 source_id 仍可推导
        raw_seq = entry.get("seq")
        seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else position

        raw_tool = entry.get("tool")
        tool = raw_tool if isinstance(raw_tool, str) and raw_tool.strip() else "unknown"
        provider = f"search:{tool}"

        captured_at = _parse_datetime(entry.get("searched_at"))
        if captured_at is None:
            _skip("missing_captured_at")
            continue
        captured_at = _ensure_shanghai(captured_at)

        raw_query = entry.get("query")
        query = raw_query if isinstance(raw_query, str) and raw_query != "" else None

        raw_sources = entry.get("sources")
        if not isinstance(raw_sources, list | tuple):
            _skip("missing_sources")
            continue

        for idx, raw_source in enumerate(raw_sources, start=1):
            if not isinstance(raw_source, Mapping):
                _skip("invalid_source")
                continue

            occurred_at = _parse_datetime(raw_source.get("published_at"))
            if occurred_at is None:
                _skip("missing_published_at")
                continue
            occurred_at = _ensure_shanghai(occurred_at)

            raw_title = raw_source.get("title")
            title = raw_title if isinstance(raw_title, str) and raw_title != "" else "无标题"
            raw_url = raw_source.get("url")
            content = f"{title}｜{raw_url}" if isinstance(raw_url, str) and raw_url else title

            source_id = f"SEARCH_{seq:02d}_{idx:02d}"
            facts.append(
                FactEntry(
                    fact_id=_make_fact_id(
                        source_id=source_id,
                        occurred_at=occurred_at,
                        captured_at=captured_at,
                        provider=provider,
                        content=content,
                    ),
                    source_id=source_id,
                    provider=provider,
                    # 检索结果一律报道类（确定值，不让模型自报权威性）
                    source_level="reporting",
                    occurred_at=occurred_at,
                    captured_at=captured_at,
                    quality=derive_quality(
                        "reporting",
                        captured_at=captured_at,
                        as_of=as_of,
                        fresh_hours=fresh_hours,
                        stale_hours=stale_hours,
                    ),
                    content=content,
                    query=query,
                )
            )

    if skipped:
        logger.warning(
            "facts_from_evidence_ledger_skipped",
            skipped=skipped,
            reasons=reasons,
        )

    return facts


def _validate_fact_records(
    records: Sequence[Mapping[str, object]],
) -> tuple[list[FactEntry], int]:
    """逐条 ``FactEntry.model_validate``；返回（合法条目, 跳过数）。

    单条非法（缺字段/多字段/类型错）只计入 skipped，由调用方汇总 warning，
    不静默丢（与 ``facts_from_evidence_ledger`` 的告警口径一致）。
    """
    facts: list[FactEntry] = []
    skipped = 0
    for record in records:
        try:
            facts.append(FactEntry.model_validate(record))
        except ValidationError:
            skipped += 1
    return facts, skipped


def list_facts(fact_date: str) -> list[FactEntry]:
    """读取某交易日（YYYY-MM-DD）的全部长期事实；文件不存在返回 []。

    返回顺序 = 文件行序（append-only 时间序）。非法日期交给
    ``archiver.read_fact_records`` 抛 ``ValueError``，不在此吞掉。
    """
    records = read_fact_records(fact_date)
    facts, skipped = _validate_fact_records(records)
    if skipped:
        logger.warning(
            "fact_entries_invalid_skipped",
            fact_date=fact_date,
            skipped=skipped,
        )
    return facts


def list_facts_by_source(source_id: str) -> list[FactEntry]:
    """跨所有交易日按 source_id 查事实（按日期升序），供跨期溯源复用。

    遍历 ``FACT_OUTPUT_DIR`` 下按文件名（=日期）升序的 JSONL；异常文件名
    （非严格 YYYY-MM-DD）只 warning 跳过该文件，不中断整体查询。
    返回顺序 = 日期升序 × 文件内序。
    """
    source_id = source_id.strip()
    if not source_id:
        raise ValueError("source_id 不能为空")

    facts: list[FactEntry] = []
    skipped = 0
    for path in sorted(archiver.FACT_OUTPUT_DIR.glob("*.jsonl")):
        try:
            records = read_fact_records(path.stem)
        except ValueError:
            logger.warning("fact_ledger_file_skipped", path=str(path))
            continue
        matched = [r for r in records if r.get("source_id") == source_id]
        valid, bad = _validate_fact_records(matched)
        facts.extend(valid)
        skipped += bad

    if skipped:
        logger.warning(
            "fact_entries_invalid_skipped",
            source_id=source_id,
            skipped=skipped,
        )
    return facts


__all__ = [
    "FactEntry",
    "FactQuality",
    "derive_quality",
    "facts_from_evidence_ledger",
    "list_facts",
    "list_facts_by_source",
]
