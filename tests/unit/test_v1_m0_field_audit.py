"""V1-M0 数据与字段审计的断言。

三件事必须可复核：

1. 审计结论能从冻结输入**重新算出来**（不是抄在某份文档里的话）；
2. 真实历史案例的关键缺口能被机器证明（等权涨跌幅缺失、事件类没有首发时间）；
3. 宏观预期链路的「字段存在但不生效」能被列清单对比出来，并尽量对 app-api
   源码做一次交叉核对（仓库不在时自动跳过，不阻断 agent-py 的 CI）。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.attribution.market_move import build_market_move_profile
from aistock_agent.domain.event.event_store import (
    FIRST_PUBLISHED_AT_KEYS,
    PUBLISH_TIME_FALLBACK_KEYS,
    is_yyyymmdd_digits,
    published_at_from_payload,
)
from aistock_agent.domain.top_level.m0_audit import (
    audit_evidence_schema,
    audit_evidence_values,
    audit_macro_pipeline,
    audit_market_move_coverage,
    build_m0_report,
)
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.schemas.top_level_contract import SlotEnvelope
from tests.unit.s13_f2f3_support import FIXTURES, REAL_GROUP

REPO_ROOT = Path(__file__).resolve().parents[2]
BRAIN_V4 = REPO_ROOT / "tests" / "fixtures" / "brain_v4"
M0 = BRAIN_V4 / "v1_m0"
HISTORICAL = REPO_ROOT / "tests" / "fixtures" / "historical_snapshots" / "2025-04-07.json"
APP_API = REPO_ROOT.parent / "aistock-app-api"
MACRO_SERVICE = APP_API / "src" / "modules" / "causal" / "macroExpectationService.ts"


def _real_sources() -> dict[str, SourceRecord]:
    payload = json.loads((FIXTURES / REAL_GROUP / "sources.json").read_text(encoding="utf-8"))
    return {sid: SourceRecord.model_validate(item) for sid, item in payload.items()}


def _real_slot() -> SlotEnvelope:
    return SlotEnvelope.model_validate(
        json.loads((FIXTURES / REAL_GROUP / "slot.json").read_text(encoding="utf-8"))
    )


def _macro() -> dict[str, object]:
    return json.loads((M0 / "macro_expectations_pipeline.json").read_text(encoding="utf-8"))


def _real_profile() -> object:
    raw = json.loads(HISTORICAL.read_text(encoding="utf-8"))
    a_share = {key: raw[key] for key in ("indexes", "breadth", "turnover", "limits", "sectors")}
    a_share["indexes"] = {item["ts_code"]: item for item in raw["indexes"]}
    return build_market_move_profile(a_share, _real_sources(), raw["trade_date"])


def _report() -> dict[str, object]:
    macro = _macro()
    return build_m0_report(
        sources=_real_sources(),
        trade_date=date(2025, 4, 7),
        slot=_real_slot(),
        market_move=_real_profile(),  # type: ignore[arg-type]
        macro_rows=macro["rows"],  # type: ignore[arg-type]
        table_columns=macro["table_columns"],  # type: ignore[arg-type]
        written_columns=macro["written_columns"],  # type: ignore[arg-type]
        read_columns=macro["read_columns"],  # type: ignore[arg-type]
        macro_indicator=str(macro["event"]["indicator"]),  # type: ignore[index]
        macro_period=str(macro["event"]["period"]),  # type: ignore[index]
    )


# ---------------- 审计可复现 ----------------


def test_m0_audit_replays_identically() -> None:
    """冻结的审计结果必须是「算出来的」：重算一遍必须逐字段相同。"""
    frozen = json.loads((M0 / "audit_expected.json").read_text(encoding="utf-8"))
    assert _report() == frozen


# ---------------- 真实案例的字段缺口 ----------------


def test_m0_real_case_field_status() -> None:
    values = audit_evidence_values(_real_sources(), trade_date=date(2025, 4, 7), slot=_real_slot())
    status = {item["field"]: item["status"] for item in values["fields"]}

    assert values["source_count"] == 6
    assert values["market_fact_count"] == 6
    assert values["event_evidence_count"] == 0, "该历史案例只有行情事实，没有带业务时间的事件证据"
    assert status["published_at"] == "missing"
    assert status["source_ref"] == "missing"
    assert status["observed_at"] == "derived"
    assert status["fetched_at"] == "ok"


def test_m0_published_at_field_exists_but_history_is_empty() -> None:
    """源头补齐的现状：字段已在 SourceRecord 上，但历史事件 payload 多无该值。"""
    schema = {item["field"]: item for item in audit_evidence_schema()}
    assert "published_at" in SourceRecord.model_fields
    assert schema["published_at"]["status"] == "partial"
    assert "scraped" not in schema["published_at"]["note"]
    assert schema["source_ref"]["status"] == "missing"


def test_m0_real_history_cannot_be_classified_by_f1() -> None:
    """真实 2025-04-07 快照没有等权/中位涨跌幅：F1 只能给 insufficient_data。"""
    profile = _real_profile()
    assert profile.kind == "insufficient_data"  # type: ignore[attr-defined]
    coverage = audit_market_move_coverage(profile)  # type: ignore[arg-type]
    assert coverage["classifiable"] is False
    assert "equal_weight_change_pct" in coverage["missing_fields"]


def test_m0_fixture_numbers_come_from_real_snapshot() -> None:
    """冻结来源不是编的：关键数值必须与真实历史快照逐项一致。"""
    raw = json.loads(HISTORICAL.read_text(encoding="utf-8"))
    real_index = {item["ts_code"]: item["pct_chg"] for item in raw["indexes"]}
    sources = _real_sources()

    assert f"change_pct={real_index['000300.SH']}" in sources["INDEX_000300_SH"].content
    assert f"change_pct={real_index['000001.SH']}" in sources["INDEX_000001_SH"].content
    assert f"advance={raw['breadth']['advance_count']}" in sources["BREADTH_ALL"].content
    assert f"down_count={raw['limits']['down_count']}" in sources["LIMITS_ALL"].content
    assert f"change_pct={raw['turnover']['change_pct']}" in sources["TURNOVER_ALL"].content
    # 抓取时间也来自真实快照
    assert sources["BREADTH_ALL"].captured_at == datetime.fromisoformat(
        raw["captured_at"].replace("Z", "+00:00")
    )


# ---------------- 预期事件的链路缺口 ----------------


def test_m0_macro_pipeline_blocks_consensus_judgement() -> None:
    macro = _macro()
    report = audit_macro_pipeline(
        macro["rows"],  # type: ignore[arg-type]
        table_columns=macro["table_columns"],  # type: ignore[arg-type]
        written_columns=macro["written_columns"],  # type: ignore[arg-type]
        read_columns=macro["read_columns"],  # type: ignore[arg-type]
    )
    verdict = report["verdict"]
    assert verdict["consensus_admissible"] is False
    assert verdict["first_published_actual_distinguishable"] is False
    assert verdict["surprise_computable"] is False

    fields = {item["field"]: item for item in report["fields"]}
    assert fields["publish_at"]["status"] == "partial"
    assert "写入=无" in fields["publish_at"]["note"]
    assert "读取=无" in fields["publish_at"]["note"]
    assert fields["actual_first_published"]["status"] == "missing"
    assert fields["revision_time"]["status"] == "missing"
    # as_of 截断到小时：同一小时的重复抓取不会被当成多条新信息
    assert fields["same_hour_dedup"]["status"] == "ok"


def test_m0_macro_columns_declare_publish_at_but_paths_drop_it() -> None:
    """建表声明了 publish_at，写入与读取都没带——这就是「字段存在但不生效」。"""
    macro = _macro()
    assert "publish_at" in macro["table_columns"]  # type: ignore[operator]
    assert "publish_at" not in macro["written_columns"]  # type: ignore[operator]
    assert "publish_at" not in macro["read_columns"]  # type: ignore[operator]
    assert not any(
        token in column
        for column in macro["table_columns"]  # type: ignore[union-attr]
        for token in ("revision", "revised", "first_published")
    ), "表里没有任何区分首发值与修订值的列"


@pytest.mark.skipif(not MACRO_SERVICE.exists(), reason="app-api 仓库不在同级目录")
def test_m0_app_api_write_path_ignores_public_date() -> None:
    """交叉核对 app-api 源码：源接口给了 public_date，写入路径没有用它。"""
    text = MACRO_SERVICE.read_text(encoding="utf-8")
    assert "public_date" in text, "上游日历条目应带发布时刻字段"
    # 写入列清单里没有 publish_at
    insert = text.split("INSERT INTO macro_expectations", 1)[1].split("VALUES", 1)[0]
    assert "publish_at" not in insert
    # 读取语句也没有 publish_at
    select = text.split("SELECT DISTINCT ON (indicator)", 1)[1].split("FROM macro_expectations", 1)[0]
    assert "publish_at" not in select


# ---------------- 源头补齐：published_at 的严格字段清单 ----------------


def test_published_at_accepts_timestamp_with_time_of_day() -> None:
    """严格清单里带时分的字段可以解析（时区口径沿用既有惯例）。"""
    assert published_at_from_payload({"published_at": "2026-12-08T05:40:00Z"}) == (
        datetime.fromisoformat("2026-12-08T13:40:00+08:00")
    )
    assert published_at_from_payload({"publish_time": "2026-12-08 13:40:00"}) == (
        datetime.fromisoformat("2026-12-08T13:40:00+08:00")
    )
    assert published_at_from_payload({"published_at": "2026-12-08 13:40"}) == (
        datetime.fromisoformat("2026-12-08T13:40:00+08:00")
    )
    assert published_at_from_payload({"public_date": "2026-12-08 09:30:00"}) == (
        datetime.fromisoformat("2026-12-08T09:30:00+08:00")
    )


def test_public_date_accepts_unix_timestamp() -> None:
    """``public_date`` 是宏观日历的发布时刻：unix 秒与毫秒都要能解析。"""
    assert published_at_from_payload({"public_date": 1765153200}) == (
        datetime.fromtimestamp(1765153200, ZoneInfo("Asia/Shanghai"))
    )
    # 13 位毫秒形式解析成同一时刻
    assert published_at_from_payload({"public_date": 1765153200000}) == (
        datetime.fromtimestamp(1765153200, ZoneInfo("Asia/Shanghai"))
    )
    assert published_at_from_payload({"public_date": "1765153200"}) == (
        datetime.fromtimestamp(1765153200, ZoneInfo("Asia/Shanghai"))
    )


@pytest.mark.parametrize("value", [20261208, "20261208"])
def test_yyyymmdd_digits_are_day_precision_not_timestamp(value: object) -> None:
    """8 位 YYYYMMDD（整数或字符串）是日粒度：返回 None，绝不按 Unix 秒解析。

    按秒解析会落到 1970-08-23，看着「解析成功」其实全错——这类静默错误必须先挡住。
    """
    assert published_at_from_payload({"public_date": value}) is None
    assert published_at_from_payload({"published_at": value}) is None
    assert published_at_from_payload({"publish_time": value}) is None


def test_iso_date_only_is_day_precision() -> None:
    """``YYYY-MM-DD`` 同样只有日粒度：返回 None。"""
    assert published_at_from_payload({"public_date": "2026-12-08"}) is None
    assert published_at_from_payload({"published_at": "2026-12-08"}) is None


def test_yyyymmdd_helper_matches_rule() -> None:
    assert is_yyyymmdd_digits("20261208")
    assert is_yyyymmdd_digits(20261208)
    assert not is_yyyymmdd_digits("1765153200")  # 10 位秒
    assert not is_yyyymmdd_digits("1765153200000")  # 13 位毫秒
    assert not is_yyyymmdd_digits("2026-12-08")
    assert not is_yyyymmdd_digits("2026120")


def test_day_precision_key_does_not_block_precise_key() -> None:
    """同一 payload 里日粒度键被跳过，后面的精确键仍应命中。"""
    payload = {"published_at": 20261208, "publish_time": "2026-12-08 09:30:00"}
    assert published_at_from_payload(payload) == (
        datetime.fromisoformat("2026-12-08T09:30:00+08:00")
    )


@pytest.mark.parametrize("key", ["event_time", "ctime", "ctime_stamp", "create_time", "date"])
def test_loose_time_fields_never_become_published_at(key: str) -> None:
    """这些字段证明不了「向市场公开」：即使带时分也不许进 published_at。"""
    payload = {key: "2026-12-08 13:40:00"}
    assert published_at_from_payload(payload) is None


def test_strict_keys_win_over_loose_keys() -> None:
    """同一 payload 里两者都有时，只取严格清单里的那个。"""
    payload = {
        "published_at": "2026-12-08T09:05:00+08:00",
        "ctime": "2026-12-08 13:40:00",
        "event_time": "2026-12-08 14:00:00",
    }
    assert published_at_from_payload(payload) == datetime.fromisoformat(
        "2026-12-08T09:05:00+08:00"
    )


def test_published_at_returns_none_without_strict_fields() -> None:
    assert published_at_from_payload({"ctime": "2026-12-08"}) is None
    assert published_at_from_payload({"date": "2026-12-08"}) is None
    assert published_at_from_payload({}) is None
    assert published_at_from_payload(None) is None
    assert published_at_from_payload({"published_at": ""}) is None


def test_strict_key_list_is_separate_from_timeline_fallback_list() -> None:
    """两份清单必须分开：宽松清单服务 event_start_time，严格清单服务 published_at。"""
    assert FIRST_PUBLISHED_AT_KEYS == ("published_at", "publish_time", "public_date")
    for loose_key in ("event_time", "ctime", "ctime_stamp", "create_time", "date"):
        assert loose_key not in FIRST_PUBLISHED_AT_KEYS
        assert loose_key in PUBLISH_TIME_FALLBACK_KEYS


def _materialize_record(payload: dict[str, object]) -> object:
    from aistock_agent.domain.event.event_store import EventRecord

    return EventRecord(
        event_id="2026-12-08-abcdef1234567890",
        title="央行开展中期借贷便利操作",
        summary="央行公告开展中期借贷便利操作",
        url="https://example.invalid/news",
        impact_score=5,
        direction="unknown",
        involved_keywords=[],
        source="财联社",
        source_level="A",
        content_hash="abcdef1234567890",
        scrape_at="2026-12-08 09:20:00",
        score_date="2026-12-08",
        payload=payload,
        symbol="",
        stock_name="",
        industry="",
        event_scope="UNKNOWN",
        event_scope_source="rule",
        event_scope_confidence=0.0,
        app_event_id=None,
    )


@pytest.mark.asyncio
async def test_materialize_passes_strict_publish_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """严格清单命中时，物化体带上 publish_time（该列此前从未被写过）。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.config import settings
    from aistock_agent.domain.event.event_scrape_sources import _materialize_event_entity

    monkeypatch.setattr(settings, "event_entity_enabled", True)
    record = _materialize_record({"publish_time": "2026-12-08 09:05:00"})
    with patch(
        "aistock_agent.domain.event.event_scrape_sources.node_api.post_event_entity",
        new=AsyncMock(return_value={"event_id": "EVT-0002"}),
    ) as mocked:
        await _materialize_event_entity(record, "2026-12-08T18:25:00+08:00")  # type: ignore[arg-type]

    body = mocked.call_args.args[0]
    assert body["publish_time"] == "2026-12-08T09:05:00+08:00"
    assert body["event_start_time"] == "2026-12-08T09:05:00+08:00"


@pytest.mark.asyncio
async def test_materialize_keeps_ctime_fallback_but_writes_no_publish_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有 ctime 时：事件时间兜底行为不变，但不能冒充首次公开时间。"""
    from unittest.mock import AsyncMock, patch

    from aistock_agent.config import settings
    from aistock_agent.domain.event.event_scrape_sources import _materialize_event_entity

    monkeypatch.setattr(settings, "event_entity_enabled", True)
    record = _materialize_record({"ctime": "2026-12-08 09:05:00"})
    with patch(
        "aistock_agent.domain.event.event_scrape_sources.node_api.post_event_entity",
        new=AsyncMock(return_value={"event_id": "EVT-0003"}),
    ) as mocked:
        await _materialize_event_entity(record, "2026-12-08T18:25:00+08:00")  # type: ignore[arg-type]

    body = mocked.call_args.args[0]
    # 旧的兜底逻辑保留：event_start_time 仍取 ctime
    assert body["event_start_time"] == "2026-12-08T09:05:00+08:00"
    assert body["time_source"] == "publish_time_fallback"
    assert "publish_time" not in body
    assert body["event_start_time"] == "2026-12-08T09:05:00+08:00"
