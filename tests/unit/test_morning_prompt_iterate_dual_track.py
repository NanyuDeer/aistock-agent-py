"""晨报 iterate 覆盖度改进（2026-12-31）：MORNING_PROMPT 结构性断言。

背景：2026-12-31 iterate 报告 dimension_1 覆盖度偏差（hit_rate 0.125、
new_coverage_rate 0.9474）。根因为晨报主题清单由盘前新闻线性推演、
缺少动量/资金维度、外盘结构性信号未转化为 A 股题材。本测试锁定三条提示词必须项：
1) 题材清单双轨结构（动量延续 A 轨 + 事件催化 B 轨，合计核心主线不超过 3 条）
2) 外盘 → A 股映射强制转化（含映射强度与历史联动）
3) 资金/风格标签独立区块（融资融券、深股通、宽基风格、条件式结论）
"""

from aistock_agent.prompts.workers.morning import MORNING_PROMPT


def test_prompt_requires_dual_track_structure() -> None:
    """题材清单必须拆成动量延续与事件催化双轨，并限制核心主线数量。"""
    assert "双轨结构" in MORNING_PROMPT
    assert "A 轨" in MORNING_PROMPT
    assert "B 轨" in MORNING_PROMPT
    assert "最多 3 条" in MORNING_PROMPT or "不超过 3 条" in MORNING_PROMPT
    assert "催化→行情时滞" in MORNING_PROMPT
    assert "当日可交易性" in MORNING_PROMPT


def test_prompt_requires_overseas_to_a_share_mapping() -> None:
    """隔夜外盘结构性板块必须转化为 A 股题材候选，并标注映射强度。"""
    assert "外盘→A股映射" in MORNING_PROMPT
    assert "映射强度" in MORNING_PROMPT
    assert "历史联动" in MORNING_PROMPT


def test_prompt_requires_capital_style_block() -> None:
    """必须单列「资金与风格标签」区块，覆盖两融/深股通/宽基风格与条件式结论。"""
    assert "资金与风格标签" in MORNING_PROMPT
    assert "融资融券" in MORNING_PROMPT
    assert "深股通" in MORNING_PROMPT
    assert "北证50" in MORNING_PROMPT
    assert "条件式结论" in MORNING_PROMPT


def test_prompt_keeps_existing_markers() -> None:
    """新增结构不得破坏既有标记与占位符。"""
    assert "{{MAJOR_EVENTS_CONTEXT}}" in MORNING_PROMPT
    assert "{{SENTIMENT_ICE_CONTEXT}}" in MORNING_PROMPT
    assert "<!--SECTOR_LIST_START-->" in MORNING_PROMPT
    assert "<!--SECTOR_LIST_END-->" in MORNING_PROMPT
    assert "## 今日焦点板块预测" in MORNING_PROMPT
