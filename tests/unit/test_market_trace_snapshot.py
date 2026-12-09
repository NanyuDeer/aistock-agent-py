"""市场溯源事实快照测试 — 事实与因果分离、来源归一化、现象发现确定性。

TDD RED -> GREEN: 先写失败测试，锁定"事实而非因果"的契约。
"""

import copy
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from aistock_agent.domain.attribution.market_trace_snapshot import (
    MarketTraceSnapshotUnavailable,
    build_market_trace_snapshot,
    build_quick_snapshot,
    normalize_a_share,
)
from aistock_agent.schemas.market_trace import (
    DataReadiness,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
)
from aistock_agent.tools.data.data_client import node_api

# ============================================================================
# 测试 fixtures
# ============================================================================

# Node /internal/market/close-snapshot 返回的完整收盘快照。
# 同时充当 /internal/news/latest 的返回值（因 verbatim 测试用 return_value 统一 mock），
# 故包含 items 键供新闻解析使用。
COMPLETE_CLOSE: dict[str, object] = {
    "schema_version": "1.0",
    "status": "complete",
    "trade_date": "20260719",
    "captured_at": "2026-07-19T07:31:00.000Z",
    "indexes": [
        {
            "ts_code": "000001.SH",
            "name": "上证指数",
            "trade_date": "20260719",
            "close": 3200.0,
            "pct_chg": 0.5,
            "amount": 100000.0,
            "source": "tushare:index_daily",
        },
        {
            "ts_code": "399001.SZ",
            "name": "深证成指",
            "trade_date": "20260719",
            "close": 10500.0,
            "pct_chg": 0.4,
            "amount": 120000.0,
            "source": "tushare:index_daily",
        },
        {
            "ts_code": "399006.SZ",
            "name": "创业板指",
            "trade_date": "20260719",
            "close": 2100.0,
            "pct_chg": 0.3,
            "amount": 50000.0,
            "source": "tushare:index_daily",
        },
        {
            "ts_code": "000300.SH",
            "name": "沪深300",
            "trade_date": "20260719",
            "close": 3800.0,
            "pct_chg": 0.2,
            "amount": 80000.0,
            "source": "tushare:index_daily",
        },
        {
            "ts_code": "000905.SH",
            "name": "中证500",
            "trade_date": "20260719",
            "close": 5500.0,
            "pct_chg": 0.1,
            "amount": 60000.0,
            "source": "tushare:index_daily",
        },
        {
            "ts_code": "000852.SH",
            "name": "中证1000",
            "trade_date": "20260719",
            "close": 6000.0,
            "pct_chg": 0.05,
            "amount": 70000.0,
            "source": "tushare:index_daily",
        },
    ],
    "breadth": {
        "total_count": 5000,
        "advance_count": 2500,
        "decline_count": 2000,
        "flat_count": 500,
        "advance_ratio": 0.5,
        "equal_weight_change_pct": 0.5,
        "median_change_pct": 0.4,
        "source": "tushare:daily",
    },
    "turnover": {
        "amount_yuan": 95_000_000_000,
        "previous_amount_yuan": 90_000_000_000,
        "change_pct": 5.0,
        "source": "tushare:daily",
    },
    "limits": {
        "up_count": 20,
        "down_count": 15,
        "broken_count": 5,
        "highest_board": 3,
    },
    "sectors": {
        "top_gainers": [
            {
                "ts_code": "881101",
                "name": "AI芯片",
                "pct_change": 2.5,
                "net_amount": 1_000_000_000,
                "lead_stock": "寒武纪",
                "company_num": 50,
                "trade_date": "20260719",
            },
        ],
        "top_losers": [
            {
                "ts_code": "881102",
                "name": "房地产",
                "pct_change": -2.0,
                "net_amount": -500_000_000,
                "lead_stock": "万科A",
                "company_num": 80,
                "trade_date": "20260719",
            },
        ],
        "top_inflows": [],
        "top_outflows": [],
    },
    "main_force": {
        "large_and_extra_large_net_yuan": 5_000_000_000,
        "source": "tushare:moneyflow_ths",
    },
    "coverage": {
        "current_daily": {
            "complete": True,
            "reason": "ok",
            "page_count": 5,
            "row_count": 5000,
        },
        "previous_daily": {
            "complete": True,
            "reason": "ok",
            "page_count": 5,
            "row_count": 5000,
        },
    },
    # 同时充当 /internal/news/latest 返回值中的新闻列表
    "items": [
        {
            "title": "央行宣布降准",
            "brief": "中国人民银行决定下调存款准备金率0.5个百分点",
            "url": "https://www.cls.cn/news/1",
            "time": "2020-01-01T00:00:00Z",
        },
    ],
}

GLOBAL_FACT: dict[str, object] = {
    "ticker": "^GSPC",
    "name": "标普500",
    "price": 5500.0,
    "change_pct": 0.36,
    "observed_at": "2026-07-19T07:31:00+00:00",
}

TAVILY_RESULT: dict[str, object] = {
    "results": [
        {
            "title": "美联储维持利率不变",
            "content": "美联储在最新议息会议上决定维持联邦基金利率目标区间不变",
            "url": "https://example.com/fed",
            "published_date": "2020-01-01T00:00:00Z",
        },
    ],
}


def test_snapshot_requires_frozen_phenomenon_discovery() -> None:
    """旧快照不得以缺失 discovery 的形式通过 Pydantic 解析。"""
    payload = MarketTraceSnapshot(
        snapshot_id="trace-test",
        trade_date="2026-07-19",
        captured_at=datetime(2026, 7, 19, tzinfo=UTC),
        a_share={},
        sources={},
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="no_phenomenon",
            primary=None,
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="missing",
                causal_evidence="not_ready",
            ),
            diagnostics=[],
        ),
    ).model_dump(mode="json")
    payload.pop("phenomenon_discovery", None)

    with pytest.raises(ValidationError, match="phenomenon_discovery"):
        MarketTraceSnapshot.model_validate(payload)


# ============================================================================
# Step 1 verbatim 测试 — 事实与证据分离
# ============================================================================


@pytest.mark.asyncio
async def test_snapshot_keeps_facts_and_evidence_separate(mocker):
    mocker.patch.object(node_api, "get", AsyncMock(return_value=COMPLETE_CLOSE))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[GLOBAL_FACT]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value=TAVILY_RESULT,
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert snapshot.trade_date == "2026-07-19"
    assert snapshot.sources["INDEX_000001_SH"].kind == "market_fact"
    assert snapshot.sources["GLOBAL_001"].kind == "market_fact"
    # S13/F2：直采新闻没有首次公开时间（published_at 只认 strict 键），按保守口径
    # 排除并写进 reason；行情事实不受影响（market_fact 仍走 occurred_at 口径）。
    assert "NEWS_001" not in snapshot.sources
    assert "NEWS_001" in snapshot.time_excluded_sources
    assert any("缺首次公开时间" in note for note in snapshot.time_exclusion_notes)
    assert not hasattr(snapshot, "cause")
    # S13/F1：行情现象定义随快照一起冻结（000300 +0.2% vs 等权 +0.5%，同向小差额）
    assert snapshot.market_move is not None
    assert snapshot.market_move.kind == "broad_same_direction"
    assert snapshot.market_move.weight_gap_pct == -0.3


@pytest.mark.asyncio
async def test_snapshot_normalizes_a_share_indexes_without_mutating_node_payload(mocker):
    close_data = copy.deepcopy(COMPLETE_CLOSE)
    indexes = close_data["indexes"]
    assert isinstance(indexes, list)
    indexes.append({"ts_code": "../../invalid", "pct_chg": 9.9})
    original = copy.deepcopy(close_data)
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert close_data == original
    normalized_indexes = snapshot.a_share["indexes"]
    assert isinstance(normalized_indexes, dict)
    assert list(normalized_indexes) == [
        "SH000001",
        "SZ399001",
        "SZ399006",
        "SH000300",
        "SH000905",
        "SH000852",
    ]
    shanghai = normalized_indexes["SH000001"]
    assert shanghai["ts_code"] == "000001.SH"
    assert shanghai["change_pct"] == 0.5
    assert shanghai["source_id"] == "INDEX_000001_SH"
    assert "pct_chg" not in shanghai
    assert "../../invalid" not in normalized_indexes
    assert "INDEX_000001_SH" in snapshot.sources
    assert snapshot.phenomenon_discovery.data_readiness.market_data == "complete"


def test_normalize_a_share_keeps_already_normalized_index_change_pct():
    close_data = {
        "indexes": [
            {
                "ts_code": "000001.SH",
                "change_pct": -1.2,
            }
        ]
    }

    normalized = normalize_a_share(close_data)

    indexes = normalized["indexes"]
    assert isinstance(indexes, dict)
    assert indexes["SH000001"]["change_pct"] == -1.2


def test_normalize_a_share_accepts_legacy_tencent_index_code():
    result = normalize_a_share({"indexes": [{"ts_code": "sh000001", "pct_chg": 0.5}]})

    index = result["indexes"]["SH000001"]
    assert index["ts_code"] == "000001.SH"
    assert index["source_id"] == "INDEX_000001_SH"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "missing_value", "source_id", "missing_field"),
    [
        (
            "turnover",
            {
                "amount_yuan": None,
                "previous_amount_yuan": None,
                "change_pct": None,
                "source": "tushare:daily",
            },
            "TURNOVER_ALL",
            "a_share.turnover",
        ),
        (
            "limits",
            {
                "up_count": None,
                "down_count": None,
                "broken_count": None,
                "highest_board": None,
            },
            "LIMITS_ALL",
            "a_share.limits",
        ),
        (
            "main_force",
            {
                "large_and_extra_large_net_yuan": None,
                "source": "tushare:moneyflow_ths",
            },
            "MAIN_FORCE_ALL",
            "a_share.main_force.large_and_extra_large_net_yuan",
        ),
    ],
)
async def test_snapshot_omits_aggregate_source_without_real_numeric_facts(
    mocker,
    field: str,
    missing_value: dict[str, object],
    source_id: str,
    missing_field: str,
) -> None:
    close_data = copy.deepcopy(COMPLETE_CLOSE)
    indexes = close_data["indexes"]
    assert isinstance(indexes, list)
    for index in indexes:
        assert isinstance(index, dict)
        index["pct_chg"] = 1.2
    close_data["breadth"] = {
        "total_count": 5000,
        "advance_count": 3750,
        "decline_count": 1000,
        "flat_count": 250,
        "advance_ratio": 0.75,
        "source": "tushare:daily",
    }
    close_data["turnover"] = {
        "amount_yuan": 110_000_000_000,
        "previous_amount_yuan": 90_000_000_000,
        "change_pct": 15.0,
        "source": "tushare:daily",
    }
    close_data["limits"] = {
        "up_count": 50,
        "down_count": 10,
        "broken_count": 5,
        "highest_board": 3,
    }
    close_data[field] = missing_value
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert snapshot.phenomenon_discovery.status == "detected"
    primary = snapshot.phenomenon_discovery.primary
    assert primary is not None
    assert source_id not in snapshot.sources
    assert source_id not in primary.fact_ids
    assert missing_field in snapshot.missing_fields


@pytest.mark.asyncio
async def test_snapshot_omits_breadth_source_without_real_numeric_facts(mocker) -> None:
    close_data = copy.deepcopy(COMPLETE_CLOSE)
    indexes = close_data["indexes"]
    assert isinstance(indexes, list)
    for index in indexes:
        assert isinstance(index, dict)
        index["pct_chg"] = 1.5
    close_data["breadth"] = {
        "advance_ratio": None,
        "decline_ratio": None,
        "source": "tushare:daily",
    }
    close_data["turnover"] = {
        "amount_yuan": 110_000_000_000,
        "previous_amount_yuan": 90_000_000_000,
        "change_pct": 15.0,
        "source": "tushare:daily",
    }
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert snapshot.phenomenon_discovery.status == "detected"
    detected = [
        snapshot.phenomenon_discovery.primary,
        *snapshot.phenomenon_discovery.concurrent_phenomena,
    ]
    fact_ids = {fact_id for phenomenon in detected if phenomenon for fact_id in phenomenon.fact_ids}
    assert "BREADTH_ALL" not in snapshot.sources
    assert "BREADTH_ALL" not in fact_ids
    assert "a_share.breadth" in snapshot.missing_fields


@pytest.mark.asyncio
async def test_snapshot_omits_sectors_source_when_all_rankings_are_empty(mocker) -> None:
    close_data = copy.deepcopy(COMPLETE_CLOSE)
    indexes = close_data["indexes"]
    assert isinstance(indexes, list)
    for index in indexes:
        assert isinstance(index, dict)
        index["pct_chg"] = 1.5
    close_data["sectors"] = {
        "top_gainers": [],
        "top_losers": [],
        "top_inflows": [],
        "top_outflows": [],
    }
    close_data["turnover"] = {
        "amount_yuan": 110_000_000_000,
        "previous_amount_yuan": 90_000_000_000,
        "change_pct": 15.0,
        "source": "tushare:daily",
    }
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert snapshot.phenomenon_discovery.status == "detected"
    detected = [
        snapshot.phenomenon_discovery.primary,
        *snapshot.phenomenon_discovery.concurrent_phenomena,
    ]
    fact_ids = {fact_id for phenomenon in detected if phenomenon for fact_id in phenomenon.fact_ids}
    assert "SECTORS_ALL" not in snapshot.sources
    assert "SECTORS_ALL" not in fact_ids
    assert "a_share.sectors" in snapshot.missing_fields


# ============================================================================
# 不可用场景 — Node 返回 None 或 coverage 不完整时立即失败
# ============================================================================


@pytest.mark.asyncio
async def test_snapshot_raises_when_node_returns_none(mocker):
    """Node 返回 None 时抛出 MarketTraceSnapshotUnavailable。"""
    mocker.patch.object(node_api, "get", AsyncMock(return_value=None))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")


@pytest.mark.asyncio
async def test_snapshot_raises_when_status_not_complete(mocker):
    """Node 返回 status 非 complete 时抛出异常。"""
    incomplete = {**COMPLETE_CLOSE, "status": "partial"}
    mocker.patch.object(node_api, "get", AsyncMock(return_value=incomplete))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")


@pytest.mark.asyncio
async def test_snapshot_raises_when_coverage_incomplete(mocker):
    """coverage.current_daily.complete 非 True 时抛出异常。"""
    incomplete = {
        **COMPLETE_CLOSE,
        "coverage": {
            "current_daily": {"complete": False, "reason": "empty"},
            "previous_daily": {"complete": True, "reason": "ok"},
        },
    }
    mocker.patch.object(node_api, "get", AsyncMock(return_value=incomplete))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")


# ============================================================================
# 缺失外部来源 — 进入 missing_fields，不阻塞 A 股事实
# ============================================================================


@pytest.mark.asyncio
async def test_missing_external_sources_go_to_missing_fields(mocker):
    """境外行情、Tavily 结果缺失时进入 missing_fields，不阻塞快照构建。"""
    mocker.patch.object(node_api, "get", AsyncMock(return_value=COMPLETE_CLOSE))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),  # 无境外行情
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},  # 无 Tavily 结果
    )
    snapshot = await build_market_trace_snapshot("2026-07-19")
    assert "global_markets" in snapshot.missing_fields
    assert "tavily_search_1" in snapshot.missing_fields
    assert "tavily_search_2" in snapshot.missing_fields
    # A 股事实仍完整存在
    assert "INDEX_000001_SH" in snapshot.sources
    assert "BREADTH_ALL" in snapshot.sources


# ============================================================================
# 时间过滤 — 发生时间晚于 captured_at 的新闻/检索不得进入快照
# ============================================================================


@pytest.mark.asyncio
async def test_future_news_excluded_from_snapshot(mocker):
    """发生在 captured_at 之后的新闻不得进入快照。"""
    close_with_future_news = {
        **COMPLETE_CLOSE,
        "items": [
            {
                "title": "未来事件",
                "brief": "发生在 captured_at 之后",
                "url": "https://example.com/future",
                "time": "2099-12-31T23:59:59Z",
            },
            {
                "title": "正常事件",
                "brief": "发生在 captured_at 之前",
                "url": "https://example.com/normal",
                "time": "2020-01-01T00:00:00Z",
            },
        ],
    }
    mocker.patch.object(node_api, "get", AsyncMock(return_value=close_with_future_news))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[GLOBAL_FACT]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value=TAVILY_RESULT,
    )
    snapshot = await build_market_trace_snapshot("2026-07-19")
    # 未来事件在归一化阶段就被挡下：既不进 sources，也不进 time_excluded_sources
    assert "NEWS_002" not in snapshot.sources
    assert "NEWS_002" not in snapshot.time_excluded_sources
    # 正常事件被解析出来（NEWS_001），但缺首次公开时间 → 准入阶段排除并留原因
    assert "NEWS_001" not in snapshot.sources
    assert "NEWS_001" in snapshot.time_excluded_sources
    assert any("缺首次公开时间" in note for note in snapshot.time_exclusion_notes)


# ============================================================================
# Task 5 review 修复 — 同时校验 previous_daily.complete + trade_date/report_date 一致性
# ============================================================================


@pytest.mark.asyncio
async def test_snapshot_raises_when_previous_daily_incomplete(mocker):
    """coverage.previous_daily.complete 非 True 时抛出异常。

    Node 当日 facts 必须与 previous_daily 共同完整；只校验 current_daily 会放过
    Node 把"今日已收盘"伪装成 complete、但 previous_daily 仍滞后的场景。
    """
    incomplete = {
        **COMPLETE_CLOSE,
        "coverage": {
            "current_daily": {"complete": True, "reason": "ok"},
            "previous_daily": {"complete": False, "reason": "empty"},
        },
    }
    mocker.patch.object(node_api, "get", AsyncMock(return_value=incomplete))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")


@pytest.mark.asyncio
async def test_snapshot_raises_when_trade_date_mismatches_report_date(mocker):
    """Node trade_date 与 report_date 不一致时降级，不把旧事实写入新日期快照。

    场景：周末/节假日调用时 Node 没有当日数据，trade_date 仍是上一交易日。
    若不严格校验，会把上一交易日的 facts 伪装成"今日"快照写入。
    """
    # Node 返回的 trade_date 是 20260717（上一交易日），但 report_date 是 2026-07-19
    stale = {**COMPLETE_CLOSE, "trade_date": "20260717"}
    mocker.patch.object(node_api, "get", AsyncMock(return_value=stale))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")


@pytest.mark.asyncio
@pytest.mark.parametrize("trade_date", ["20260719", "2026-07-19"])
async def test_snapshot_normalizes_trade_date_for_report_date_check(mocker, trade_date):
    """trade_date 既支持 YYYYMMDD 也支持 YYYY-MM-DD，规范化后与 report_date 比较。"""
    # Node trade_date 支持 YYYYMMDD 和 YYYY-MM-DD；report_date 固定为 YYYY-MM-DD。
    normalized = {
        **COMPLETE_CLOSE,
        "trade_date": trade_date,
    }
    mocker.patch.object(node_api, "get", AsyncMock(return_value=normalized))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    snapshot = await build_market_trace_snapshot("2026-07-19")
    assert snapshot.trade_date == "2026-07-19"
    expected_occurred_at = datetime(2026, 7, 19, tzinfo=UTC)
    for source_id in (
        "INDEX_000001_SH",
        "BREADTH_ALL",
        "TURNOVER_ALL",
        "LIMITS_ALL",
        "MAIN_FORCE_ALL",
        "SECTORS_ALL",
    ):
        assert snapshot.sources[source_id].occurred_at == expected_occurred_at


@pytest.mark.asyncio
async def test_snapshot_date_mismatch_blocks_external_calls(mocker):
    """Node trade_date 与 report_date 不一致时，不调用任何外部数据源。

    场景：周末/节假日调用时 Node 没有当日数据，trade_date 仍是上一交易日。
    修复前：trade_date 校验在 collect_global_market_facts、node 新闻接口和
    Tavily 调用之后才执行，浪费外部 API 配额；修复后：日期不一致时立即抛
    MarketTraceSnapshotUnavailable，不调用任何外部数据源。

    注意：node_api.get("/internal/market/close-snapshot") 仍会被调用一次
    （因为 trade_date 来自 close-snapshot 响应），但不应被调用第二次
    （用于 /internal/news/latest）。

    强断言：旧实现用 side_effect 抛 AssertionError 的 mock 检查 yfinance/Tavily
    未调用，但生产代码 try/except Exception 会吞掉 AssertionError，存在假阳性。
    这里保留 mock 引用，在异常断言后用 assert_not_called() 明确断言。
    """
    stale = {**COMPLETE_CLOSE, "trade_date": "20260717"}
    # 用 side_effect 记录调用顺序；如果日期校验前置，第二次 node_api.get 不应被调用
    node_get_calls: list[str] = []

    async def _node_get_side_effect(path: str, **_kwargs):
        node_get_calls.append(path)
        # 三期起 close-snapshot 调用携带 ?date=，必须用 startswith 匹配，
        # 否则精确匹配永不命中、side_effect 落入 {"items": []} 分支走 status 校验，
        # stale 变死数据、用例实际未覆盖 trade_date 不一致分支（评审 IMP-1）。
        if path.startswith("/internal/market/close-snapshot"):
            return stale
        return {"items": []}

    mocker.patch.object(node_api, "get", side_effect=_node_get_side_effect)

    # 保留 global market 和 Tavily mock 的引用，用于 assert_not_called() 强断言。
    # 不再使用 side_effect 抛 AssertionError，因为生产代码 try/except Exception
    # 会吞掉该异常，导致假阳性。
    global_market_mock = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    tavily_search_mock = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    with pytest.raises(MarketTraceSnapshotUnavailable):
        await build_market_trace_snapshot("2026-07-19")

    # 日期不一致时不得调用任何外部数据源。
    global_market_mock.assert_not_called()
    tavily_search_mock.assert_not_called()
    # 只应调用过 close-snapshot，不应调用 news/latest
    assert node_get_calls == ["/internal/market/close-snapshot?date=2026-07-19"]


@pytest.mark.asyncio
async def test_build_market_trace_snapshot_passes_report_date_to_close_snapshot(mocker):
    """三期：close-snapshot 请求必须携带 ?date=report_date（历史回补按目标交易日）。

    Node /internal/market/close-snapshot?date=YYYY-MM-DD 返回目标交易日快照；
    Python 侧必须把 report_date 透传进查询参数，否则历史回补拿到的仍是
    "最近交易日"而非请求的目标交易日。
    """
    node_get_calls: list[str] = []

    async def _node_get_side_effect(path: str, **_kwargs):
        node_get_calls.append(path)
        if path.startswith("/internal/market/close-snapshot"):
            return COMPLETE_CLOSE
        return {"items": []}

    mocker.patch.object(node_api, "get", side_effect=_node_get_side_effect)
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    assert node_get_calls[0] == "/internal/market/close-snapshot?date=2026-07-19"
    assert snapshot.trade_date == "2026-07-19"


@pytest.mark.asyncio
async def test_snapshot_last_close_fallback_date_mismatch_raises(mocker):
    """三期 C2：close-snapshot 返回 None → last-close 兜底，但兜底数据日与请求日不一致 → fail-loud。

    场景：历史回补（--date）命中非交易日/数据缺失 → Node 409 → last-close 返回
    "最近交易日"数据。若不加校验，快照被盖章为请求日但数据是最近交易日，
    产错日 case 进闭环（评审 C2，IMP-3 守卫死代码根因）。
    修复后必须抛 MarketTraceSnapshotUnavailable，由 provider 抛错 → source_cases
    降级 0 候选，绝不静默产错日 case。
    """
    mocker.patch.object(node_api, "get", AsyncMock(return_value=None))
    # last-close 兜底返回最近交易日（YYYYMMDD 格式，兼容 Node 两种格式之一）
    last_close = {**COMPLETE_CLOSE, "trade_date": "20260813"}
    mocker.patch.object(node_api, "get_last_close_snapshot", AsyncMock(return_value=last_close))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    with pytest.raises(MarketTraceSnapshotUnavailable, match="last-close 兜底数据日"):
        await build_market_trace_snapshot("2026-07-19")


# ============================================================================
# Task 5 review 修复 — snapshot_id 必须支持同日失败后的安全重试
# ============================================================================


@pytest.mark.asyncio
async def test_snapshot_id_includes_captured_at_for_safe_retry(mocker):
    """同日失败后的重试必须产生不同 snapshot_id，避免 facts.json FileExistsError 永久阻断。

    场景：首次 LLM/校验失败后，归档目录已有 trace-{trade_date}-facts.json。
    若 snapshot_id 仅基于 trade_date，重试时 archive_market_trace_snapshot 会抛
    FileExistsError，永久阻断后续重试。修复方案：snapshot_id 包含 captured_at 时间戳，
    不同 captured_at 产生不同 snapshot_id，facts 文件仍不可覆盖但允许同日新建。
    """
    fixed_now_1 = datetime(2026, 7, 19, 7, 31, 0, tzinfo=UTC)
    fixed_now_2 = datetime(2026, 7, 19, 7, 35, 30, tzinfo=UTC)

    mocker.patch.object(node_api, "get", AsyncMock(return_value=COMPLETE_CLOSE))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    real_datetime = datetime
    time_queue = [fixed_now_1, fixed_now_2]

    class _FakeDateTime(real_datetime):
        @classmethod
        def now(cls, tz=None):
            if time_queue:
                return time_queue.pop(0)
            return real_datetime.now(tz)

    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.datetime",
        _FakeDateTime,
    )

    snapshot_1 = await build_market_trace_snapshot("2026-07-19")
    snapshot_2 = await build_market_trace_snapshot("2026-07-19")

    # 同一天 trade_date 必须相同
    assert snapshot_1.trade_date == snapshot_2.trade_date == "2026-07-19"
    # 不同 captured_at 必须产生不同 snapshot_id
    assert snapshot_1.captured_at != snapshot_2.captured_at
    assert snapshot_1.snapshot_id != snapshot_2.snapshot_id
    # snapshot_id 仍以 trace-{trade_date_yyyymmdd}- 开头，便于按日期检索
    assert snapshot_1.snapshot_id.startswith("trace-20260719-")
    assert snapshot_2.snapshot_id.startswith("trace-20260719-")


# ============================================================================
# Quick Snapshot 测试（15:30 腾讯实时行情）
# ============================================================================


@pytest.mark.asyncio
async def test_build_quick_snapshot_success(mocker):
    """quick snapshot 成功构建：Node 返回 quick 数据 + 外部来源正常。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import (
        build_quick_snapshot,
    )

    quick_data: dict[str, object] = {
        "status": "complete",
        "trade_date": "20260730",
        "indexes": [
            {
                "ts_code": "000001.SH",
                "name": "上证指数",
                "close": 3200,
                "pct_chg": 1.2,
                "amount": 3000000000,
            }
        ],
        "breadth": {
            "total_count": 4000,
            "advance_count": 2000,
            "decline_count": 1500,
            "flat_count": 500,
        },
        "coverage": {
            "current_daily": {"complete": False},
            # 编排缺口 #3：quick 改进版硬门槛，previous_daily 需 complete
            "previous_daily": {"complete": True},
        },
    }

    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=quick_data))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_quick_snapshot("2026-07-30")
    assert snapshot.trade_date == "2026-07-30"
    assert snapshot.snapshot_id.startswith("trace-quick-")
    assert snapshot.phenomenon_discovery is not None


@pytest.mark.asyncio
async def test_build_quick_snapshot_raises_when_node_returns_none(mocker):
    """Node quick-snapshot 返回 None 时抛出 MarketTraceSnapshotUnavailable。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import (
        MarketTraceSnapshotUnavailable,
        build_quick_snapshot,
    )

    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=None))

    with pytest.raises(MarketTraceSnapshotUnavailable, match="returned None"):
        await build_quick_snapshot("2026-07-30")


@pytest.mark.asyncio
async def test_build_quick_snapshot_raises_on_trade_date_mismatch(mocker):
    """trade_date 不匹配时抛出异常（需先满足 previous_daily 硬门槛，见编排缺口 #3）。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import (
        MarketTraceSnapshotUnavailable,
        build_quick_snapshot,
    )

    mocker.patch.object(
        node_api,
        "get_quick_snapshot",
        AsyncMock(
            return_value={
                "status": "complete",
                "trade_date": "20260729",
                "indexes": [],
                "breadth": {},
                "coverage": {
                    "current_daily": {"complete": False},
                    "previous_daily": {"complete": True},
                },
            }
        ),
    )

    with pytest.raises(MarketTraceSnapshotUnavailable, match="trade_date"):
        await build_quick_snapshot("2026-07-30")


@pytest.mark.asyncio
async def test_build_quick_snapshot_raises_on_previous_daily_incomplete(mocker):
    """编排缺口 #3（硬门槛 fail-loud）：previous_daily.complete 非 True 即拒绝产片。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import (
        MarketTraceSnapshotUnavailable,
        build_quick_snapshot,
    )

    mocker.patch.object(
        node_api,
        "get_quick_snapshot",
        AsyncMock(
            return_value={
                "status": "complete",
                "trade_date": "20260730",
                "indexes": [],
                "breadth": {},
                "coverage": {
                    "current_daily": {"complete": False},
                    "previous_daily": {"complete": False, "reason": "stale"},
                },
            }
        ),
    )

    with pytest.raises(MarketTraceSnapshotUnavailable, match="previous_daily.complete is not True"):
        await build_quick_snapshot("2026-07-30")


# ============================================================================
# Task 2 — quick availability and source-collection diagnostics
# ============================================================================


def _quick_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "status": "complete",
        "trade_date": "20260730",
        "indexes": [
            {
                "ts_code": "000001.SH",
                "name": "上证指数",
                "close": 3200.0,
                "pct_chg": 1.2,
                "amount": 3_000_000_000,
            }
        ],
        "breadth": {
            "total_count": 10,
            "advance_count": 8,
            "decline_count": 2,
            "flat_count": 0,
            "advance_ratio": 0.8,
        },
        "quick_data_availability": {
            "breadth": {"state": "available"},
            "turnover": {"state": "unavailable", "reason": "prior_day_amount_unavailable"},
            "limits": {
                "state": "partial",
                "available_fields": ["up_count", "down_count"],
                "approximate": True,
            },
            "sectors": {"state": "unavailable", "reason": "provider_empty"},
            "main_force": {"state": "unavailable", "reason": "moneyflow_ths_unavailable"},
        },
        "coverage": {
            "current_daily": {"complete": False},
            # 编排缺口 #3：quick 改进版需校验 coverage.previous_daily.complete==True
            # （Node 用 Tushare 前日填充），故默认桩置 True，否则 build_quick_snapshot fail-loud。
            "previous_daily": {"complete": True},
        },
    }
    payload.update(overrides)
    return payload


def test_snapshot_diagnostics_defaults_preserve_historical_report_parsing() -> None:
    snapshot = MarketTraceSnapshot(
        snapshot_id="trace-legacy",
        trade_date="2026-07-19",
        captured_at=datetime(2026, 7, 19, tzinfo=UTC),
        a_share={},
        sources={},
        missing_fields=[],
        phenomenon_discovery=PhenomenonDiscoveryResult(
            status="no_phenomenon",
            primary=None,
            concurrent_phenomena=[],
            data_readiness=DataReadiness(
                market_data="complete",
                attribution_inputs="missing",
                causal_evidence="not_ready",
            ),
            diagnostics=[],
        ),
    )

    assert snapshot.data_availability == {}
    assert snapshot.collection_status == {}


@pytest.mark.asyncio
async def test_build_quick_snapshot_uses_canonical_breadth_ratio(mocker) -> None:
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=_quick_payload()))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    mocker.patch.object(node_api, "get", AsyncMock(return_value={"items": []}))

    snapshot = await build_quick_snapshot("2026-07-30")

    assert "BREADTH_ALL" in snapshot.sources
    assert "advance_ratio=0.8" in snapshot.sources["BREADTH_ALL"].content
    assert snapshot.data_availability["breadth"].state == "available"


@pytest.mark.asyncio
async def test_build_quick_snapshot_omits_unavailable_zero_placeholder_facts(mocker) -> None:
    quick_data = _quick_payload(
        turnover={"amount_yuan": 0, "previous_amount_yuan": 0, "change_pct": 0},
        limits={"up_count": 0, "down_count": 0, "broken_count": 0, "highest_board": 0},
        main_force={"large_and_extra_large_net_yuan": 0},
        sectors={"top_gainers": [], "top_losers": [], "top_inflows": [], "top_outflows": []},
    )
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=quick_data))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    mocker.patch.object(node_api, "get", AsyncMock(return_value={"items": []}))

    snapshot = await build_quick_snapshot("2026-07-30")

    assert "TURNOVER_ALL" not in snapshot.sources
    assert "MAIN_FORCE_ALL" not in snapshot.sources
    assert "SECTORS_ALL" not in snapshot.sources
    assert "LIMITS_ALL" in snapshot.sources
    assert "approximate=true" in snapshot.sources["LIMITS_ALL"].content
    assert snapshot.data_availability["turnover"].state == "unavailable"
    assert snapshot.data_availability["limits"].state == "partial"


@pytest.mark.asyncio
async def test_snapshot_persists_empty_and_invalid_source_collection_statuses(mocker) -> None:
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=_quick_payload()))
    mocker.patch.object(node_api, "get", AsyncMock(return_value={"items": []}))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        side_effect=[
            {"results": [{"title": "无 URL", "published_date": "2020-01-01T00:00:00Z"}]},
            {"results": []},
        ],
    )

    snapshot = await build_quick_snapshot("2026-07-30")

    assert snapshot.collection_status["global_markets"].model_dump() == {
        "state": "empty",
        "provider": "tencent:quote",
        "item_count": 0,
        "reason": "provider_returned_no_items",
    }
    assert snapshot.collection_status["cls_news"].state == "empty"
    assert snapshot.collection_status["tavily_domestic_policy"].model_dump() == {
        "state": "invalid_for_causality",
        "provider": "tavily",
        "item_count": 1,
        "reason": "items_missing_url",
    }
    assert snapshot.collection_status["tavily_global_risk"].state == "empty"
    # 检索结果本身解析出来了（SEARCH_001），但缺首次公开时间 → 准入阶段排除
    assert "SEARCH_001" not in snapshot.sources
    assert "SEARCH_001" in snapshot.time_excluded_sources


@pytest.mark.asyncio
async def test_quick_partial_limits_preserve_any_declared_numeric_field_and_safe_reason(
    mocker,
) -> None:
    quick_data = _quick_payload(
        limits={"broken_count": 0},
        quick_data_availability={
            "breadth": {"state": "available"},
            "turnover": {
                "state": "unavailable",
                "reason": "Authorization: Bearer secret-token",
            },
            "limits": {
                "state": "partial",
                "available_fields": ["broken_count"],
                "approximate": True,
            },
            "sectors": {"state": "unavailable", "reason": "provider_empty"},
            "main_force": {"state": "unavailable", "reason": "moneyflow_ths_unavailable"},
        },
    )
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=quick_data))
    mocker.patch.object(node_api, "get", AsyncMock(return_value={"items": []}))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_quick_snapshot("2026-07-30")

    assert snapshot.sources["LIMITS_ALL"].content == "broken_count=0, approximate=true"
    assert snapshot.data_availability["limits"].state == "partial"
    assert snapshot.data_availability["turnover"].reason == "provider_reported_unavailable"


@pytest.mark.asyncio
async def test_quick_available_zero_market_observations_remain_facts(mocker) -> None:
    quick_data = _quick_payload(
        turnover={"amount_yuan": 0, "previous_amount_yuan": 0, "change_pct": 0},
        limits={"up_count": 0, "down_count": 0, "broken_count": 0, "highest_board": 0},
        main_force={"large_and_extra_large_net_yuan": 0},
        quick_data_availability={
            "breadth": {"state": "available"},
            "turnover": {"state": "available"},
            "limits": {"state": "available"},
            "sectors": {"state": "unavailable", "reason": "provider_empty"},
            "main_force": {"state": "available"},
        },
    )
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=quick_data))
    mocker.patch.object(node_api, "get", AsyncMock(return_value={"items": []}))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )

    snapshot = await build_quick_snapshot("2026-07-30")

    assert {"TURNOVER_ALL", "LIMITS_ALL", "MAIN_FORCE_ALL"}.issubset(snapshot.sources)
    assert "a_share.turnover" not in snapshot.missing_fields
    assert "a_share.limits" not in snapshot.missing_fields
    assert "a_share.main_force.large_and_extra_large_net_yuan" not in snapshot.missing_fields


# ============================================================================
# Task 3 — morning_forecast 注入 snapshot（成功注入 + 失败降级）
# ============================================================================


@pytest.mark.asyncio
async def test_build_market_trace_snapshot_with_morning_forecast(mocker):
    """snapshot 成功注入 morning_forecast。"""
    from aistock_agent.domain.attribution import market_trace_snapshot as mts
    from aistock_agent.schemas.market_trace import MorningForecast

    mock_forecast = MorningForecast(
        report_date="2026-07-19",
        summary="A股震荡上行",
        major_events=[],
        sectors=[],
        risks=[],
        source_report_id="rpt_001",
    )

    # 复用现有 COMPLETE_CLOSE 作为 close-snapshot + news/latest 共用 mock
    mocker.patch.object(node_api, "get", AsyncMock(return_value=COMPLETE_CLOSE))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=mock_forecast),
    )

    snapshot = await mts.build_market_trace_snapshot("2026-07-19")
    assert snapshot.morning_forecast is not None
    assert snapshot.morning_forecast.summary == "A股震荡上行"
    assert snapshot.morning_forecast.source_report_id == "rpt_001"
    # 成功时不应写入 missing_fields
    assert "morning_forecast" not in snapshot.missing_fields


@pytest.mark.asyncio
async def test_build_market_trace_snapshot_morning_failure_degraded(mocker):
    """morning 提取失败时 snapshot.morning_forecast=None，写入 missing_fields。"""
    from aistock_agent.domain.attribution import market_trace_snapshot as mts

    mocker.patch.object(node_api, "get", AsyncMock(return_value=COMPLETE_CLOSE))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    # extract_morning_forecast 返回 None（报告缺失/提取失败）
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )

    snapshot = await mts.build_market_trace_snapshot("2026-07-19")
    assert snapshot.morning_forecast is None
    assert "morning_forecast" in snapshot.missing_fields


# ============================================================================
# Task 5 — 财联社电报数据源 + 降级到 latest
# ============================================================================


@pytest.mark.asyncio
async def test_build_market_trace_snapshot_with_telegraph(mocker):
    """电报接口成功时，snapshot.sources 含 NEWS_* 来自电报。"""
    from aistock_agent.domain.attribution import market_trace_snapshot as mts

    telegraph_data = {
        "date": "2026-07-19",
        "items": [
            {
                "id": 1,
                "title": "央行降准",
                "content": "内容1",
                "time": "2026-07-19 10:00:00",
                "timestamp": 1752892800,
            },
            {
                "id": 2,
                "title": "美股收涨",
                "content": "内容2",
                "time": "2026-07-19 11:00:00",
                "timestamp": 1752896400,
            },
        ],
        "total": 2,
        "degraded": False,
    }

    async def fake_get(path: str, **_kwargs):
        if "/internal/news/telegraph" in path:
            return telegraph_data
        if "/internal/market/close-snapshot" in path:
            return COMPLETE_CLOSE
        return None

    mocker.patch.object(node_api, "get", AsyncMock(side_effect=fake_get))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    # 避免 morning_forecast 干扰 news 测试
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )

    snapshot = await mts.build_market_trace_snapshot("2026-07-19")
    news_sources = [s for s in snapshot.sources.values() if s.source_id.startswith("NEWS_")]
    # S13/F2：电报两条都被解析出来，但缺首次公开时间 → 全部在准入阶段排除
    assert news_sources == []
    assert {"NEWS_001", "NEWS_002"} <= set(snapshot.time_excluded_sources)
    assert sum("缺首次公开时间" in note for note in snapshot.time_exclusion_notes) == 2


@pytest.mark.asyncio
async def test_build_market_trace_snapshot_telegraph_fallback_to_latest(mocker):
    """电报接口失败时降级到 /internal/news/latest。"""
    from aistock_agent.domain.attribution import market_trace_snapshot as mts

    latest_data = {
        "stockName": "",
        "keyword": "",
        "total": 1,
        "items": [
            {
                "id": 1,
                "title": "最新快讯",
                "content": "内容",
                "time": "2026-07-19 14:00:00",
                "link": "",
            }
        ],
    }

    call_log: list[str] = []

    async def fake_get(path: str, **_kwargs):
        call_log.append(path)
        if "/internal/news/telegraph" in path:
            raise RuntimeError("电报接口不可用")
        if "/internal/news/latest" in path:
            return latest_data
        if "/internal/market/close-snapshot" in path:
            return COMPLETE_CLOSE
        return None

    mocker.patch.object(node_api, "get", AsyncMock(side_effect=fake_get))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        return_value={"results": []},
    )
    # 避免 morning_forecast 干扰 news 测试
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )

    snapshot = await mts.build_market_trace_snapshot("2026-07-19")
    # 验证调用了 telegraph 失败后回退 latest
    assert any("telegraph" in p for p in call_log)
    assert any("latest" in p for p in call_log)
    news_sources = [s for s in snapshot.sources.values() if s.source_id.startswith("NEWS_")]
    assert news_sources == []
    # latest 路径确实产出了证据，只是缺首次公开时间而被准入阶段排除
    assert "NEWS_001" in snapshot.time_excluded_sources


def test_normalize_search_provider_propagates_to_status() -> None:
    """T4：_normalize_search_facts 消费 result 的 provider 键，透传进 status/source。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_search_facts

    src: dict[str, object] = {}
    missing: list[str] = []
    statuses = _normalize_search_facts(
        {
            "results": [{"title": "t", "content": "c", "url": "u"}],
            "provider": "anysearch",
        },
        {"results": [], "provider": "anysearch"},
        src,
        missing,
        datetime.now(UTC),
    )
    assert statuses["tavily_domestic_policy"].provider == "anysearch"
    assert list(src.values())[0].provider == "anysearch"


def test_normalize_search_degraded_state_from_non_tavily_provider() -> None:
    """T4：outcome=degraded 且 provider 非 tavily（doubao failover 命中）→ state=degraded。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_search_facts

    src: dict[str, object] = {}
    missing: list[str] = []
    statuses = _normalize_search_facts(
        {
            "results": [{"title": "t", "content": "c", "url": "u"}],
            "provider": "doubao",
            "outcome": "degraded",
        },
        {"results": [], "provider": "tavily"},
        src,
        missing,
        datetime.now(UTC),
    )
    assert statuses["tavily_domestic_policy"].state == "degraded"
    assert statuses["tavily_domestic_policy"].provider == "doubao"


def test_normalize_search_degraded_guard_tavily_provider_stays_available() -> None:
    """T4 守卫边界：outcome=degraded 但 provider=tavily → state 保持 available。

    degraded 仅标记低质 fallback（非 tavily）；原生 tavily 命中即使声明
    outcome=degraded 也不得降级，保持既有 available 语义。
    """
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_search_facts

    src: dict[str, object] = {}
    missing: list[str] = []
    statuses = _normalize_search_facts(
        {
            "results": [{"title": "t", "content": "c", "url": "u"}],
            "provider": "tavily",
            "outcome": "degraded",
        },
        {"results": [], "provider": "tavily"},
        src,
        missing,
        datetime.now(UTC),
    )
    assert statuses["tavily_domestic_policy"].state == "available"
    assert statuses["tavily_domestic_policy"].provider == "tavily"


@pytest.mark.asyncio
async def test_snapshot_targeted_search_queries_loser_sectors(mocker) -> None:
    """定向搜索增强：领跌板块触发定向事件检索，事件证据并入快照 sources。

    背景（2026-08-28 存储狙击测试）：固定通用 query（'2026-07-16 中国 资本市场
    政策 产业 公告'）搜不到具体产业事件（韩国检方突击搜查存储三巨头），溯源
    agent 止步于板块层。本测试锁定：top_losers 含异动板块时，追加
    '{date} {板块} 板块 下跌 原因' 定向 query，结果以 event_evidence 并入。
    """
    import copy

    from aistock_agent.domain.attribution.market_trace_snapshot import (
        build_market_trace_snapshot,
        node_api,
    )

    close_data = copy.deepcopy(COMPLETE_CLOSE)
    close_data["sectors"] = {
        "top_gainers": [],
        "top_losers": [
            {
                "ts_code": "881xxx",
                "name": "存储芯片",
                "pct_change": -6.5,
                "net_amount": -8_000_000_000,
                "lead_stock": "澜起科技",
                "company_num": 60,
                "trade_date": "20260719",
            },
            {
                "ts_code": "881yyy",
                "name": "先进封装",
                "pct_change": -5.2,
                "net_amount": -5_000_000_000,
                "lead_stock": "长电科技",
                "company_num": 40,
                "trade_date": "20260719",
            },
        ],
        "top_inflows": [],
        "top_outflows": [],
    }
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )

    def fake_search(query, *, topic="news", max_results=5, **kwargs):
        # 定向 query 命中存储事件；固定通用 query 返回空
        if "存储芯片" in query:
            return {
                "results": [
                    {
                        "title": "突发反垄断风暴！全球内存接口芯片三巨头遭韩突击搜查",
                        "content": "韩国检方突击搜查澜起科技、瑞萨电子、Rambus",
                        "url": "https://example.com/raid",
                    }
                ],
                "provider": "anysearch",
                "outcome": "ok",
            }
        return {"results": [], "provider": "anysearch", "outcome": "empty"}

    search_spy = mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        side_effect=fake_search,
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    # 定向 query 必须被调用（含板块名）
    targeted_calls = [
        c for c in search_spy.call_args_list if "存储芯片" in str(c) or "先进封装" in str(c)
    ]
    assert targeted_calls, "应针对领跌板块发起定向搜索"

    # 定向搜索结果以 event_evidence 解析出来（标题含"内存"= 存储事件），
    # 但缺首次公开时间 → 准入阶段排除（S13/F2）；定向检索本身必须照旧发起。
    parsed_titles = [
        s.title for s in snapshot.sources.values() if s.kind == "event_evidence"
    ]
    assert not any("内存" in (title or "") for title in parsed_titles)
    assert any(
        "缺首次公开时间" in note for note in snapshot.time_exclusion_notes
    ), "被排除的定向搜索证据必须留下原因"
    # 快照仍完整（原有市场事实不缺失）
    assert "INDEX_000001_SH" in snapshot.sources


@pytest.mark.asyncio
async def test_snapshot_search_filters_undated_items_in_historical_backfill(mocker) -> None:
    """历史回补（report_date 早于捕获日）：无 published_date 的搜索结果必须过滤。

    2026-08-28 存储狙击测试暴露：通用搜索 query 带 '2026-07-16' 日期，但
    anysearch 返回的近期新闻缺 published_date → occurred_at 兜底为捕获时刻
    （8-28），未来数据防呆（occurred_at > captured_at）判定不了 → 8-28 新闻
    混入 7-16 切片。本测试锁定：目标日早于捕获日时，无时间戳结果直接过滤。
    """
    import copy

    from aistock_agent.domain.attribution.market_trace_snapshot import (
        build_market_trace_snapshot,
        node_api,
    )

    close_data = copy.deepcopy(COMPLETE_CLOSE)
    # sectors 全空 → 不触发定向搜索，隔离出通用搜索的过滤行为
    close_data["sectors"] = {
        "top_gainers": [],
        "top_losers": [],
        "top_inflows": [],
        "top_outflows": [],
    }
    mocker.patch.object(node_api, "get", AsyncMock(side_effect=[close_data, {"items": []}]))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )

    # 通用搜索（tavily_search_1/2）返回"无 published_date 的近期新闻"（8-28 混入场景）
    def fake_search(query, *, topic="news", max_results=5):
        return {
            "results": [
                {
                    "title": "创业板深化改革落地3个月，发生了什么变化？",
                    "content": "发布于捕获日附近的宏观新闻，非目标交易日",
                    "url": "https://example.com/recent-news",
                }
            ],
            "provider": "anysearch",
            "outcome": "ok",
        }

    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        side_effect=fake_search,
    )

    snapshot = await build_market_trace_snapshot("2026-07-19")

    # 无 published_date 的结果不得进入 sources（无法确认是目标日新闻）
    leaked = [s for s in snapshot.sources.values() if "创业板深化改革" in (s.title or "")]
    assert not leaked, "历史回补下无 published_date 的搜索结果应被过滤，而非兜底为捕获日"
    # 市场事实不受影响
    assert "INDEX_000001_SH" in snapshot.sources
