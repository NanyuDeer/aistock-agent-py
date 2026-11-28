"""load_validated_trace 服务层测试（消费端只做结构 + 日期校验）。

校验分工（2026-11-28 起）：
- 语义校验（discovery 重算 / 来源引用 / 选链 / 六阶段链）由**产出方** review
  worker 在生成后与落库前完成（见 review.py 的 validate_trace_against_snapshot）。
- 消费端 load_validated_trace 只做：反序列化、content 结构、status、trade_date 一致性。
  原因：语义校验依赖层2 的 discover_market_phenomenon，工具层不能反向依赖编排层
  （六层原则4）；且产出方已保证，重算一遍不增值。

测试不调用 Redis、Node、LLM 或真实网络；用 NodeApiClient 构造器替身注入 AsyncMock。
"""

from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest

from aistock_agent.tools.data import data_client
from aistock_agent.tools.data.data_client import ReviewReportReadResult
from aistock_agent.tools.data.trace_loader import load_validated_trace


def _completed_report() -> dict[str, object]:
    return {
        "id": "review-20260729",
        "status": "completed",
        "content": {
            "market_trace": {
                "snapshot": {
                    "snapshot_id": "trace-20260729",
                    "trade_date": "2026-07-29",
                    "captured_at": "2026-07-29T07:30:00+00:00",
                    "a_share": {},
                    "sources": {},
                    "missing_fields": ["a_share.indexes"],
                    "phenomenon_discovery": {
                        "status": "insufficient_data",
                        "primary": None,
                        "concurrent_phenomena": [],
                        "data_readiness": {
                            "market_data": "incomplete",
                            "attribution_inputs": "missing",
                            "causal_evidence": "not_ready",
                        },
                        "diagnostics": [],
                    },
                },
                "trace": {
                    "schema_version": "1.1",
                    "attribution_status": "insufficient",
                    "candidates": [],
                    "primary_chain_id": None,
                    "alternative_chain_id": None,
                    "confidence": "low",
                    "unresolved_questions": [],
                },
            },
        },
    }


def _install_client(
    monkeypatch: pytest.MonkeyPatch,
    result: ReviewReportReadResult | None = None,
    error: Exception | None = None,
) -> Mock:
    client = Mock()
    client.get_review_analysis_report = AsyncMock(
        side_effect=error if error is not None else None,
        return_value=result,
    )
    monkeypatch.setattr(data_client, "NodeApiClient", lambda: client)
    return client


@pytest.mark.asyncio
async def test_load_validated_trace_unwraps_completed_report_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _install_client(
        monkeypatch,
        ReviewReportReadResult("found", _completed_report()),
    )

    result = await load_validated_trace("2026-07-29")

    assert result is not None
    snapshot, trace = result
    assert snapshot.trade_date == "2026-07-29"
    assert trace.attribution_status == "insufficient"
    client.get_review_analysis_report.assert_awaited_once_with(date(2026, 7, 29))


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_node_read_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_client(monkeypatch, error=RuntimeError("node unavailable"))

    assert await load_validated_trace("2026-07-29") is None


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_report_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_client(monkeypatch, ReviewReportReadResult("not_found"))

    assert await load_validated_trace("2026-07-29") is None


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_report_not_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未完成报告必须收敛为 None，不能把 status=processing 当有效工件。"""
    report = _completed_report()
    report["status"] = "processing"
    _install_client(monkeypatch, ReviewReportReadResult("found", report))

    assert await load_validated_trace("2026-07-29") is None


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_snapshot_date_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """工件日期与请求日期不一致必须返回 None，不能采纳错日工件。"""
    report = _completed_report()
    report["content"]["market_trace"]["snapshot"]["trade_date"] = "2026-07-28"  # type: ignore[index]
    _install_client(monkeypatch, ReviewReportReadResult("found", report))

    assert await load_validated_trace("2026-07-29") is None


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_content_structure_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """content.market_trace 缺失 → 结构校验拒绝（消费端仍守住结构底线）。

    语义校验交给产出方后，这里专门守住「结构」这一层，防止残缺工件被当成
    合法 trace 消费。
    """
    broken = {"id": "review-x", "status": "completed", "content": {}}
    _install_client(monkeypatch, ReviewReportReadResult("found", broken))

    assert await load_validated_trace("2026-07-29") is None


@pytest.mark.asyncio
async def test_load_validated_trace_returns_none_when_snapshot_model_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """snapshot 反序列化失败（缺必填字段）→ 返回 None，不抛给调用方。"""
    report = _completed_report()
    market_trace = report["content"]["market_trace"]  # type: ignore[index]
    market_trace["snapshot"] = {"trade_date": "2026-07-29"}  # type: ignore[index]

    _install_client(monkeypatch, ReviewReportReadResult("found", report))

    assert await load_validated_trace("2026-07-29") is None
