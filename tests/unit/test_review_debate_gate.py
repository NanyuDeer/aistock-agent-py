"""P0 改动 2 单元测试：debate_gate（对主假设主动找反证）。

用 fake LLM 模拟反证输出，验证：
- 反证写入主假设的 counter_evidence_ids
- 未知 source_id 被过滤
- confidence 按 LLM 输出下调
- insufficient / not_applicable 不强行解释（直接返回）
- LLM 失败降级返回原 trace（不阻断）
"""

import json
from types import SimpleNamespace

import pytest

from aistock_agent.research.debate_gate import debate_gate
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _FakeLLM:
    def __init__(self, payload: dict):
        self._payload = payload

    async def ainvoke(self, messages):  # noqa: ARG002
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


class _FailingLLM:
    async def ainvoke(self, messages):  # noqa: ARG002
        raise RuntimeError("boom")


@pytest.mark.asyncio
async def test_debate_gate_writes_counter_evidence():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    main_id = trace.primary_chain_id
    llm = _FakeLLM(
        {"counter_evidence_ids": ["SEARCH_001"], "counter_note": "x", "confidence": "medium"}
    )

    out = await debate_gate(trace, snapshot, llm)
    main = next(c for c in out.candidates if c.id == main_id)
    assert "SEARCH_001" in main.counter_evidence_ids


@pytest.mark.asyncio
async def test_debate_gate_filters_unknown_source_ids():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    main_id = trace.primary_chain_id
    llm = _FakeLLM(
        {"counter_evidence_ids": ["NOT_EXIST"], "counter_note": "x", "confidence": "high"}
    )

    out = await debate_gate(trace, snapshot, llm)
    main = next(c for c in out.candidates if c.id == main_id)
    assert "NOT_EXIST" not in main.counter_evidence_ids


@pytest.mark.asyncio
async def test_debate_gate_downgrades_confidence():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()  # confidence="high"
    llm = _FakeLLM(
        {"counter_evidence_ids": ["SEARCH_001"], "counter_note": "x", "confidence": "low"}
    )

    out = await debate_gate(trace, snapshot, llm)
    assert out.confidence == "low"


@pytest.mark.asyncio
async def test_debate_gate_skips_insufficient():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    main_id = trace.primary_chain_id
    llm = _FakeLLM(
        {"counter_evidence_ids": ["SEARCH_001"], "counter_note": "x", "confidence": "medium"}
    )

    out = await debate_gate(trace, snapshot, llm)
    main = next(c for c in out.candidates if c.id == main_id)
    assert "SEARCH_001" not in main.counter_evidence_ids


@pytest.mark.asyncio
async def test_debate_gate_llm_failure_returns_original():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    main_id = trace.primary_chain_id
    before = [c.counter_evidence_ids.copy() for c in trace.candidates]

    out = await debate_gate(trace, snapshot, _FailingLLM())
    # LLM 失败 → 返回原 trace，counter_evidence_ids 不变
    for c, b in zip(out.candidates, before):
        assert c.counter_evidence_ids == b
    assert out is trace
