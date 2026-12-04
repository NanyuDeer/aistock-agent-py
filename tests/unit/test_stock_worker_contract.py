"""stock worker D1 契约：manifest / structured / 影子 / 回放 state / 隔离。

失败预期（实现前）：
- 无 `stock.manifest.yaml` → load_manifest 抛 FileNotFoundError；
- `run` 只返回 final_response，无 structured；
- stock 不在 REPLAY_READY_AGENTS、无 adapter、无 `_build_state` 分支；
- `stock_snapshot` 切片未接线，回放读 /internal/quote 会落到 None 之外的触网风险。
"""

from unittest import mock
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.workers import stock
from aistock_agent.iterate import replay_layer
from aistock_agent.iterate.adapters import CaseSourceSpec, get_adapter, iterable_agent_ids
from aistock_agent.iterate.replay_layer import apply_replay_patches, remove_replay_patches
from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS, _build_state

_TRADE_DATE = "2026-12-01"
_SYMBOL = "600519"


def _ai_text() -> str:
    return (
        "# 贵州茅台（600519）\n\n"
        "## 行情\n收盘上涨 1.2%，量能温和放大。\n\n"
        "## 资金\n主力净流入 2 亿元，短线偏强。"
    )


def _messages() -> list[object]:
    return [
        ToolMessage(
            content="【贵州茅台】最新价: 1500.0 涨跌幅: 1.2%",
            name="get_quote",
            tool_call_id="t1",
        ),
        AIMessage(content=_ai_text()),
    ]


class _FakeAgent:
    def __init__(self, messages: list[object] | None = None, error: Exception | None = None):
        self._messages = messages or []
        self._error = error

    async def ainvoke(self, _payload: object) -> dict[str, object]:
        if self._error is not None:
            raise self._error
        return {"messages": self._messages}


def _patch_agent(monkeypatch: pytest.MonkeyPatch, agent: _FakeAgent) -> None:
    monkeypatch.setattr(stock, "get_deep_think", lambda: object())
    monkeypatch.setattr(stock, "get_tools", lambda *args, **kwargs: [])
    monkeypatch.setattr(stock, "create_react_agent", lambda llm, tools: agent)


def _state() -> dict[str, object]:
    return {"symbol": _SYMBOL, "report_date": _TRADE_DATE, "messages": []}


def test_manifest_declared() -> None:
    manifest = load_manifest("stock")

    assert manifest.id == "stock"
    assert manifest.owner == "高婧雯"
    assert manifest.contracts.output == "ReportArtifact.v1"
    assert manifest.contracts.profile == "stock"
    assert manifest.capabilities["interactive_analysis"] == "INTERACTIVE_ANALYSIS_MODE"
    assert manifest.rollout is not None
    assert manifest.rollout.mode_flag == "INTERACTIVE_ANALYSIS_MODE"
    assert manifest.research_kernel == "none"
    assert manifest.legacy is not None
    assert "graph.nodes.escalate" in manifest.legacy.callers
    assert "agents.registry.stock" in manifest.legacy.callers


@pytest.mark.asyncio
async def test_run_returns_structured_report_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_agent(monkeypatch, _FakeAgent(_messages()))
    monkeypatch.setattr(stock, "_interactive_analysis_mode", lambda: "off")

    result = await stock.run(_state())

    assert result["final_response"] == _ai_text()
    structured = result["structured"]
    assert isinstance(structured, dict)
    assert structured["artifact_id"] == f"report_stock:{_TRADE_DATE}:{_SYMBOL}"
    assert structured["judgment_id"] == f"stock:{_TRADE_DATE}:{_SYMBOL}"
    assert structured["status"] == "ok"
    assert structured["parent_judgment_ids"] == []
    assert structured["parent_status"] == "ok"


@pytest.mark.asyncio
async def test_shadow_written_only_in_shadow_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_agent(monkeypatch, _FakeAgent(_messages()))
    captured: dict[str, object] = {}

    def _fake_write(**kwargs: object) -> str:
        captured.update(kwargs)
        return "archive/stock.json"

    monkeypatch.setattr(stock, "write_run_archive", _fake_write)
    monkeypatch.setattr(stock, "_interactive_analysis_mode", lambda: "shadow")

    await stock.run(_state())

    payload = captured["payload"]
    assert isinstance(payload, dict)
    assert payload["feature_id"] == "stock"
    assert payload["profile"] == "stock"
    assert payload["slot"] is None
    candidate = payload["candidate"]
    assert isinstance(candidate, dict)
    assert candidate["content_type"] == "markdown"
    assert candidate["status"] == "valid"
    assert captured["profile"] == "stock"


@pytest.mark.asyncio
async def test_shadow_not_written_when_off(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_agent(monkeypatch, _FakeAgent(_messages()))
    spy = mock.Mock(return_value="archive/stock.json")
    monkeypatch.setattr(stock, "write_run_archive", spy)
    monkeypatch.setattr(stock, "_interactive_analysis_mode", lambda: "off")

    await stock.run(_state())

    spy.assert_not_called()


@pytest.mark.asyncio
async def test_degraded_path_returns_insufficient(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_agent(monkeypatch, _FakeAgent(error=RuntimeError("boom")))
    monkeypatch.setattr(stock, "_interactive_analysis_mode", lambda: "off")

    result = await stock.run(_state())

    assert result["final_response"] == "个股分析暂时不可用，请稍后重试"
    structured = result["structured"]
    assert isinstance(structured, dict)
    assert structured["status"] == "insufficient"
    assert structured["evidence_ids"] == []


@pytest.mark.asyncio
async def test_missing_symbol_keeps_legacy_prompt() -> None:
    result = await stock.run({"messages": []})

    assert result == {"final_response": "请提供股票代码，例如：分析一下 600519"}


def test_build_state_stock_branch() -> None:
    case = {
        "meta": {
            "trade_date": _TRADE_DATE,
            "stock_row": {"ts_code": _SYMBOL, "name": "贵州茅台"},
        },
        "window_before": {},
    }

    state = _build_state("stock", case)

    assert state["symbol"] == _SYMBOL
    assert state["report_date"] == _TRADE_DATE
    assert state["messages"] == [{"role": "user", "content": "分析个股：贵州茅台(600519)"}]


def test_stock_registered_for_replay() -> None:
    assert "stock" in REPLAY_READY_AGENTS
    assert REPLAY_READY_AGENTS <= set(iterable_agent_ids())

    adapter = get_adapter("stock")
    assert adapter.module_path == "aistock_agent.agents.workers.stock"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "report"
    # T18-D2：产片源 stock_snapshot（观察池逐股冻结 4 类数据 + 个股新闻）
    assert adapter.case_sources == (CaseSourceSpec("stock_snapshot"),)
    assert adapter.data_deps == {}


@pytest.mark.asyncio
async def test_stock_snapshot_slice_isolated_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = {
        "stock_snapshot": {
            "symbol": _SYMBOL,
            "quote": {"名称": "贵州茅台", "最新价": 1500.0},
            "capital_flow": {"netamount": 20000},
            "profit_forecast": {"摘要": "稳增"},
            "performance_report": {"items": []},
        }
    }
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    apply_replay_patches(get_adapter("stock"))
    try:
        from aistock_agent.tools.data.data_client import NodeApiClient, node_api

        with mock.patch.object(
            NodeApiClient,
            "_request",
            new=AsyncMock(side_effect=AssertionError("回放不应触网")),
        ) as request_spy:
            assert await node_api.get(f"/internal/quote/{_SYMBOL}") == snapshot[
                "stock_snapshot"
            ]["quote"]
            assert await node_api.get(f"/internal/flow/{_SYMBOL}") == snapshot[
                "stock_snapshot"
            ]["capital_flow"]
            assert await node_api.get(f"/internal/forecast/{_SYMBOL}") == snapshot[
                "stock_snapshot"
            ]["profit_forecast"]
            assert await node_api.get(
                f"/internal/performance-report/{_SYMBOL}"
            ) == snapshot["stock_snapshot"]["performance_report"]
            # symbol 不匹配 / 切片缺失：fail-closed 返回 None
            assert await node_api.get("/internal/quote/000001") is None
            assert await node_api.get("/internal/quote/") is None
            request_spy.assert_not_called()
    finally:
        remove_replay_patches()


@pytest.mark.asyncio
async def test_stock_write_run_archive_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: {})
    from aistock_agent.agents.workers import stock as stock_module

    with mock.patch.object(stock_module, "write_run_archive", return_value=None) as spy:
        apply_replay_patches(get_adapter("stock"))
        try:
            assert (
                stock_module.write_run_archive(
                    profile="stock",
                    run_id="r",
                    report_date=_TRADE_DATE,
                    payload={},
                )
                is True
            )
            spy.assert_not_called()
        finally:
            remove_replay_patches()
