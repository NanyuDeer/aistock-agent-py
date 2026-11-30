"""长期事实账本（FACT）模型层与质量派生的单元测试。

覆盖 C7+C9 spec 中本任务包的契约：
1. ``FactEntry`` 正常构造 + ``extra="forbid"``；
2. ``derive_quality`` 质量矩阵（确定性、禁 LLM）；
3. 阈值非法抛 ``ValueError``；
4. naive datetime 按 Asia/Shanghai 补 tzinfo；
5. ``facts_from_evidence_ledger`` 逐条证据转换（source_id / 时间 / provider / content）；
6. 缺失或无法解析的时间 → 跳过并留 warning（不静默丢）；
7. 同一输入生成同一 ``fact_id``（确定性）；
8. 与 A2 ``EvidenceLedger.to_source_records()`` 的 ID 格式一致（锁死契约）。
"""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from aistock_agent.memory import facts as facts_module
from aistock_agent.memory.facts import (
    FactEntry,
    derive_quality,
    facts_from_evidence_ledger,
)
from aistock_agent.research.on_demand_search import EvidenceLedger, SearchItem

# 判据时刻：2026-07-17 20:00 上海（= 12:00 UTC）
_AS_OF = datetime(2026, 7, 17, 12, 0, tzinfo=UTC)


# ============================================================================
# 1. FactEntry 构造与 extra="forbid"
# ============================================================================


def _make_entry(**overrides: object) -> FactEntry:
    base: dict[str, object] = {
        "fact_id": "FACT_0123456789abcdef",
        "source_id": "SEARCH_01_01",
        "provider": "search:tavily_finance_search",
        "source_level": "reporting",
        "occurred_at": datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
        "captured_at": datetime(2026, 7, 17, 0, 0, tzinfo=UTC),
        "quality": "medium",
        "content": "央行降准｜https://example.com/a",
        "query": "降准",
    }
    base.update(overrides)
    return FactEntry(**base)


def test_fact_entry_constructs_with_expected_fields():
    entry = _make_entry()

    assert entry.fact_id == "FACT_0123456789abcdef"
    assert entry.source_id == "SEARCH_01_01"
    assert entry.provider == "search:tavily_finance_search"
    assert entry.source_level == "reporting"
    assert entry.quality == "medium"
    assert entry.query == "降准"


def test_fact_entry_forbids_extra_fields():
    """按 spec 不加 url/confidence 等字段：多传应被 extra="forbid" 拒绝。"""
    with pytest.raises(ValidationError):
        _make_entry(url="https://example.com/a")


# ============================================================================
# 2. quality 矩阵（参数化）
# ============================================================================


@pytest.mark.parametrize(
    ("level", "age_hours", "expected"),
    [
        # fresh (<=24h)
        ("primary", 1, "high"),
        ("market_data", 1, "high"),
        ("reporting", 1, "medium"),
        # stale (24h < age <= 72h)
        ("primary", 48, "medium"),
        ("market_data", 48, "medium"),
        ("reporting", 48, "medium"),
        # expired (>72h)
        ("primary", 100, "low"),
        ("market_data", 100, "low"),
        ("reporting", 100, "low"),
        # 未知来源不猜
        ("blog", 1, None),
        ("", 1, None),
    ],
)
def test_quality_matrix(level: str, age_hours: int, expected: str | None) -> None:
    captured_at = _AS_OF - timedelta(hours=age_hours)

    assert derive_quality(level, captured_at=captured_at, as_of=_AS_OF) == expected


# ============================================================================
# 3. 阈值非法
# ============================================================================


def test_quality_rejects_invalid_thresholds():
    assert derive_quality("primary", captured_at=_AS_OF, as_of=_AS_OF) == "high"
    with pytest.raises(ValueError):
        derive_quality("primary", captured_at=_AS_OF, as_of=_AS_OF, fresh_hours=-1)
    with pytest.raises(ValueError):
        derive_quality(
            "primary", captured_at=_AS_OF, as_of=_AS_OF, fresh_hours=48, stale_hours=24
        )


# ============================================================================
# 4. naive datetime 按上海补 tzinfo
# ============================================================================


def test_fact_entry_assigns_shanghai_tz_for_naive_datetimes():
    entry = _make_entry(
        occurred_at=datetime(2026, 7, 16, 9, 0),
        captured_at=datetime(2026, 7, 17, 8, 0),
    )

    assert entry.occurred_at.tzinfo is not None
    assert entry.captured_at.tzinfo is not None
    # 上海 2026-07-16 09:00 == UTC 01:00
    assert entry.occurred_at.astimezone(UTC) == datetime(2026, 7, 16, 1, 0, tzinfo=UTC)


# ============================================================================
# 5. facts_from_evidence_ledger：一条证据一个 FactEntry
# ============================================================================


def _ledger_state_entry(
    *,
    seq: int = 1,
    tool: str = "tavily_finance_search",
    query: str | None = "降准",
    searched_at: str | None = "2026-07-17T08:00:00+08:00",
    sources: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "seq": seq,
        "query": query,
        "tool": tool,
        "summary": "摘要",
        "sources": sources if sources is not None else [],
        "published_at": None,
        "searched_at": searched_at,
        "excluded_future": 0,
        "excluded_undated": 0,
        "note": "",
    }


def test_facts_one_per_source_with_correct_metadata():
    state = [
        _ledger_state_entry(
            sources=[
                {
                    "title": "央行降准",
                    "url": "https://example.com/a",
                    "published_at": "2026-07-16T09:00:00+08:00",
                },
                {
                    "title": "",
                    "url": None,
                    "published_at": "2026-07-16T10:00:00Z",
                },
            ]
        )
    ]

    facts = facts_from_evidence_ledger(state, as_of=_AS_OF)

    assert [f.source_id for f in facts] == ["SEARCH_01_01", "SEARCH_01_02"]
    # 空标题归一为「无标题」，有 URL 时追加定位符
    assert [f.content for f in facts] == ["央行降准｜https://example.com/a", "无标题"]

    first = facts[0]
    assert first.provider == "search:tavily_finance_search"
    assert first.source_level == "reporting"
    assert first.query == "降准"
    assert first.occurred_at == datetime(2026, 7, 16, 1, 0, tzinfo=UTC)
    assert first.captured_at == datetime(2026, 7, 17, 0, 0, tzinfo=UTC)
    # 12h 的 reporting → medium
    assert first.quality == "medium"


# ============================================================================
# 6. 时间缺失/无法解析 → 跳过并留 warning
# ============================================================================


class _RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, object]]] = []

    def warning(self, event: str, **kwargs: object) -> None:
        self.events.append((event, kwargs))


def test_facts_skip_missing_or_invalid_time_and_log_warning(monkeypatch):
    recorder = _RecordingLogger()
    monkeypatch.setattr(facts_module, "logger", recorder)

    state = [
        # source 缺 published_at
        _ledger_state_entry(
            sources=[{"title": "无发布时间", "url": None, "published_at": None}]
        ),
        # published_at 无法解析
        _ledger_state_entry(
            seq=2,
            sources=[
                {"title": "坏时间", "url": None, "published_at": "not-a-time"}
            ],
        ),
        # entry 缺 searched_at
        _ledger_state_entry(
            seq=3,
            searched_at=None,
            sources=[
                {
                    "title": "有发布时间",
                    "url": None,
                    "published_at": "2026-07-16T09:00:00+08:00",
                }
            ],
        ),
    ]

    facts = facts_from_evidence_ledger(state, as_of=_AS_OF)

    assert facts == []
    assert recorder.events, "跳过证据必须留 warning，不能静默丢"
    _event, kwargs = recorder.events[0]
    assert kwargs["skipped"] == 3
    reasons = kwargs["reasons"]
    assert isinstance(reasons, dict)
    assert set(reasons) == {"missing_published_at", "missing_captured_at"}


# ============================================================================
# 7. fact_id 确定性
# ============================================================================


def test_fact_id_is_deterministic():
    state = [
        _ledger_state_entry(
            sources=[
                {
                    "title": "央行降准",
                    "url": "https://example.com/a",
                    "published_at": "2026-07-16T09:00:00+08:00",
                }
            ]
        )
    ]

    first = facts_from_evidence_ledger(state, as_of=_AS_OF)
    second = facts_from_evidence_ledger(state, as_of=_AS_OF)

    assert first[0].fact_id == second[0].fact_id
    assert first[0].fact_id.startswith("FACT_")


# ============================================================================
# 8. 契约一致性：与 A2 EvidenceLedger 的 source_id 完全一致
# ============================================================================


def test_source_ids_match_evidence_ledger_source_records():
    ledger = EvidenceLedger(_AS_OF)
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        items=[
            SearchItem(
                title="央行降准",
                content="人民银行宣布降准",
                url="https://example.com/a",
                published_at=datetime(2026, 7, 16, 9, 0, tzinfo=UTC),
            ),
            SearchItem(
                title="券商解读",
                content="券商认为利好",
                url="https://example.com/b",
                published_at=datetime(2026, 7, 16, 10, 0, tzinfo=UTC),
            ),
        ],
        searched_at=datetime(2026, 7, 17, 0, 0, tzinfo=UTC),
    )

    facts = facts_from_evidence_ledger(ledger.to_state(), as_of=_AS_OF)
    expected = set(ledger.to_source_records())

    assert {fact.source_id for fact in facts} == expected
    assert len(facts) == len(expected) == 2
