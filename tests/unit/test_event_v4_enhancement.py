"""P2 改动 2 单元测试：event C→C+（传导链反证 + 单写者裁决）。

覆盖：
- feature flag 默认 false；
- 传导链反证/单写者裁决 helper 的 prompt 装配与降级；
- run() 在 flag true 时走"反证 + 单写者"链路，false 走旧 investment 链路。
"""

from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.memory.state.schema import AgentState

_MOD = "aistock_agent.agents.workers.event"

STATE: AgentState = {
    "messages": [{"role": "user", "content": "测试事件"}],
    "session_id": "test",
    "user_id": None,
    "favorites": [],
    "intent": "event",
    "symbol": None,
    "tag_code": None,
    "analysis_reports": {"event_source": "https://example.com"},
    "final_response": None,
}


def _understanding() -> dict[str, object]:
    return {"summary": "事件概述", "coreChanges": []}


def _transmission() -> dict[str, object]:
    return {
        "mechanism": "传导机制",
        "variables": [],
        "coreIndustry": {"name": "半导体", "impact": "", "reason": ""},
        "chain": [],
    }


def _investment() -> dict[str, object]:
    return {
        "conclusion": "投资结论",
        "keyPoints": [],
        "focusIndustries": [],
        "opportunities": [],
        "risks": [],
        "rating": "positive",
    }


def _base_mocks(**overrides: object) -> ExitStack:
    defaults: dict[str, object] = {
        "get_cached_event": AsyncMock(return_value=None),
        "_analyze_understanding": AsyncMock(return_value=_understanding()),
        "_analyze_transmission": AsyncMock(return_value=_transmission()),
        "_analyze_history": AsyncMock(return_value=[]),
        "_analyze_investment": AsyncMock(return_value=_investment()),
        "_analyze_transmission_counter": AsyncMock(
            return_value={"counter_points": ["反证1"], "transmission_confidence": "medium"}
        ),
        "_write_investment_judgment": AsyncMock(return_value=_investment()),
        "_generate_podcast": AsyncMock(return_value="A" * 160),
        "persist_event_report": AsyncMock(return_value=True),
        "set_cached_event": AsyncMock(return_value=True),
    }
    defaults.update(overrides)
    stack = ExitStack()
    for name, value in defaults.items():
        stack.enter_context(patch(f"{_MOD}.{name}", value))
    return stack


def test_event_v4_enhancement_defaults_false() -> None:
    """feature flag 默认 false（旧链路）。"""
    from aistock_agent.config import settings

    assert settings.event_v4_enhancement is False


# ────────────────────────── 传导链反证 helper ──────────────────────────


@pytest.mark.asyncio
async def test_transmission_counter_builds_prompt_and_returns_dict() -> None:
    """_analyze_transmission_counter 注入 understanding + transmission 并返回解析结果。"""
    from aistock_agent.agents.workers.event import _analyze_transmission_counter

    captured: dict[str, object] = {}

    async def fake_call(system_prompt: str, user_msg: str, **kwargs: object) -> dict[str, object]:
        captured["system_prompt"] = system_prompt
        captured["user_msg"] = user_msg
        captured["kwargs"] = kwargs
        return {"counter_points": ["反证"], "transmission_confidence": "medium"}

    with patch(f"{_MOD}._call_llm_no_tools", side_effect=fake_call):
        result = await _analyze_transmission_counter(
            {"summary": "概述"}, {"mechanism": "机制"}
        )

    assert result == {"counter_points": ["反证"], "transmission_confidence": "medium"}
    assert "传导机制" not in captured["system_prompt"]  # 注入的是 JSON
    assert '"summary": "概述"' in captured["system_prompt"]
    assert '"mechanism": "机制"' in captured["system_prompt"]
    assert captured["user_msg"] == "对传导链找反证"
    assert captured["kwargs"].get("model") == "flash"


@pytest.mark.asyncio
async def test_transmission_counter_none_on_llm_failure() -> None:
    """反证 LLM 失败 → 返回 None（不阻断主链路）。"""
    from aistock_agent.agents.workers.event import _analyze_transmission_counter

    with patch(f"{_MOD}._call_llm_no_tools", new=AsyncMock(return_value=None)):
        result = await _analyze_transmission_counter({"summary": "x"}, {"mechanism": "y"})

    assert result is None


# ────────────────────────── 单写者裁决 helper ──────────────────────────


@pytest.mark.asyncio
async def test_judgment_writer_builds_prompt_with_counter() -> None:
    """_write_investment_judgment 注入四部分输入（含反证）并返回解析结果。"""
    from aistock_agent.agents.workers.event import _write_investment_judgment

    captured: dict[str, object] = {}

    async def fake_call(system_prompt: str, user_msg: str, **kwargs: object) -> dict[str, object]:
        captured["system_prompt"] = system_prompt
        captured["user_msg"] = user_msg
        return _investment()

    with patch(f"{_MOD}._call_llm_no_tools", side_effect=fake_call):
        result = await _write_investment_judgment(
            {"summary": "概述"},
            {"mechanism": "机制"},
            [{"historyId": "h1"}],
            {"counter_points": ["反证"]},
        )

    assert result == _investment()
    assert '"summary": "概述"' in captured["system_prompt"]
    assert '"mechanism": "机制"' in captured["system_prompt"]
    assert '"historyId": "h1"' in captured["system_prompt"]
    assert '"counter_points": ["反证"]' in captured["system_prompt"]


@pytest.mark.asyncio
async def test_judgment_writer_none_on_llm_failure() -> None:
    """单写者裁决 LLM 失败 → 返回 None（调用方回退旧 investment）。"""
    from aistock_agent.agents.workers.event import _write_investment_judgment

    with patch(f"{_MOD}._call_llm_no_tools", new=AsyncMock(return_value=None)):
        result = await _write_investment_judgment(None, None, None, None)

    assert result is None


# ────────────────────────── run() 链路分流 ──────────────────────────


@pytest.mark.asyncio
async def test_run_flag_false_uses_old_investment_path(monkeypatch) -> None:
    """flag false（默认）→ 走旧 _analyze_investment，不触发反证/单写者，且不留 counter 字段。"""
    from aistock_agent.agents.workers.event import run
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "event_v4_enhancement", False)
    counter = AsyncMock(return_value={"counter_points": ["反证"]})
    judgment = AsyncMock(return_value=_investment())
    investment = AsyncMock(return_value=_investment())

    with _base_mocks(
        _analyze_transmission_counter=counter,
        _write_investment_judgment=judgment,
        _analyze_investment=investment,
    ):
        result = await run(STATE)

    reports = result["analysis_reports"]
    assert reports["event_generated"] is True
    counter.assert_not_awaited()
    judgment.assert_not_awaited()
    investment.assert_awaited_once()
    assert "event_transmission_counter" not in reports


@pytest.mark.asyncio
async def test_run_flag_true_uses_counter_and_judgment(monkeypatch) -> None:
    """flag true → 走传导链反证 + 单写者裁决，旧 investment 不被调用，counter 留痕。"""
    from aistock_agent.agents.workers.event import run
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "event_v4_enhancement", True)
    counter = AsyncMock(
        return_value={"counter_points": ["反证1"], "transmission_confidence": "medium"}
    )
    judgment = AsyncMock(return_value=_investment())
    investment = AsyncMock(return_value=_investment())

    with _base_mocks(
        _analyze_transmission_counter=counter,
        _write_investment_judgment=judgment,
        _analyze_investment=investment,
    ):
        result = await run(STATE)

    reports = result["analysis_reports"]
    assert reports["event_generated"] is True
    counter.assert_awaited_once()
    judgment.assert_awaited_once()
    investment.assert_not_awaited()
    assert reports["event_transmission_counter"] == {
        "counter_points": ["反证1"],
        "transmission_confidence": "medium",
    }


@pytest.mark.asyncio
async def test_run_flag_true_judgment_failure_falls_back(monkeypatch) -> None:
    """flag true 但单写者裁决失败 → 回退旧 _analyze_investment（不因增强而降级为失败）。"""
    from aistock_agent.agents.workers.event import run
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "event_v4_enhancement", True)
    counter = AsyncMock(return_value={"counter_points": ["反证1"]})
    judgment = AsyncMock(return_value=None)
    investment = AsyncMock(return_value=_investment())

    with _base_mocks(
        _analyze_transmission_counter=counter,
        _write_investment_judgment=judgment,
        _analyze_investment=investment,
    ):
        result = await run(STATE)

    reports = result["analysis_reports"]
    assert reports["event_generated"] is True
    counter.assert_awaited_once()
    judgment.assert_awaited_once()
    investment.assert_awaited_once()  # 回退调用旧投资建议
