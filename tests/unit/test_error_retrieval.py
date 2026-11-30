"""口径 5 单元测试：方向轴（classify_error_axes）+ RAG 双路检索式错误反思。

覆盖（总纲 §7.15.1）：
- classify_error_axes 确定性信号 → 方向轴（不经 LLM）；
- retrieve_method_candidates 双路召回（方向轴精确匹配 + 诊断文本语义匹配）；
- candidate_from_error_axes 从轴 + 诊断文本产出方法候选草稿。
"""

from aistock_agent.research.methods.evaluator import candidate_from_error_axes
from aistock_agent.research.methods.method_selector import list_method_ids
from aistock_agent.research.verification.error_retrieval import (
    axis_match_score,
    retrieve_method_candidates,
    text_match_score,
)
from aistock_agent.research.verification.error_tags import classify_error_axes

# ────────────────────────── 方向轴：确定性信号兜底 ──────────────────────────


def test_direction_axis_hit() -> None:
    """方向维参与且未命中 → direction 轴（无 confidence，因 medium）。"""
    assert classify_error_axes(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence="medium",
    ) == ("direction",)


def test_direction_high_confidence_adds_confidence_axis() -> None:
    """方向判错 + high 置信度 → direction + confidence 两轴。"""
    assert classify_error_axes(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence="high",
    ) == ("direction", "confidence")


def test_cause_axis_hit() -> None:
    """方向正确但驱动命中不足 → cause 轴（与 direction 轴互斥）。"""
    assert classify_error_axes(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.1,
        confidence="high",
    ) == ("cause",)


def test_no_axis_when_all_match() -> None:
    """方向与驱动都命中 → 无轴。"""
    assert classify_error_axes(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.5,
        confidence="high",
    ) == ()


def test_excluded_dims_no_axis() -> None:
    """维度被重归一化剔除 → 不误标轴。"""
    assert classify_error_axes(
        direction_present=False, direction_score=0.0,
        drivers_present=False, drivers_score=0.0,
        confidence="high",
    ) == ()


# ────────────────────────── 双路召回：轴精确匹配 + 文本语义匹配 ──────────────────────────


def test_axis_match_prefers_cause_method_card() -> None:
    """「主因归因」轴应优先命中 market_trace（其 failure_cases 含主因/外围情绪）。"""
    score = axis_match_score("market_trace", ("cause",))
    assert score > 0
    # 无关方法卡（无主因/归因关键词）→ 0 或更低
    other = axis_match_score("general_verification", ("cause",))
    assert score >= other


def test_text_match_uses_diagnosis() -> None:
    """诊断文本含方法卡锚词 → 语义匹配得分 > 0。"""
    score = text_match_score("market_trace", "把外围情绪当成了结构性根源")
    assert score > 0


def test_retrieve_ranks_market_trace_top_for_cause_diagnosis() -> None:
    """cause 轴 + 「外围情绪当主因」诊断 → market_trace 排名最高。"""
    hits = retrieve_method_candidates(
        axes=("cause",),
        diagnosis_text="主因归因错误，把外围情绪当成了结构性根源",
    )
    assert hits, "应召回至少一张方法卡"
    assert hits[0].method_id == "market_trace"
    assert hits[0].score > 0


def test_retrieve_empty_when_no_signal() -> None:
    """无轴命中且无诊断文本 → 不产出命中（防噪声）。"""
    assert retrieve_method_candidates(axes=(), diagnosis_text="") == []


def test_retrieve_scans_all_method_ids_by_default() -> None:
    """缺省 method_ids 时扫描方法卡目录全部卡（B6 阶段 1 起为 2 张示范卡）。"""
    ids = list_method_ids()
    assert sorted(ids) == ["general_verification", "market_trace"]


# ────────────────────────── 方法候选：轴 + 诊断文本 ──────────────────────────


def test_candidate_from_error_axes_change_summary() -> None:
    """轴 + 诊断文本 → 对症 change_summary（不再是固定死表文案）。"""
    candidate = candidate_from_error_axes(
        candidate_id="c1",
        feature_id="market_trace",
        new_method_version="2",
        axes=("cause",),
        diagnosis_text="把外围情绪当主因，忽略了结构性根源",
    )
    assert "主因归因" in candidate.change_summary
    assert "外围情绪" in candidate.change_summary
    assert candidate.feature_id == "market_trace"
    assert candidate.method_version == "2"
