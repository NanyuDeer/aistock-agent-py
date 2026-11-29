"""C13 阶段 1：投影层独立（source/view 分离 + 投影器接口）单元测试。

覆盖：
- 产物契约字段（trade_date/status/confidence/primary_cause/counter_evidence/next_steps/sources）
- 注册中心 get_projector
- judgment_writer 与 long_form 投影器逐字节等价
- judgment_writer 既有语义（insufficient 不改写 / 异常降级 / summary 截断）
- feature flag 默认值 + review 接线
"""

import json
from types import SimpleNamespace

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.config import settings
from aistock_agent.projection.contract import build_projection_source
from aistock_agent.projection.long_form import LongFormProjector
from aistock_agent.projection.registry import get_projector
from aistock_agent.research.judgment_writer import judgment_writer
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


class _RecordingLLM:
    """记录每次 ainvoke 的消息内容，返回固定 JSON payload。"""

    def __init__(self, payload: dict):
        self._payload = payload
        self.calls: list[list[str]] = []

    async def ainvoke(self, messages, **kwargs):  # noqa: ARG002
        self.calls.append([str(getattr(m, "content", "")) for m in messages])
        return SimpleNamespace(content=json.dumps(self._payload, ensure_ascii=False))


class _FailingLLM:
    async def ainvoke(self, messages, **kwargs):  # noqa: ARG002
        raise RuntimeError("boom")


# ============================================================================
# 1. 产物契约字段
# ============================================================================


def test_projection_source_contract_fields():
    snapshot = _make_valid_snapshot()
    source = build_projection_source(_make_valid_trace(), snapshot)

    assert source.trade_date == "2026-07-17"
    assert source.status == "confirmed"
    assert source.confidence == "high"
    assert source.summary is None
    assert source.primary_cause == "央行降准释放流动性是主因"

    counter_ids = [ref.source_id for ref in source.counter_evidence]
    assert "INDEX_000001_SH" in counter_ids

    assert "降准对银行净息差的长期影响尚不明确" in source.next_steps

    refs = {ref.source_id: ref for ref in source.sources}
    assert "NEWS_001" in refs
    assert refs["NEWS_001"].provider == "cls"
    assert refs["NEWS_001"].url == "https://www.cls.cn/news/1"


def test_projection_source_unresolved_ref_falls_back_to_id():
    """解析不到的 id 返回 EvidenceRef(id, "", id, None)，不抛异常。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    trace.candidates[0].counter_evidence_ids = ["MISSING_REF"]
    source = build_projection_source(trace, snapshot)

    unresolved = next(
        ref for ref in source.counter_evidence if ref.source_id == "MISSING_REF"
    )
    assert unresolved.provider == ""
    assert unresolved.title == "MISSING_REF"
    assert unresolved.url is None


# ============================================================================
# 2. 注册中心
# ============================================================================


def test_get_projector_returns_long_form():
    projector = get_projector("long_form", llm=_RecordingLLM({}))
    assert isinstance(projector, LongFormProjector)


def test_get_projector_unknown_form_raises_key_error():
    with pytest.raises(KeyError, match="unknown projection form: voice"):
        get_projector("voice")


# ============================================================================
# 3. 逐字节等价：judgment_writer == long_form 投影器
# ============================================================================


@pytest.mark.asyncio
async def test_long_form_projection_byte_equivalent_to_judgment_writer():
    snapshot = _make_valid_snapshot()
    trace_a = _make_valid_trace()
    trace_b = _make_valid_trace()
    payload = {
        "attribution_summary": "央行降准释放流动性，金融板块领涨",
        "scenarios": ["基准：震荡上行", "乐观：放量大涨"],
        "invalidation_conditions": ["降准被证伪"],
        "observation_items": ["北向资金流向"],
    }
    llm = _RecordingLLM(payload)

    out_a = await judgment_writer(trace_a, snapshot, llm)
    projector = get_projector("long_form", llm=llm)
    assert isinstance(projector, LongFormProjector)
    out_b = await projector.apply(build_projection_source(trace_b, snapshot))

    assert out_a.model_dump(mode="json") == out_b.model_dump(mode="json")
    assert len(llm.calls) == 2
    assert llm.calls[0] == llm.calls[1]


@pytest.mark.asyncio
async def test_long_form_projection_narrative_only_when_adjudicate_false():
    """projection-only（adjudicate=False）只写叙事，不得改写裁决字段。

    增强关闭时投影层不能冒充裁决者：即使 LLM payload 试图降级状态/换主因，
    status/primary/confidence/候选状态都必须保持入参 trace 原值。
    """
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump(mode="json")
    payload = {
        "attribution_status": "insufficient",
        "primary_chain_id": "global_risk_liquidity",
        "alternative_chain_id": None,
        "confidence": "low",
        "candidate_statuses": {
            "global_risk_liquidity": "supported",
            "domestic_macro_policy": "insufficient",
        },
        "attribution_summary": "全球流动性改善是主因",
        "scenarios": ["基准：震荡上行"],
    }
    llm = _RecordingLLM(payload)

    projector = LongFormProjector(llm, adjudicate=False)
    out = await projector.apply(build_projection_source(trace, snapshot))

    assert out.attribution_status == before["attribution_status"]
    assert out.primary_chain_id == before["primary_chain_id"]
    assert out.alternative_chain_id == before["alternative_chain_id"]
    assert out.confidence == before["confidence"]
    assert {c.id: c.status for c in out.candidates} == {
        c["id"]: c["status"] for c in before["candidates"]
    }
    # 叙事字段仍应更新
    assert out.attribution_summary == "全球流动性改善是主因"
    assert out.scenarios == ["基准：震荡上行"]


# ============================================================================
# 4. judgment_writer 既有语义
# ============================================================================


@pytest.mark.asyncio
async def test_judgment_writer_skips_insufficient():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(update={"attribution_status": "insufficient"})
    before = trace.model_dump(mode="json")
    llm = _RecordingLLM({"attribution_summary": "不应出现的结论"})

    out = await judgment_writer(trace, snapshot, llm)
    assert out.model_dump(mode="json") == before
    assert llm.calls == []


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
    llm = _RecordingLLM({"attribution_summary": long_summary})

    out = await judgment_writer(trace, snapshot, llm)
    assert out.attribution_summary is not None
    assert len(out.attribution_summary) <= 40


# ============================================================================
# 5. long_form render（不修改 trace、summary 已存在时不调 LLM）
# ============================================================================


@pytest.mark.asyncio
async def test_long_form_render_uses_existing_summary_without_llm():
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace().model_copy(
        update={"attribution_summary": "央行降准释放流动性"}
    )
    before = trace.model_dump(mode="json")
    llm = _RecordingLLM({})

    text = await LongFormProjector(llm).render(build_projection_source(trace, snapshot))

    assert llm.calls == []
    assert text.startswith("# A股收盘溯源｜2026-07-17")
    assert "主因：央行降准释放流动性" in text
    assert "置信度：high" in text
    assert "## 下一步" in text
    assert "- 降准对银行净息差的长期影响尚不明确" in text
    assert not text.endswith("\n")
    assert trace.model_dump(mode="json") == before


# ============================================================================
# 6. feature flag 与 review 接线
# ============================================================================


def test_projection_layer_flag_defaults_false():
    assert settings.projection_layer_enabled is False


@pytest.mark.asyncio
async def test_review_uses_judgment_writer_when_flag_off(monkeypatch):
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm):  # noqa: ARG001
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(settings, "projection_layer_enabled", False)

    out = await review_module._enhance_trace_v4_inner(trace, snapshot, None)
    assert calls == ["judgment"]
    assert out is trace


class _FakeProjector:
    form = "long_form"

    def __init__(self) -> None:
        self.applied = []

    async def apply(self, source):  # noqa: ANN001
        self.applied.append(source)
        return source.trace

    async def render(self, source):  # noqa: ARG002
        return ""


@pytest.mark.asyncio
async def test_review_uses_projector_when_flag_on(monkeypatch):
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []
    fake_projector = _FakeProjector()
    captured: dict[str, str] = {}

    async def fake_debate(t, s, llm):  # noqa: ARG001
        return t

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        calls.append("judgment")
        return t

    def fake_build(t, s):  # noqa: ARG001
        return build_projection_source(t, s)

    def fake_get_projector(form: str, **deps: object):
        captured["form"] = form
        return fake_projector

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)
    monkeypatch.setattr(review_module, "get_projector", fake_get_projector)
    monkeypatch.setattr(review_module, "build_projection_source", fake_build)
    monkeypatch.setattr(settings, "projection_layer_enabled", True)

    before = trace.model_dump()
    out = await review_module._enhance_trace_v4_inner(trace, snapshot, None)

    assert calls == []
    assert captured["form"] == "long_form"
    assert len(fake_projector.applied) == 1
    assert fake_projector.applied[0].trace is trace
    assert out is trace
    # 纯投影只写长文叙事，必须保持判断字段不变（risk_override 曾把 high 降为 medium）。
    assert out.confidence == "high"
    assert out.attribution_status == "confirmed"
    assert out.primary_chain_id == "domestic_macro_policy"
    assert out.model_dump() == before
