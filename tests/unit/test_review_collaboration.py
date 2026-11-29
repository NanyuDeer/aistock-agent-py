"""P3 review 协作接入单元测试：_maybe_collaborate 编排 + _enhance_trace_v4 分档位接入。"""

import pytest

from aistock_agent.agents.workers import review as review_module
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def _set_status(trace, candidate_id: str, status: str):
    for c in trace.candidates:
        if c.id == candidate_id:
            c.status = status
    return trace


@pytest.mark.asyncio
async def test_maybe_collaborate_returns_trace_when_tier_below_2(monkeypatch):
    """冲突不足（weak 竞争，阈值 1.0）→ 档位 1，不 spawn，直接返回原 trace。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    trace.confidence = "medium"  # 压掉 tier3（避免 impact=high + confidence=high）
    called = False

    async def fake_run_collab(*args, **kwargs):  # noqa: ARG001
        nonlocal called
        called = True
        return args[0]

    monkeypatch.setattr(review_module, "run_collaboration", fake_run_collab)

    out = await review_module._maybe_collaborate(trace, snapshot, None)
    assert out is trace
    assert called is False


@pytest.mark.asyncio
async def test_maybe_collaborate_spawns_when_tie(monkeypatch):
    """并列 supported（conflict=1.0）→ 档位 2，spawn 并行 analyst。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    trace.confidence = "medium"  # 压掉 tier3，让 conflict 决定档位 2
    assert trace.alternative_chain_id is not None
    _set_status(trace, trace.alternative_chain_id, "supported")
    captured_tier = []

    async def fake_run_collab(t, s, llm, *, tier, model=None, n_analysts=None):  # noqa: ARG001
        captured_tier.append(tier)
        return t

    monkeypatch.setattr(review_module, "run_collaboration", fake_run_collab)

    await review_module._maybe_collaborate(trace, snapshot, None)
    assert captured_tier == [2]


@pytest.mark.asyncio
async def test_maybe_collaborate_tier3_on_high_impact_high_confidence(monkeypatch):
    """impact=high + confidence=high → 档位 3（红队），即使 conflict=0。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()  # confidence=high + 快照 severity=high
    captured_tier = []

    async def fake_run_collab(t, s, llm, *, tier, model=None, n_analysts=None):  # noqa: ARG001
        captured_tier.append(tier)
        return t

    monkeypatch.setattr(review_module, "run_collaboration", fake_run_collab)

    await review_module._maybe_collaborate(trace, snapshot, None)
    assert captured_tier == [3]


@pytest.mark.asyncio
async def test_maybe_collaborate_swallows_errors(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    assert trace.alternative_chain_id is not None
    _set_status(trace, trace.alternative_chain_id, "supported")

    async def fake_run_collab(*args, **kwargs):  # noqa: ARG001
        raise RuntimeError("boom")

    monkeypatch.setattr(review_module, "run_collaboration", fake_run_collab)

    out = await review_module._maybe_collaborate(trace, snapshot, None)
    assert out is trace


@pytest.mark.asyncio
async def test_enhance_trace_v4_flag_off_skips_collab(monkeypatch):
    """feature flag 默认 false → 不调用 _maybe_collaborate（等价 P0，零回归）。"""
    monkeypatch.setattr(review_module.settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    async def fake_collab(t, s, llm):  # noqa: ARG001
        calls.append("collab")
        return t

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "_maybe_collaborate", fake_collab)
    monkeypatch.setattr(review_module.settings, "review_collaboration_enabled", False)

    await review_module._enhance_trace_v4(trace, snapshot, None)
    assert calls == ["debate", "judgment"]


@pytest.mark.asyncio
async def test_enhance_trace_v4_flag_on_calls_collab_between(monkeypatch):
    """flag 开启 → 顺序 debate_gate → 协作 → judgment_writer。"""
    monkeypatch.setattr(review_module.settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm):  # noqa: ARG001
        calls.append("debate")
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    async def fake_collab(t, s, llm):  # noqa: ARG001
        calls.append("collab")
        return t

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "_maybe_collaborate", fake_collab)
    monkeypatch.setattr(review_module.settings, "review_collaboration_enabled", True)

    await review_module._enhance_trace_v4(trace, snapshot, None)
    assert calls == ["debate", "collab", "judgment"]
