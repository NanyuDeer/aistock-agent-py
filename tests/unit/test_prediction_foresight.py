"""P2 改动 6 单元测试：prediction 改造为「预见 agent」（多轮 ReAct + 自由选工具）。

覆盖：
- feature flag 默认 false；
- flag false 走旧单次推理（不触发 _run_foresight_agent）；
- flag true 走多轮 ReAct（_run_foresight_agent）并复用 PredictionResult 解析；
- _run_foresight_agent 装配 create_react_agent + advisor 工具 + 提取最终 AIMessage；
- 新提示词定位"长远眼光 + 按需搜索"（不再禁止调用工具）。
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from aistock_agent.config import settings
from aistock_agent.domain.prediction.prediction_service import (
    PredictionRunResult,
    _run_foresight_agent,
    run_predict,
)
from aistock_agent.schemas.market_trace import (
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
)
from tests.unit.test_prediction_service import (
    _VALID_LLM_JSON,
    _make_snapshot,
    _make_trace,
)


def _snapshot_with_severity(severity: str) -> MarketTraceSnapshot:
    """构造 primary.severity 指定值的 snapshot（不改 _make_snapshot 原语义）。"""
    snap = _make_snapshot()
    discovery = snap.phenomenon_discovery
    assert discovery.primary is not None
    primary = discovery.primary.model_copy(update={"severity": severity})
    new_discovery = PhenomenonDiscoveryResult.model_copy(
        discovery, update={"primary": primary}
    )
    return snap.model_copy(update={"phenomenon_discovery": new_discovery})


def _snapshot_without_phenomenon() -> MarketTraceSnapshot:
    """构造 no_phenomenon（primary=None）的 snapshot。"""
    snap = _make_snapshot()
    new_discovery = PhenomenonDiscoveryResult.model_copy(
        snap.phenomenon_discovery,
        update={"status": "no_phenomenon", "primary": None, "concurrent_phenomena": []},
    )
    return snap.model_copy(update={"phenomenon_discovery": new_discovery})


def test_prediction_foresight_enabled_defaults_false() -> None:
    """feature flag 默认 false（旧链路）。"""
    assert settings.prediction_foresight_enabled is False


def test_foresight_prompt_encourages_search_not_forbids_tools() -> None:
    """预见 agent 提示词：鼓励按需搜索，且不再写"禁止调用工具"。"""
    from aistock_agent.prompts.workers.prediction import (
        PREDICTION_FORESIGHT_PROMPT,
        PREDICTION_PROMPT,
    )

    assert "禁止补充外部事实、调用工具" not in PREDICTION_FORESIGHT_PROMPT
    assert "按需" in PREDICTION_FORESIGHT_PROMPT
    assert "长远眼光" in PREDICTION_FORESIGHT_PROMPT
    assert "趋势" in PREDICTION_FORESIGHT_PROMPT and "暂时" in PREDICTION_FORESIGHT_PROMPT
    # 旧链路提示词保持不变（flag false 零回归）
    assert "禁止补充外部事实、调用工具" in PREDICTION_PROMPT


@pytest.mark.asyncio
async def test_run_predict_flag_false_uses_single_shot(monkeypatch) -> None:
    """flag false（默认）→ 旧单次推理（get_deep_think.ainvoke），不触发 _run_foresight_agent。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", False)
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
    ), patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight:
        result = await run_predict(_make_trace(), _make_snapshot())

    assert isinstance(result, PredictionRunResult)
    assert result.status == "ok"
    llm.ainvoke.assert_awaited_once()
    foresight.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_predict_flag_true_uses_foresight_agent(monkeypatch) -> None:
    """flag true → 走 _run_foresight_agent（多轮 ReAct），旧单次推理不触发，结果正常解析。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    with patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight, patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think"
    ) as llm_factory:
        result = await run_predict(_make_trace(), _make_snapshot())

    assert result.status == "ok"
    assert result.prediction is not None
    assert result.prediction.prediction_status == "confirmed"
    foresight.assert_awaited_once()
    # 旧单次推理路径（get_deep_think）在 flag true 下不应触发
    llm_factory.assert_not_called()


@pytest.mark.asyncio
async def test_run_foresight_agent_builds_react_agent_and_extracts_final_message() -> None:
    """_run_foresight_agent：装配 create_react_agent(advisor 工具) + 提取最后一条 AI 消息文本。"""
    final_ai = AIMessage(content='{"ok": true}')
    messages = [
        SystemMessage(content="sys"),
        HumanMessage(content="human"),
        AIMessage(content=""),  # 中间空 AI 消息（ReAct 工具调用间隙）
        final_ai,
    ]
    fake_agent = AsyncMock()
    fake_agent.ainvoke.return_value = {"messages": messages}

    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=MagicMock()
    ), patch(
        "langgraph.prebuilt.create_react_agent", return_value=fake_agent
    ) as create_agent, patch(
        "aistock_agent.tools.registry.get_tools", return_value=["tool-1"]
    ) as get_tools_mock:
        result = await _run_foresight_agent("sys_prompt", "human_content")

    assert result == '{"ok": true}'
    create_agent.assert_called_once()
    get_tools_mock.assert_called_once_with("advisor")
    # 输入消息包含 system + human 原文
    invoked = fake_agent.ainvoke.call_args.args[0]["messages"]
    assert invoked[0].content == "sys_prompt"
    assert invoked[1].content == "human_content"


@pytest.mark.asyncio
async def test_run_foresight_agent_returns_empty_when_no_ai_message() -> None:
    """ReAct 无 AI 消息（异常）→ 返回空串（由调用方归类 parse_failed，不抛异常）。"""
    fake_agent = AsyncMock()
    fake_agent.ainvoke.return_value = {"messages": [SystemMessage(content="sys")]}

    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=MagicMock()
    ), patch("langgraph.prebuilt.create_react_agent", return_value=fake_agent), patch(
        "aistock_agent.tools.registry.get_tools", return_value=[]
    ):
        result = await _run_foresight_agent("sys", "human")

    assert result == ""


def test_foresight_search_gate_defaults() -> None:
    """D15：量级门槛默认关闭（保持现状无条件搜索），阈值默认 high。"""
    assert settings.foresight_search_gate_enabled is False
    assert settings.foresight_search_gate_min_severity == "high"


@pytest.mark.asyncio
async def test_gate_on_severity_high_uses_foresight_agent(monkeypatch) -> None:
    """gate on + severity high → 重大事件走 ReAct 搜索（不触发单次推理）。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_enabled", True)
    with patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight, patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think"
    ) as llm_factory:
        result = await run_predict(_make_trace(), _snapshot_with_severity("high"))

    assert result.status == "ok"
    foresight.assert_awaited_once()
    llm_factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("severity", ["low", "medium"])
async def test_gate_on_minor_phenomenon_uses_single_shot(
    monkeypatch, severity: str
) -> None:
    """gate on + severity low/medium → 非重大事件：单次推理，不搜索，但复用预见 prompt。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_enabled", True)
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
    ), patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight:
        result = await run_predict(_make_trace(), _snapshot_with_severity(severity))

    assert result.status == "ok"
    llm.ainvoke.assert_awaited_once()
    foresight.assert_not_awaited()
    messages = llm.ainvoke.call_args.args[0]
    system_messages = [m for m in messages if isinstance(m, SystemMessage)]
    assert system_messages
    assert "长远眼光" in system_messages[0].content


@pytest.mark.asyncio
async def test_gate_on_no_phenomenon_uses_single_shot(monkeypatch) -> None:
    """gate on + no_phenomenon（primary=None）→ 单次推理，不搜索。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_enabled", True)
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
    ), patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight:
        result = await run_predict(_make_trace(), _snapshot_without_phenomenon())

    assert result.status == "ok"
    llm.ainvoke.assert_awaited_once()
    foresight.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_off_severity_low_still_uses_foresight_agent(monkeypatch) -> None:
    """gate off（默认）→ 零回归：即使 severity low 也走 ReAct 搜索。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_enabled", False)
    with patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight, patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think"
    ) as llm_factory:
        result = await run_predict(_make_trace(), _snapshot_with_severity("low"))

    assert result.status == "ok"
    foresight.assert_awaited_once()
    llm_factory.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(("severity", "expect_search"), [("medium", True), ("low", False)])
async def test_gate_min_severity_medium(
    monkeypatch, severity: str, expect_search: bool
) -> None:
    """阈值调成 medium：medium 及以上搜索，low 仍走单次推理。"""
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_enabled", True)
    monkeypatch.setattr(settings, "foresight_search_gate_min_severity", "medium")
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
    ), patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=_VALID_LLM_JSON),
    ) as foresight:
        result = await run_predict(_make_trace(), _snapshot_with_severity(severity))

    assert result.status == "ok"
    if expect_search:
        foresight.assert_awaited_once()
        llm.ainvoke.assert_not_awaited()
    else:
        foresight.assert_not_awaited()
        llm.ainvoke.assert_awaited_once()
