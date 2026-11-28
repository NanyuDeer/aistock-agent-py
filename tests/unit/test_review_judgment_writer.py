"""P0 改动 3 单元测试：judgment_writer（单写者裁决，生成叙事性 attribution_summary）。

用 fake LLM 模拟裁决输出，验证：
- attribution_summary 被更新
- insufficient / not_applicable 不强行解释（直接返回）
- LLM 失败降级返回原 trace
"""

import json
from types import SimpleNamespace

import pytest

from aistock_agent.research.judgment_writer import judgment_writer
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
async def test_judgment_writer_updates_summary():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM({"attribution_summary": "央行降准释放流动性，金融板块领涨"})

    out = await judgment_writer(trace, snapshot, llm)
    assert out.attribution_summary == "央行降准释放流动性，金融板块领涨"


@pytest.mark.asyncio
async def test_judgment_writer_skips_insufficient():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    original_summary = trace.attribution_summary
    llm = _FakeLLM({"attribution_summary": "不应出现的结论"})

    out = await judgment_writer(trace, snapshot, llm)
    assert out.attribution_summary == original_summary


@pytest.mark.asyncio
async def test_judgment_writer_llm_failure_returns_original():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    original_summary = trace.attribution_summary

    out = await judgment_writer(trace, snapshot, _FailingLLM())
    assert out is trace
    assert out.attribution_summary == original_summary


@pytest.mark.asyncio
async def test_judgment_writer_clips_overlong_summary():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    long_summary = "这是一个非常非常长的结论，长度肯定超过四十个字，用来测试截断逻辑是否正确生效"
    llm = _FakeLLM({"attribution_summary": long_summary})

    out = await judgment_writer(trace, snapshot, llm)
    assert len(out.attribution_summary) <= 40


@pytest.mark.asyncio
async def test_judgment_writer_populates_projection_fields():
    """投影层三字段（scenarios/invalidation/observation）被写入。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM(
        {
            "attribution_summary": "央行降准释放流动性",
            "scenarios": ["基准：震荡上行", "乐观：放量大涨"],
            "invalidation_conditions": ["降准被证伪"],
            "observation_items": ["北向资金流向"],
        }
    )

    out = await judgment_writer(trace, snapshot, llm)
    assert out.scenarios == ["基准：震荡上行", "乐观：放量大涨"]
    assert out.invalidation_conditions == ["降准被证伪"]
    assert out.observation_items == ["北向资金流向"]
