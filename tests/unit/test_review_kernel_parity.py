"""P1-1b 回归：review 增强链迁移到内核 runner 后的编排契约。

只验证「顺序 / 回滚 / 全关直返」三件事：各节点自身的语义由各自的
测试文件覆盖，这里不重复断言，避免同一行为两处维护。
"""

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.agents.workers.review import _EnhancementPlan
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
