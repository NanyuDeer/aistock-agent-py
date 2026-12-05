"""P0 改动 4 单元测试：feature flag 默认值 + _enhance_trace_v4 编排。

flag 的分支判断在 run()/run_review() 内（需完整 mock 链路，放集成测试），
这里验证 flag 默认值 + 编排 helper 的调用顺序与异常降级。
"""

import pytest

from aistock_agent.agents.workers import review as review_module
from aistock_agent.agents.workers.review import _enhancement_plan
from aistock_agent.config import settings
from tests.unit.test_review_validation import _make_valid_snapshot, _make_valid_trace


def test_review_v4_enhancement_defaults_false():
    """feature flag 默认 false（旧链路）。"""
    assert settings.review_v4_enhancement is False


@pytest.mark.asyncio
async def test_enhance_trace_v4_calls_debate_then_judgment(monkeypatch):
    """_enhance_trace_v4 按 debate_gate → judgment_writer 顺序调用。"""
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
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
    monkeypatch.setattr(settings, "review_v4_enhancement", True)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()

    async def fake_debate(t, s, llm):  # noqa: ARG001
        raise RuntimeError("boom")

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)

    out = await review_module._enhance_trace_v4(trace, snapshot, None)
    assert out is trace


# ============================================================================
# P0-RK-02：子 flag 独立生效 — master 不再是唯一总闸
# ============================================================================

_FLAGS = (
    "review_v4_enhancement",
    "review_local_revision",
    "review_collaboration_enabled",
    "projection_layer_enabled",
    "method_card_drive_enabled",
)


def _all_off(monkeypatch):
    for flag in _FLAGS:
        monkeypatch.setattr(settings, flag, False)


def test_no_flags_means_no_enhancement(monkeypatch):
    _all_off(monkeypatch)
    assert _enhancement_plan() is None


# ============================================================================
# 全链路影子：显式 plan 优先于全局 flag（baseline 仍保持全局 off）
# ============================================================================


@pytest.mark.asyncio
async def test_explicit_plan_runs_debate_even_when_global_flags_off(monkeypatch):
    """shadow 显式 plan 可以跑增强，而 baseline 的全局 plan 仍为 off。"""
    _all_off(monkeypatch)
    snapshot = _make_valid_snapshot()
    trace = _make_valid_trace()
    calls: list[str] = []

    async def fake_debate(t, s, llm):  # noqa: ARG001
        calls.append("debate")
        return t

    monkeypatch.setattr(review_module, "debate_gate", fake_debate)
    plan = review_module._EnhancementPlan(
        debate=True,
        revision=False,
        collaboration=False,
        projection=False,
        stop_check=False,
        risk_override=False,
        judgment=False,
    )

    out = await review_module._enhance_trace_v4_inner(
        trace, snapshot, None, plan=plan
    )

    assert calls == ["debate"]
    assert out is trace
    # baseline 读全局 plan：全 off → 不进增强
    assert _enhancement_plan() is None


def test_shadow_full_chain_requires_shadow_full_report(monkeypatch):
    """review_shadow_full_chain 是 shadow_full_report 的修饰项；A2 完整开启时互斥。"""
    _all_off(monkeypatch)
    monkeypatch.setattr(settings, "review_shadow_full_report", True)
    monkeypatch.setattr(settings, "review_shadow_full_chain", True)
    monkeypatch.setattr(settings, "review_on_demand_search", False)
    assert review_module._review_stage_plan().shadow_full_chain is True

    monkeypatch.setattr(settings, "review_on_demand_search", True)
    assert review_module._review_stage_plan().shadow_full_chain is False

    monkeypatch.setattr(settings, "review_on_demand_search", False)
    monkeypatch.setattr(settings, "review_shadow_full_report", False)
    assert review_module._review_stage_plan().shadow_full_chain is False


# ============================================================================
# REVIEW-02：影子完整 candidate 的 flag 依赖收敛
# ============================================================================


def _set_stage_flags(
    monkeypatch,
    *,
    on_demand: bool = False,
    research_shadow: bool = False,
    shadow_full: bool = False,
) -> None:
    monkeypatch.setattr(settings, "review_on_demand_search", on_demand)
    monkeypatch.setattr(settings, "review_research_shadow", research_shadow)
    monkeypatch.setattr(settings, "review_shadow_full_report", shadow_full)


def test_stage_plan_defaults_off(monkeypatch):
    """三个 flag 全关 → 研究链完全不启用。"""
    _set_stage_flags(monkeypatch)

    plan = review_module._review_stage_plan()

    assert plan.on_demand is False
    assert plan.research_shadow is False
    assert plan.shadow_full is False


def test_stage_plan_full_implies_research_shadow(monkeypatch):
    """只开完整 candidate 报告 → 自动启用影子研究阶段（不再静默失效）。"""
    _set_stage_flags(monkeypatch, shadow_full=True)

    plan = review_module._review_stage_plan()

    assert plan.on_demand is False
    assert plan.research_shadow is True
    assert plan.shadow_full is True


def test_stage_plan_on_demand_takes_precedence(monkeypatch):
    """A2 完整开关开启时优先，影子研究/候选同时关闭。"""
    _set_stage_flags(
        monkeypatch,
        on_demand=True,
        research_shadow=True,
        shadow_full=True,
    )

    plan = review_module._review_stage_plan()

    assert plan.on_demand is True
    assert plan.research_shadow is False
    assert plan.shadow_full is False


@pytest.mark.parametrize(
    ("flag", "field"),
    [
        ("review_v4_enhancement", "debate"),
        ("review_v4_enhancement", "judgment"),
        ("review_v4_enhancement", "risk_override"),
        ("review_local_revision", "revision"),
        ("review_collaboration_enabled", "collaboration"),
        ("projection_layer_enabled", "projection"),
        ("projection_layer_enabled", "judgment"),
        ("method_card_drive_enabled", "stop_check"),
    ],
)
def test_each_subflag_produces_its_node(monkeypatch, flag, field):
    _all_off(monkeypatch)
    monkeypatch.setattr(settings, flag, True)
    plan = _enhancement_plan()
    assert plan is not None
    assert getattr(plan, field) is True


_PLAN_FIELDS = (
    "debate",
    "revision",
    "collaboration",
    "projection",
    "stop_check",
    "risk_override",
    "judgment",
)


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("review_v4_enhancement", {"debate", "judgment", "risk_override"}),
        ("review_local_revision", {"revision"}),
        ("review_collaboration_enabled", {"collaboration"}),
        ("projection_layer_enabled", {"projection", "judgment"}),
        ("method_card_drive_enabled", {"stop_check"}),
    ],
)
def test_single_flag_enables_only_its_nodes(monkeypatch, flag, expected):
    """单开一个 flag 时，只允许它授权的节点集合为真（互斥性回归）。"""
    _all_off(monkeypatch)
    monkeypatch.setattr(settings, flag, True)
    plan = _enhancement_plan()
    assert plan is not None
    enabled = {name for name in _PLAN_FIELDS if getattr(plan, name) is True}
    assert enabled == expected


def test_projection_only_plan_does_not_override_risk(monkeypatch):
    """纯投影是叙事层，不得改判断；risk_override 只由 master 打开。"""
    _all_off(monkeypatch)
    monkeypatch.setattr(settings, "projection_layer_enabled", True)
    plan = _enhancement_plan()
    assert plan is not None
    assert plan.projection is True
    assert plan.judgment is True
    assert plan.risk_override is False
