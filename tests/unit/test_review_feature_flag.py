"""P0 改动 4 单元测试：feature flag 默认值 + _enhance_trace_v4 编排。

flag 的分支判断在 run()/run_review() 内（需完整 mock 链路，放集成测试），
这里验证 flag 默认值 + 编排 helper 的调用顺序与异常降级。
"""

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def test_review_v4_enhancement_defaults_false():
    """feature flag 默认 false（旧链路）。"""
    assert settings.review_v4_enhancement is False


@pytest.mark.asyncio
async def test_enhance_trace_v4_calls_debate_then_judgment(monkeypatch):
    """_enhance_trace_v4 按 debate_gate → judgment_writer 顺序调用。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)

    out = await review_module._enhance_trace_v4(trace, snapshot, None)
    assert calls == ["debate", "judgment"]
    assert out is trace


@pytest.mark.asyncio
async def test_enhance_trace_v4_swallows_errors(monkeypatch):
    """debate_gate 抛异常 → 吞掉并返回原 trace（增强不阻断主链路）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    async def fake_debate(t, s, llm):  # noqa: ARG001
        raise RuntimeError("boom")

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)

    out = await review_module._enhance_trace_v4(trace, snapshot, None)
    assert out is trace
