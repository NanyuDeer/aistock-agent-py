"""晨报 iterate 覆盖度改进：MORNING_PROMPT 结构性断言。

背景：2026-12-11 iterate 报告 dimension_1 覆盖度偏差（hit_rate 0.2857、
new_coverage_rate 0.7）。根因为看空表达颗粒度粗、缺少题材/事件扫描、抱旧主线。
本测试锁定三条提示词必须项，防止回退：
1) 细分概念拆解
2) 题材与事件扫描
3) 主线续列配额
"""

from aistock_agent.prompts.workers.morning import MORNING_PROMPT


def test_prompt_requires_sub_concept_breakdown() -> None:
    """每条主线必须下钻 2-4 个细分概念，禁止聚合类目作为唯一条目。"""
    assert "细分概念拆解" in MORNING_PROMPT
    assert "2-4 个" in MORNING_PROMPT or "2-4个" in MORNING_PROMPT


def test_prompt_requires_theme_event_scan() -> None:
    """必须单列「题材与事件扫描」一节，扫描非主线候选主题。"""
    assert "题材与事件扫描" in MORNING_PROMPT
    assert "3-5 个" in MORNING_PROMPT or "3-5个" in MORNING_PROMPT


def test_prompt_caps_mainline_carryover_quota() -> None:
    """沿用前一交易日主线不得超过 50%，且需增量催化证据。"""
    assert "主线续列配额" in MORNING_PROMPT
    assert "50%" in MORNING_PROMPT


def test_prompt_keeps_existing_markers() -> None:
    """新增结构不得破坏既有标记与占位符。"""
    assert "{{MAJOR_EVENTS_CONTEXT}}" in MORNING_PROMPT
    assert "{{SENTIMENT_ICE_CONTEXT}}" in MORNING_PROMPT
    assert "<!--SECTOR_LIST_START-->" in MORNING_PROMPT
    assert "<!--SECTOR_LIST_END-->" in MORNING_PROMPT
    assert "## 今日焦点板块预测" in MORNING_PROMPT
