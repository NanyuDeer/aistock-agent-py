"""C7/C9：长期事实账本落库通道 + review 接线单元测试。

覆盖本次任务包契约：
1. 配置默认值（flag 关闭、质量阈值 24/72）；
2. ``archiver.archive_fact_entries`` 追加写入 / 幂等去重 / 空列表不建文件；
3. 非法日期（宽松格式 / 路径穿越）抛 ``ValueError``；
4. ``archiver.read_fact_records`` 缺文件返回 []、坏行跳过不抛；
5. 写入异常只告警返回 0（持久化是附加动作，不阻断主链路）；
6. ``review._persist_fact_ledger`` 的 flag 开关 / 无账本 / 异常降级；
7. ``run()`` 集成：flag 开启落盘、flag 关闭零回归（无文件）。
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.common import archiver
from aistock_agent.config import settings
from aistock_agent.research.on_demand_search import EvidenceLedger, SearchItem
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

# 判据时刻：2026-07-17 15:30 UTC（与 _make_valid_snapshot 的 captured_at 一致）
_AS_OF = datetime(2026, 7, 17, 15, 30, tzinfo=UTC)
_DAY = "2026-07-17"


def _make_ledger(as_of: datetime = _AS_OF) -> EvidenceLedger:
    """构造一个真实证据账本（一条检索、一条带发布时间的来源）。

    searched_at 显式等于 as_of：保证 quality 落在 fresh/stale 区间内，
    断言不随真实时钟漂移。
    """
    ledger = EvidenceLedger(as_of)
    ledger.record(
        query="央行降准",
        tool="tavily_finance_search",
        items=[
            SearchItem(
                title="央行宣布降准0.5pct",
                content="人民银行决定下调存款准备金率0.5个百分点",
                url="https://example.com/a",
                published_at=datetime(2026, 7, 17, 6, 0, tzinfo=UTC),
            )
        ],
        searched_at=as_of,
    )
    return ledger


def _make_record(fact_id: str = "FACT_0123456789abcdef") -> dict[str, object]:
    return {
        "fact_id": fact_id,
        "source_id": "SEARCH_01_01",
        "provider": "search:tavily_finance_search",
        "source_level": "reporting",
        "occurred_at": "2026-07-17T06:00:00+00:00",
        "captured_at": "2026-07-17T15:30:00+00:00",
        "quality": "medium",
        "content": "央行宣布降准0.5pct｜https://example.com/a",
        "query": "央行降准",
    }


@pytest.fixture
def fact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 FACT_OUTPUT_DIR 重定向到 tmp_path，隔离真实文件系统。"""
    target = tmp_path / "facts"
    monkeypatch.setattr(archiver, "FACT_OUTPUT_DIR", target)
    return target


# ============================================================================
# 1. 配置默认值（零回归前提）
# ============================================================================


def test_fact_ledger_defaults_off():
    """默认关闭：review run 结束不落长期账本（主链路逐字节一致）。"""
    assert settings.review_fact_ledger_enabled is False
    assert settings.fact_quality_fresh_hours == 24
    assert settings.fact_quality_stale_hours == 72


# ============================================================================
# 2. archive_fact_entries：写入 / 幂等 / 空列表
# ============================================================================


def test_archive_fact_entries_writes_one_line(fact_dir: Path):
    written = archiver.archive_fact_entries([_make_record()], report_date=_DAY)

    assert written == 1
    path = fact_dir / f"{_DAY}.jsonl"
    assert path.exists()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    parsed = json.loads(lines[0])
    assert set(parsed) == {
        "fact_id",
        "source_id",
        "provider",
        "source_level",
        "occurred_at",
        "captured_at",
        "quality",
        "content",
        "query",
    }
    assert parsed["fact_id"] == "FACT_0123456789abcdef"
    assert parsed["quality"] == "medium"


def test_archive_fact_entries_is_idempotent_by_fact_id(fact_dir: Path):
    """append-only + 按 fact_id 去重：同一条再写一次返回 0，文件仍 1 行。"""
    record = _make_record()
    assert archiver.archive_fact_entries([record], report_date=_DAY) == 1
    assert archiver.archive_fact_entries([record], report_date=_DAY) == 0

    lines = (fact_dir / f"{_DAY}.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_archive_fact_entries_empty_does_not_create_file(fact_dir: Path):
    assert archiver.archive_fact_entries([], report_date=_DAY) == 0
    assert not (fact_dir / f"{_DAY}.jsonl").exists()


# ============================================================================
# 3. 非法日期
# ============================================================================


@pytest.mark.parametrize("bad_day", ["2026-7-17", "../evil", "2026/07/17", ""])
def test_archive_fact_entries_rejects_invalid_date(fact_dir: Path, bad_day: str):
    with pytest.raises(ValueError):
        archiver.archive_fact_entries([_make_record()], report_date=bad_day)
    assert not list(fact_dir.glob("*.jsonl"))


# ============================================================================
# 4. read_fact_records
# ============================================================================


def test_read_fact_records_missing_file_returns_empty(fact_dir: Path):
    assert archiver.read_fact_records(_DAY) == []


def test_read_fact_records_skips_invalid_lines(fact_dir: Path):
    archiver.archive_fact_entries(
        [_make_record("FACT_a"), _make_record("FACT_b")], report_date=_DAY
    )
    path = fact_dir / f"{_DAY}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write("{not json\n")

    records = archiver.read_fact_records(_DAY)

    assert [r["fact_id"] for r in records] == ["FACT_a", "FACT_b"]


# ============================================================================
# 5. 写入异常不向上抛
# ============================================================================


def test_archive_fact_entries_write_failure_returns_zero(
    fact_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    def _raise_open(self: Path, *args: object, **kwargs: object):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "open", _raise_open)

    assert archiver.archive_fact_entries([_make_record()], report_date=_DAY) == 0


# ============================================================================
# 6. review._persist_fact_ledger：flag 开关 / 无账本 / 异常降级
# ============================================================================


def test_persist_fact_ledger_flag_off_does_not_touch_archive(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", False)

    def _boom(*args: object, **kwargs: object) -> int:
        raise AssertionError("flag 关闭时不得写长期账本")

    monkeypatch.setattr(review_module, "archive_fact_entries", _boom)

    ledger = _make_ledger()
    assert (
        review_module._persist_fact_ledger(ledger, report_date=_DAY, as_of=_AS_OF) == 0
    )


def test_persist_fact_ledger_flags_on_writes_facts(
    fact_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", True)
    ledger = _make_ledger()

    written = review_module._persist_fact_ledger(ledger, report_date=_DAY, as_of=_AS_OF)

    assert written == 1
    records = archiver.read_fact_records(_DAY)
    assert len(records) == 1
    assert records[0]["source_id"] == "SEARCH_01_01"
    assert records[0]["provider"] == "search:tavily_finance_search"
    assert records[0]["quality"] == "medium"


def test_persist_fact_ledger_without_ledger_returns_zero(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", True)
    assert review_module._persist_fact_ledger(None, report_date=_DAY, as_of=_AS_OF) == 0


def test_persist_fact_ledger_exception_is_swallowed(
    fact_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", True)

    def _raise(*args: object, **kwargs: object):
        raise RuntimeError("facts layer exploded")

    monkeypatch.setattr(review_module, "facts_from_evidence_ledger", _raise)

    ledger = _make_ledger()
    assert (
        review_module._persist_fact_ledger(ledger, report_date=_DAY, as_of=_AS_OF) == 0
    )


# ============================================================================
# 7. run() 集成：flag 开落盘，flag 关零回归
# ============================================================================


async def _run_with_stubs(monkeypatch: pytest.MonkeyPatch, ledger: EvidenceLedger) -> dict:
    """按 test_review_on_demand_search 的 mock 组合执行一次 run()。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    async def fake_cached(report_date):  # noqa: ARG001
        return None

    async def fake_build(report_date):  # noqa: ARG001
        return snapshot

    async def fake_entry(llm, snap):  # noqa: ARG001
        return trace, ledger

    async def fake_scene(t, report_date):  # noqa: ARG001
        return None

    async def fake_set_cached(report_date, artifact):  # noqa: ARG001
        return True

    monkeypatch.setattr(review_module, "get_cached_review", fake_cached)
    monkeypatch.setattr(review_module, "build_market_trace_snapshot", fake_build)
    monkeypatch.setattr(
        review_module, "archive_market_trace_snapshot", lambda s: None  # noqa: ARG005
    )
    monkeypatch.setattr(review_module, "_build_trace_llm", lambda: object())
    monkeypatch.setattr(review_module, "_generate_trace_entry", fake_entry)
    monkeypatch.setattr(review_module, "_attach_scene_confirmations", fake_scene)
    monkeypatch.setattr(review_module, "archive_review", lambda *a, **k: True)
    monkeypatch.setattr(review_module, "set_cached_review", fake_set_cached)

    return await review_module.run({"report_date": _DAY, "trigger_source": "user"})


@pytest.mark.asyncio
async def test_run_persists_fact_ledger_when_flag_on(
    fact_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", True)
    ledger = _make_ledger()

    result = await _run_with_stubs(monkeypatch, ledger)

    path = fact_dir / f"{_DAY}.jsonl"
    assert path.exists()
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1
    # 原有回传通道不受影响
    assert result["evidence_ledger"] == ledger.to_state()


@pytest.mark.asyncio
async def test_run_does_not_persist_fact_ledger_when_flag_off(
    fact_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(settings, "review_fact_ledger_enabled", False)
    ledger = _make_ledger()

    result = await _run_with_stubs(monkeypatch, ledger)

    assert not (fact_dir / f"{_DAY}.jsonl").exists()
    assert result["evidence_ledger"] == ledger.to_state()
