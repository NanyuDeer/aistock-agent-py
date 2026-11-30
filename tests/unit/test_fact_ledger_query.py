"""C7/C9：长期事实账本只读查询接口单元测试。

覆盖本次任务包契约：
1. ``list_facts(date)`` 按文件行序返回 ``FactEntry``，字段正确；
2. 无文件 → []；
3. 非法日期（宽松格式 / 路径穿越）→ ``ValueError``；
4. 坏行（archiver 跳过）+ 缺必填字段（facts 跳过）都不影响有效条目；
5. ``list_facts_by_source`` 跨日期命中，顺序为日期升序 × 文件内序；
6. 未知 source_id → []；
7. 空白 source_id → ``ValueError``；
8. 目录不存在 → 两接口均返回 []。
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from aistock_agent.common import archiver
from aistock_agent.memory.facts import FactEntry, list_facts, list_facts_by_source

_DAY_1 = "2026-07-17"
_DAY_2 = "2026-07-18"
_DAY_EMPTY = "2026-07-19"

# 固定带时区时间，断言不随真实时钟漂移。
_OCCURRED_AT = datetime(2026, 7, 17, 6, 0, tzinfo=UTC)
_CAPTURED_AT = datetime(2026, 7, 17, 15, 30, tzinfo=UTC)


def _make_record(
    fact_id: str,
    *,
    source_id: str = "SEARCH_01_01",
) -> dict[str, object]:
    """构造一条完整合法记录（经 FactEntry 序列化为落库 JSON）。"""
    return FactEntry(
        fact_id=fact_id,
        source_id=source_id,
        provider="search:tavily_finance_search",
        source_level="reporting",
        occurred_at=_OCCURRED_AT,
        captured_at=_CAPTURED_AT,
        quality="medium",
        content=f"内容-{fact_id}｜https://example.com/{fact_id}",
        query="央行降准",
    ).model_dump(mode="json")


@pytest.fixture
def fact_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """把 FACT_OUTPUT_DIR 重定向到 tmp_path，隔离真实文件系统。"""
    target = tmp_path / "facts"
    monkeypatch.setattr(archiver, "FACT_OUTPUT_DIR", target)
    return target


# ============================================================================
# 1. list_facts：行序 / 字段
# ============================================================================


def test_list_facts_returns_entries_in_file_order(fact_dir: Path):
    archiver.archive_fact_entries(
        [_make_record("FACT_aaa"), _make_record("FACT_bbb")], report_date=_DAY_1
    )
    archiver.archive_fact_entries([_make_record("FACT_ccc")], report_date=_DAY_2)

    facts = list_facts(_DAY_1)

    assert all(isinstance(f, FactEntry) for f in facts)
    assert [f.fact_id for f in facts] == ["FACT_aaa", "FACT_bbb"]
    first = facts[0]
    assert first.source_id == "SEARCH_01_01"
    assert first.provider == "search:tavily_finance_search"
    assert first.quality == "medium"
    assert first.occurred_at == _OCCURRED_AT
    assert first.captured_at == _CAPTURED_AT
    assert first.query == "央行降准"


# ============================================================================
# 2. 无文件 → []
# ============================================================================


def test_list_facts_missing_file_returns_empty(fact_dir: Path):
    assert list_facts(_DAY_EMPTY) == []


# ============================================================================
# 3. 非法日期
# ============================================================================


@pytest.mark.parametrize("bad_day", ["2026-7-17", "../evil"])
def test_list_facts_rejects_invalid_date(fact_dir: Path, bad_day: str):
    with pytest.raises(ValueError):
        list_facts(bad_day)


# ============================================================================
# 4. 坏行 / 缺必填字段都跳过
# ============================================================================


def test_list_facts_skips_invalid_records(fact_dir: Path):
    archiver.archive_fact_entries(
        [_make_record("FACT_ok"), _make_record("FACT_bad")], report_date=_DAY_1
    )
    path = fact_dir / f"{_DAY_1}.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    # 第二行改为缺必填字段（provider）的合法 JSON；再追加一行坏 JSON。
    missing_field = {k: v for k, v in json.loads(lines[1]).items() if k != "provider"}
    path.write_text(
        "\n".join([lines[0], json.dumps(missing_field, ensure_ascii=False)])
        + "\n{not json\n",
        encoding="utf-8",
    )

    facts = list_facts(_DAY_1)

    assert [f.fact_id for f in facts] == ["FACT_ok"]


# ============================================================================
# 5. list_facts_by_source：跨日期、日期升序
# ============================================================================


def test_list_facts_by_source_across_days_in_date_order(fact_dir: Path):
    archiver.archive_fact_entries(
        [_make_record("FACT_d1", source_id="SEARCH_01_01")], report_date=_DAY_1
    )
    archiver.archive_fact_entries(
        [
            _make_record("FACT_other", source_id="SEARCH_01_02"),
            _make_record("FACT_d2", source_id="SEARCH_01_01"),
        ],
        report_date=_DAY_2,
    )

    facts = list_facts_by_source("SEARCH_01_01")

    assert [f.fact_id for f in facts] == ["FACT_d1", "FACT_d2"]


# ============================================================================
# 6. 未知 source_id → []
# ============================================================================


def test_list_facts_by_source_unknown_returns_empty(fact_dir: Path):
    archiver.archive_fact_entries([_make_record("FACT_d1")], report_date=_DAY_1)

    assert list_facts_by_source("SEARCH_99_99") == []


# ============================================================================
# 7. 空白 source_id → ValueError
# ============================================================================


@pytest.mark.parametrize("blank", ["", "   "])
def test_list_facts_by_source_rejects_blank_source(fact_dir: Path, blank: str):
    with pytest.raises(ValueError):
        list_facts_by_source(blank)


def test_list_facts_by_source_strips_surrounding_whitespace(fact_dir: Path):
    """调用方传入带空白的 source_id 时按去空白后的值匹配（不静默查不到）。"""
    archiver.archive_fact_entries([_make_record("FACT_d1")], report_date=_DAY_1)

    facts = list_facts_by_source("  SEARCH_01_01  ")

    assert [f.fact_id for f in facts] == ["FACT_d1"]


# ============================================================================
# 8. 目录不存在 → 两接口都返回 []
# ============================================================================


def test_missing_directory_returns_empty(fact_dir: Path):
    assert not fact_dir.exists()

    assert list_facts(_DAY_1) == []
    assert list_facts_by_source("SEARCH_01_01") == []
