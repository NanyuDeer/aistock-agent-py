"""P0 改动 3 单元测试：judgment_writer（单写者裁决，生成叙事性 attribution_summary）。

用 fake LLM 模拟裁决输出，验证：
- attribution_summary 被更新
- insufficient / not_applicable 不强行解释（直接返回）
- LLM 失败降级返回原 trace
"""

import json
from types import SimpleNamespace

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.research.judgment_writer import (
    apply_adjudication_fields,
    judgment_writer,
)
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _FakeLLM:
    def __init__(self, payload: dict):
        self._payload = payload

    async def ainvoke(self, messages):  # noqa: ARG002
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


class _FailingLLM:
    async def ainvoke(self, messages):  # noqa: ARG002
        raise RuntimeError("boom")


class _CapturingLLM:
    def __init__(self, payload: dict):
        self._payload = payload
        self.messages = []

    async def ainvoke(self, messages):
        self.messages = messages
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


@pytest.mark.asyncio
async def test_judgment_writer_updates_summary():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM({"attribution_summary": "央行降准释放流动性，金融板块领涨"})

    out = await judgment_writer(trace, snapshot, llm)
    assert out.attribution_summary == "央行降准释放流动性，金融板块领涨"


@pytest.mark.asyncio
async def test_judgment_writer_context_includes_phenomenon_and_market():
    """裁决必须能看到现象与关键行情，否则无法判断候选是否解释了广度/指数分化。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _CapturingLLM({"attribution_summary": "测试"})

    await judgment_writer(trace, snapshot, llm)

    system_text = str(llm.messages[0].content)
    payload = json.loads(str(llm.messages[1].content))
    assert "确认主因不是「选涨幅/跌幅榜最强的板块」" in system_text
    assert "phenomenon" in payload
    assert "market" in payload
    assert "indexes" in payload["market"]
    assert payload["phenomenon"]["fact_ids"]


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


# ============================================================================
# P0-RK-05：单写者裁决扩权（主因 / 备选 / 候选状态 / 置信）
# ============================================================================


@pytest.mark.asyncio
async def test_judgment_writer_can_adjudicate_primary_and_status():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    candidates = [
        c.model_copy(update={"status": "supported"}) if c.id == "global_risk_liquidity"
        else c.model_copy(update={"status": "weak"}) if c.id == "domestic_macro_policy"
        else c
        for c in trace.candidates
    ]
    trace = trace.model_copy(update={
        "candidates": candidates,
        "primary_chain_id": "domestic_macro_policy",
        "alternative_chain_id": "global_risk_liquidity",
    })
    llm = _FakeLLM({
        "attribution_status": "confirmed",
        "primary_chain_id": "global_risk_liquidity",
        "alternative_chain_id": "domestic_macro_policy",
        "confidence": "medium",
        "candidate_statuses": {
            "global_risk_liquidity": "supported",
            "domestic_macro_policy": "weak",
        },
        "attribution_summary": "全球流动性改善是主因",
    })
    out = await judgment_writer(trace, snapshot, llm)
    assert out.primary_chain_id == "global_risk_liquidity"
    assert out.alternative_chain_id == "domestic_macro_policy"
    assert out.confidence == "medium"
    assert {c.id: c.status for c in out.candidates}["global_risk_liquidity"] == "supported"
    assert {c.id: c.status for c in out.candidates}["domestic_macro_policy"] == "weak"


def test_apply_adjudication_fields_ignores_adjudication_when_disabled():
    """adjudicate=False：即使 payload 含裁决键，也只写叙事字段。"""
    trace = _make_valid_trace()
    before = trace.model_dump(mode="json")
    fields: dict[str, object] = {
        "attribution_status": "insufficient",
        "primary_chain_id": "global_risk_liquidity",
        "alternative_chain_id": None,
        "confidence": "low",
        "candidate_statuses": {
            "global_risk_liquidity": "supported",
            "domestic_macro_policy": "insufficient",
        },
        "attribution_summary": "仅写叙事结论",
        "scenarios": ["基准：震荡"],
    }

    out = apply_adjudication_fields(trace, fields, adjudicate=False)

    assert out.attribution_status == before["attribution_status"]
    assert out.primary_chain_id == before["primary_chain_id"]
    assert out.alternative_chain_id == before["alternative_chain_id"]
    assert out.confidence == before["confidence"]
    assert {c.id: c.status for c in out.candidates} == {
        c["id"]: c["status"] for c in before["candidates"]
    }
    assert out.attribution_summary == "仅写叙事结论"
    assert out.scenarios == ["基准：震荡"]
    # 源 trace 不被原地修改
    assert trace.model_dump(mode="json") == before


@pytest.mark.asyncio
async def test_judgment_writer_rejects_unknown_candidate_without_mutation():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()
    llm = _FakeLLM({
        "attribution_status": "confirmed",
        "primary_chain_id": "not_a_candidate",
        "attribution_summary": "不应生效",
    })
    out = await judgment_writer(trace, snapshot, llm)
    assert out.model_dump() == before


# ============================================================================
# 质量复核：hypothesis / insufficient / 深拷贝 / review 安全网
# ============================================================================


@pytest.mark.asyncio
async def test_judgment_writer_can_demote_confirmed_to_hypothesis():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM({
        "attribution_status": "hypothesis",
        "primary_chain_id": None,
        "alternative_chain_id": "global_risk_liquidity",
        "confidence": "low",
        "candidate_statuses": {
            "domestic_macro_policy": "weak",
            "global_risk_liquidity": "weak",
        },
        "attribution_summary": "证据不足，主因待验证",
    })

    out = await judgment_writer(trace, snapshot, llm)

    assert out.attribution_status == "hypothesis"
    assert out.primary_chain_id is None
    assert out.alternative_chain_id == "global_risk_liquidity"
    statuses = {c.id: c.status for c in out.candidates}
    assert statuses["domestic_macro_policy"] == "weak"
    assert statuses["global_risk_liquidity"] == "weak"
    assert "supported" not in statuses.values()


@pytest.mark.asyncio
async def test_judgment_writer_applies_insufficient_when_all_demoted():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM({
        "attribution_status": "insufficient",
        "primary_chain_id": None,
        "alternative_chain_id": None,
        "candidate_statuses": {
            "domestic_macro_policy": "insufficient",
            "global_risk_liquidity": "insufficient",
        },
    })

    out = await judgment_writer(trace, snapshot, llm)

    assert out.attribution_status == "insufficient"
    assert out.primary_chain_id is None
    assert out.alternative_chain_id is None
    assert all(c.status in {"insufficient", "rejected"} for c in out.candidates)


@pytest.mark.asyncio
async def test_judgment_writer_rejects_insufficient_with_lingering_weak():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()
    llm = _FakeLLM({
        "attribution_status": "insufficient",
        "primary_chain_id": None,
        "alternative_chain_id": None,
        # 只降级 domestic，global 仍为 weak —— 不足以判 insufficient
        "candidate_statuses": {"domestic_macro_policy": "insufficient"},
    })

    out = await judgment_writer(trace, snapshot, llm)

    assert out.model_dump() == before


@pytest.mark.asyncio
async def test_judgment_writer_deep_copies_adjudicated_candidates():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    llm = _FakeLLM({
        "attribution_status": "confirmed",
        "primary_chain_id": "global_risk_liquidity",
        "alternative_chain_id": "domestic_macro_policy",
        "confidence": "high",
        "candidate_statuses": {
            "global_risk_liquidity": "supported",
            "domestic_macro_policy": "weak",
        },
    })

    out = await judgment_writer(trace, snapshot, llm)

    assert out.candidates[0] is not trace.candidates[0]
    assert (
        out.candidates[0].supporting_evidence_ids
        is not trace.candidates[0].supporting_evidence_ids
    )


@pytest.mark.asyncio
async def test_review_rolls_back_semantically_invalid_adjudication(monkeypatch):
    """review 安全网：单写者产出语义非法 trace 时，必须回滚到增强前的 trace。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()

    async def fake_debate(t, s, llm):  # noqa: ARG001
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        # 制造非法状态：insufficient 但仍保留 supported/primary
        t.attribution_status = "insufficient"
        return t

    def fake_risk(t):  # noqa: ANN001
        return t

    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "risk_override", fake_risk)

    revision_sink: list[dict[str, object]] = [{"x": 1}]
    out = await review_module._enhance_trace_v4_inner(
        trace, snapshot, None, revision_sink=revision_sink
    )

    assert out.model_dump() == before
    assert out.attribution_status == "confirmed"
    # 回滚到增强前 trace 后，回滚前追加的修改留痕不能再对外报告。
    assert revision_sink == []
