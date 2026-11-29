"""P2 改动 3 单元测试：iterate 接入错误标签（direction_wrong/cause_wrong/overconfidence）。

覆盖：
- classify_attribution_errors 纯函数派生口径（含互斥与置信度阈值）；
- evaluate_attribution 产出 error_tags（ScoreDetail.error_tags + score_detail_payload 序列化）。
"""

import json
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.iterate.evaluator import evaluate_attribution, score_detail_payload
from aistock_agent.research.verification.error_tags import classify_attribution_errors

# ────────────────────────── 纯函数：派生口径 ──────────────────────────


def test_direction_wrong_alone() -> None:
    """方向判错（GT 非 neutral、agent 方向不命中）→ direction_wrong（无 overconfidence）。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence="medium",
    ) == ("direction_wrong",)


def test_direction_wrong_high_confidence_adds_overconfidence() -> None:
    """方向判错且 GT 置信度 high → direction_wrong + overconfidence。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence="high",
    ) == ("direction_wrong", "overconfidence")


def test_cause_wrong_when_direction_right_but_drivers_low() -> None:
    """方向正确但驱动命中不足 → cause_wrong（与 direction_wrong 互斥）。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.0,
        confidence="high",
    ) == ("cause_wrong",)


def test_no_tag_when_all_match() -> None:
    """方向与驱动都命中 → 无标签。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.5,
        confidence="high",
    ) == ()


def test_excluded_dims_not_tagged() -> None:
    """GT direction=neutral / drivers=[]（维度被重归一化剔除）→ 不误标错误标签。"""
    assert classify_attribution_errors(
        direction_present=False, direction_score=0.0,
        drivers_present=False, drivers_score=0.0,
        confidence="high",
    ) == ()


def test_cause_wrong_uses_threshold_boundary() -> None:
    """驱动维满分 0.5，0.25 为阈值：0.25 命中不算 cause_wrong，0.24 算。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.25,
        confidence="medium",
    ) == ()
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.2,
        drivers_present=True, drivers_score=0.24,
        confidence="medium",
    ) == ("cause_wrong",)


def test_unknown_confidence_not_overconfident() -> None:
    """GT 置信度缺失/未知 → 保守 0.0，不触发 overconfidence。"""
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence=None,
    ) == ("direction_wrong",)
    assert classify_attribution_errors(
        direction_present=True, direction_score=0.0,
        drivers_present=True, drivers_score=0.5,
        confidence="unknown",
    ) == ("direction_wrong",)


# ────────────────────────── evaluate_attribution 集成 ──────────────────────────

GT = {
    "gt_id": "gt_x",
    "confidence": "high",
    "attribution": {
        "direction": "bullish",
        "drivers": ["隔夜美股暴涨", "外盘传导"],
        "transmission_path": ["美股 → A股高开"],
        "affected_sectors": ["半导体", "算力", "新能源"],
    },
}


def _mock_llm_extract(direction: str, drivers: list[str], sectors: list[str]) -> object:
    payload = {"direction": direction, "drivers": drivers, "sectors": sectors}
    return type("R", (), {"content": json.dumps(payload)})()


def _mock_driver_judge(hit: int, total: int, quotes: list[str] | None = None) -> object:
    payload = {"hit_count": hit, "total_count": total}
    if quotes is not None:
        payload["quotes"] = quotes
    return type("R", (), {"content": json.dumps(payload)})()


@pytest.mark.asyncio
async def test_evaluate_attribution_direction_wrong_high_confidence() -> None:
    """方向判错 + agent 自报 high 置信度 → error_tags 含 direction_wrong + overconfidence。"""
    with patch("aistock_agent.model.llm.get_deep_think") as factory:
        factory.return_value.ainvoke = AsyncMock(
            side_effect=[
                _mock_llm_extract("bearish", ["国内政策收紧"], ["银行"]),
                _mock_driver_judge(0, 2),
            ]
        )
        score = await evaluate_attribution(
            "偏空解读", GT, agent_structured={"confidence": "high"}
        )
    assert score.direction == 0.0
    assert set(score.error_tags) == {"direction_wrong", "overconfidence"}


@pytest.mark.asyncio
async def test_evaluate_attribution_confidence_uses_agent_not_gt() -> None:
    """D14 口径1：overconfidence 用 agent 自报置信度，GT high 不背锅。

    GT confidence=high 但 agent 结构化自报 low → 不应出现 overconfidence
    （GT 高可信不代表 agent 自己高自信）。
    """
    with patch("aistock_agent.model.llm.get_deep_think") as factory:
        factory.return_value.ainvoke = AsyncMock(
            side_effect=[
                _mock_llm_extract("bearish", ["国内政策收紧"], ["银行"]),
                _mock_driver_judge(0, 2),
            ]
        )
        score = await evaluate_attribution(
            "偏空解读", GT, agent_structured={"confidence": "low"}
        )
    assert score.direction == 0.0
    assert "direction_wrong" in score.error_tags
    assert "overconfidence" not in score.error_tags


@pytest.mark.asyncio
async def test_evaluate_attribution_cause_wrong_when_direction_hit() -> None:
    """方向命中但驱动零命中 → cause_wrong（GT 方向正确、驱动维命中不足）。"""
    gt = {
        "gt_id": "gt_y",
        "confidence": "medium",
        "attribution": {
            "direction": "bullish",
            "drivers": ["隔夜美股暴涨"],
            "affected_sectors": [],
            "corpus": "财联社：A股高开",
        },
    }
    with patch("aistock_agent.model.llm.get_deep_think") as factory:
        factory.return_value.ainvoke = AsyncMock(
            side_effect=[
                _mock_llm_extract("bullish", ["别的驱动"], []),
                _mock_driver_judge(0, 1),
            ]
        )
        score = await evaluate_attribution("外盘传导", gt)
    assert score.direction > 0
    assert score.error_tags == ("cause_wrong",)


@pytest.mark.asyncio
async def test_score_detail_payload_includes_error_tags() -> None:
    """score_detail_payload 序列化 error_tags（下游实验记录/报告可读）。"""
    from aistock_agent.iterate.evaluator import ScoreDetail

    payload = score_detail_payload(
        ScoreDetail(0.0, 0.0, 0.0, 0.0, error_tags=("direction_wrong", "overconfidence"))
    )
    assert payload["error_tags"] == ["direction_wrong", "overconfidence"]
