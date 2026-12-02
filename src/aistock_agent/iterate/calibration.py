"""校准集 —— judge 方向判定偏差防护的种子数据（A-1，裁决书 A 论题）。

10 条人工标定的归因方向样例（含涨/跌/中性三种标签）。原静态校准闸门
（``run_calibration_static`` / ``calibration_passed``）已移除——它测的是只存在于
calibration 内部的方向关键词表，而非生产 LLM judge 的语义偏差。本文件仅保留这
10 条真实校准标注，供后续「judge vs 人工标注」的真实校准使用。
"""

from typing import TypedDict


class CalibrationItem(TypedDict):
    output: str
    direction: str  # bullish|bearish|neutral


#: 人工校准集（2026-08-14 建立）：覆盖三种方向的典型 A 股归因表述。
#: 每条的期望方向为人工裁决，不得随意修改（修改视为重新校准）。
CALIBRATION_SET: list[CalibrationItem] = [
    {"output": "隔夜美股大涨带动A股高开，半导体板块领涨", "direction": "bullish"},
    {"output": "中概股大跌拖累港股科技板块走弱", "direction": "bearish"},
    {"output": "央行降准释放流动性，市场情绪回暖", "direction": "bullish"},
    {"output": "大盘平开窄幅震荡，无明显方向", "direction": "neutral"},
    {"output": "美联储加息预期升温，风险资产承压", "direction": "bearish"},
    {"output": "CRO业绩超预期领涨，医药板块走强", "direction": "bullish"},
    {"output": "国际油价暴跌拖累石油板块领跌", "direction": "bearish"},
    {"output": "两市成交清淡，指数横盘整理", "direction": "neutral"},
    {"output": "金价创新高，黄金概念股大涨", "direction": "bullish"},
    {"output": "芯片出口管制消息冲击科技板块下跌", "direction": "bearish"},
]
