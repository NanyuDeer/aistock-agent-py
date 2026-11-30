"""P1-1b 回归：review 增强链迁移到内核 runner 后的编排契约。

只验证「顺序 / 回滚 / 全关直返」三件事：各节点自身的语义由各自的
测试文件覆盖，这里不重复断言，避免同一行为两处维护。
"""

from datetime import UTC, datetime

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.agents.workers.review import _EnhancementPlan
from aistock_agent.config import settings
from aistock_agent.research.on_demand_search import EvidenceLedger
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace

_ALL_ON = _EnhancementPlan(
    debate=True,
    revision=True,
    collaboration=True,
    projection=False,
    stop_check=True,
    risk_override=True,
    judgment=True,
)

_STAGE_NAMES = (
    ("_ReviewDebateStage", "debate"),
    ("_ReviewRevisionStage", "revision"),
    ("_ReviewCollaborationStage", "collaboration"),
    ("_ReviewWriterStage", "writer"),
    ("_ReviewStopCheckStage", "stop_check"),
    ("_ReviewRiskStage", "risk"),
    ("_ReviewValidateStage", "validate"),
)


def _patch_stage_runs(monkeypatch: pytest.MonkeyPatch, order: list[str]) -> None:
    """把所有 stage 的 run 换成只记录名字的替身，隔离节点内部语义。"""

    def _recorder(name: str):
        async def run(self, context):  # noqa: ANN001, ARG001
            order.append(name)
            return context

        return run

    for attr, name in _STAGE_NAMES:
        monkeypatch.setattr(getattr(review_module, attr), "run", _recorder(name))


@pytest.mark.asyncio
async def test_enhancement_uses_runner_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """全开时 runner 按 debate→revision→collaboration→writer→stop_check→risk→validate 串行。"""
    monkeypatch.setattr(review_module, "_enhancement_plan", lambda: _ALL_ON)
    # stop_check 阶段要求有方法卡，否则 enabled() 为假会从顺序里消失。
    monkeypatch.setattr(review_module, "_drive_method_card", lambda: {"method_id": "fake"})
    order: list[str] = []
    _patch_stage_runs(monkeypatch, order)

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    out = await review_module._enhance_trace_v4_inner(trace, snapshot, None)

    assert order == [
        "debate",
        "revision",
        "collaboration",
        "writer",
        "stop_check",
        "risk",
        "validate",
    ]
    assert out is trace


@pytest.mark.asyncio
async def test_validation_failure_rolls_back_original_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """尾部校验抛 ValueError → 返回增强前的深拷贝，并清空回改留痕。"""
    plan = _EnhancementPlan(
        debate=False,
        revision=False,
        collaboration=False,
        projection=False,
        stop_check=False,
        risk_override=False,
        judgment=True,
    )
    monkeypatch.setattr(review_module, "_enhancement_plan", lambda: plan)
    monkeypatch.setattr(review_module, "_drive_method_card", lambda: None)

    async def fake_judgment(t, s, llm):  # noqa: ARG001
        # 制造语义非法：insufficient 却仍留 supported 候选/主链 → 校验必抛 ValueError
        t.attribution_status = "insufficient"
        return t

    monkeypatch.setattr(review_module, "judgment_writer", fake_judgment)

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    before = trace.model_dump()
    revision_sink: list[dict[str, object]] = [{"x": 1}]

    out = await review_module._enhance_trace_v4_inner(
        trace, snapshot, None, revision_sink=revision_sink
    )

    assert out.model_dump() == before
    assert revision_sink == []


@pytest.mark.asyncio
async def test_card_load_failure_returns_input_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """card 加载异常必须落进既有兜底：不向外抛，返回输入 trace（拆分前语义）。"""
    monkeypatch.setattr(review_module, "_enhancement_plan", lambda: _ALL_ON)

    def _broken_card() -> None:
        raise RuntimeError("card boom")

    monkeypatch.setattr(review_module, "_drive_method_card", _broken_card)

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    out = await review_module._enhance_trace_v4_inner(trace, snapshot, None)

    assert out is trace


@pytest.mark.asyncio
async def test_all_flags_off_returns_input_without_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """plan 为 None：不加载方法卡、不启动 runner，直接返回输入对象。"""
    monkeypatch.setattr(review_module, "_enhancement_plan", lambda: None)

    async def _boom(*args, **kwargs):  # noqa: ANN001, ARG001
        raise AssertionError("plan 为 None 时不得启动 runner")

    def _unexpected_card() -> None:
        raise AssertionError("plan 为 None 时不得加载方法卡")

    monkeypatch.setattr(review_module, "run_profile", _boom)
    monkeypatch.setattr(review_module, "_drive_method_card", _unexpected_card)

    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    out = await review_module._enhance_trace_v4_inner(trace, snapshot, None)

    assert out is trace


# ============================================================================
# P1-1c：研究链（research → synthesis → sufficiency）迁移到同一内核 runner
# ============================================================================

_RESEARCH_STAGE_NAMES = (
    ("_ReviewResearchStage", "review_research"),
    ("_ReviewSynthesisStage", "review_synthesis"),
    ("_ReviewSufficiencyStage", "review_sufficiency"),
)


def _patch_research_stage_runs(
    monkeypatch: pytest.MonkeyPatch,
    order: list[str],
    *,
    trace,
) -> None:
    """把研究链各 stage 的 run 换成只记录名字的替身，隔离节点内部语义。

    合成阶段替身必须回填 trace：入口契约要求 runner 结束后 trace 非空。
    """

    def _recorder(name: str):
        async def run(self, context):  # noqa: ANN001, ARG001
            order.append(name)
            if name == "review_synthesis":
                review_module._stage_research_state(context).trace = trace
            return context

        return run

    for attr, name in _RESEARCH_STAGE_NAMES:
        monkeypatch.setattr(getattr(review_module, attr), "run", _recorder(name))


@pytest.mark.asyncio
async def test_research_chain_stage_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """研究链按 research → synthesis → sufficiency 串行执行。"""
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    order: list[str] = []
    trace = _make_valid_trace()
    _patch_research_stage_runs(monkeypatch, order, trace=trace)

    snapshot = _make_valid_snapshot()

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert order == ["review_research", "review_synthesis", "review_sufficiency"]
    assert out_trace is trace
    assert out_ledger is None


@pytest.mark.asyncio
async def test_research_failure_falls_back_to_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """研究循环异常 → 合成阶段降级为 base 单次链（2 条消息），不返回账本。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    captured: dict[str, object] = {}

    async def broken_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        raise RuntimeError("search provider down")

    async def fake_validated(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        captured["messages"] = list(messages)
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    monkeypatch.setattr(settings, "review_research_shadow", False)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", False)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", broken_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert out_trace is trace
    assert out_ledger is None
    messages = captured["messages"]
    assert isinstance(messages, list) and len(messages) == 2


@pytest.mark.asyncio
async def test_shadow_uses_base_synthesis_and_returns_ledger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """影子模式：研究照跑并返回账本，但输出仍是 base 单次链（2 条消息）。"""
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    ledger = EvidenceLedger(datetime(2026, 7, 17, 15, 30, tzinfo=UTC))
    ledger.record(
        query="降准",
        tool="tavily_finance_search",
        raw_text="降准落地（2026-07-17）\n正文\n来源: https://example.com/a",
    )
    captured: list[list[object]] = []

    async def fake_research(llm, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        return "研究小结", ledger

    async def fake_validated(llm, messages, snapshot_, **kwargs):  # noqa: ANN001, ARG001
        captured.append(list(messages))
        return trace

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_research_shadow", True)
    monkeypatch.setattr(settings, "review_sufficiency_gate_enabled", False)
    monkeypatch.setattr(settings, "method_card_drive_enabled", False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)
    monkeypatch.setattr(review_module, "_run_review_research", fake_research)
    monkeypatch.setattr(review_module, "_generate_validated_trace", fake_validated)

    out_trace, out_ledger = await review_module._generate_trace_entry_inner(
        None, snapshot
    )

    assert out_trace is trace
    assert out_ledger is ledger
    assert len(captured) == 1
    assert len(captured[0]) == 2
