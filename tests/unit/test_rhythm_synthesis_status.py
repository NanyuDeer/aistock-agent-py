"""研判段三分法状态：区分「设计上空」与「真降级」（可观测性降噪）。

背景（2026-12-04 生产）：`launch_outlook` 在无 high 事件锚点时必须是空数组（提示词
第 2 条），而 `validate_synthesis` 对空数组判 False（空壳拒绝）。两者叠加让
`synthesis_available` 恒 false，每个时点打一条 `rhythm_master.degraded` 告警——
噪声把真故障埋了。
"""

from __future__ import annotations

from aistock_agent.agents.workers.rhythm_master import (
    SYNTHESIS_DEGRADED,
    SYNTHESIS_EMPTY_BY_DESIGN,
    SYNTHESIS_OK,
    synthesis_status,
)
from aistock_agent.schemas.rhythm_master import EventAnchor, RhythmSynthesis


def _anchor() -> EventAnchor:
    return EventAnchor(
        event_date="2026-12-04", title="美联储议息", confirm_condition="公布后按预期差确认"
    )


def test_available_is_ok_regardless_of_anchors() -> None:
    assert synthesis_status(
        synthesis=RhythmSynthesis(launch_outlook=[]), available=True, anchors=[]
    ) == SYNTHESIS_OK


def test_model_returned_empty_without_anchor_is_by_design() -> None:
    """模型正常返回 + 无 high 锚点 → 空数组是提示词要求的，不是降级。"""
    assert synthesis_status(
        synthesis=RhythmSynthesis(launch_outlook=[]), available=False, anchors=[]
    ) == SYNTHESIS_EMPTY_BY_DESIGN


def test_model_returned_nothing_is_degraded() -> None:
    """LLM 没返回（None）：无锚点也是真故障。"""
    assert synthesis_status(
        synthesis=None, available=False, anchors=[]
    ) == SYNTHESIS_DEGRADED


def test_empty_with_anchor_is_degraded() -> None:
    """有 high 锚点却给不出内容 → 真降级，必须告警。"""
    assert synthesis_status(
        synthesis=RhythmSynthesis(launch_outlook=[]), available=False, anchors=[_anchor()]
    ) == SYNTHESIS_DEGRADED


def test_validate_rejects_empty_so_status_must_distinguish() -> None:
    """钉住前提：`validate_synthesis` 对空数组判 False。

    它只读 `synthesis.launch_outlook`（evidence 不参与判空），所以「模型正常返回但
    没有锚点」与「模型没返回」在布尔层完全同形 —— 这正是需要三分法的原因。
    """
    from aistock_agent.domain.rhythm.rhythm_rebuilt_validate import validate_synthesis

    assert validate_synthesis(RhythmSynthesis(launch_outlook=[]), None) is False  # type: ignore[arg-type]
