"""板块工具 — 通过 Node.js /internal/* API 获取板块数据。

``predict_sector_trend`` 是「动作型工具」：它触发一条业务编排（影响持续性预判），
而预判实现在层2 ``domain.prediction``。按六层原则4「工具独立可演化，不跟编排
绑死」，工具层**不 import 业务层**，改为声明"需要什么能力"、由组合根注入实现
（依赖倒置）。

北极星 §3.6「同一个研究内核只建一次」：预判逻辑只有一份（prediction_service），
工具只是把它暴露给对话，不复制、不重写。
"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.tools import tool

from aistock_agent.tools.base import safe_tool_call
from aistock_agent.tools.data.data_client import node_api

#: 预判实现签名：async (report_date, sector_name, sector_snapshot) -> prediction|None
SectorPredictor = Callable[..., Awaitable[Any]]
#: 渲染实现签名：(prediction) -> markdown 文本
SectorPredictionRenderer = Callable[[Any], str]

_predict_sector_impl: SectorPredictor | None = None
_render_prediction_impl: SectorPredictionRenderer | None = None


def set_sector_prediction_provider(
    predictor: SectorPredictor,
    renderer: SectorPredictionRenderer,
) -> None:
    """注入板块预判实现（由组合根 ``main.py`` 启动时调用；测试可直接注入）。"""
    global _predict_sector_impl, _render_prediction_impl
    _predict_sector_impl = predictor
    _render_prediction_impl = renderer


@tool
@safe_tool_call
async def get_leader_stocks(tag_code: str) -> str:
    """查询板块龙头股

    Args:
        tag_code: 板块代码，如 BK0475（白酒）
    """
    data = await node_api.get(f"/internal/leader/{tag_code}")
    if not data:
        return f"未找到板块 {tag_code} 的龙头股数据"
    return _format_leaders(data)


@tool
@safe_tool_call
async def get_wind_leaders() -> str:
    """查询风口龙头分析数据（热门板块 + 各板块龙头股），用于市场情绪与主线研判

    数据来源：Node.js WindLeaderService，返回 top 热门板块及其 main_stocks。
    """
    data = await node_api.get("/internal/wind-leaders")
    if not data:
        return "暂无风口龙头数据"
    return _format_wind_leaders(data)


@tool
@safe_tool_call
async def predict_sector_trend(sector_name: str) -> str:
    """板块影响持续性预判（Spec D · 预判环 · 对话补充入口）

    用户询问板块**未来走势 / 能否持续 / 还会不会涨跌**时调用：对指定板块产出
    短线(1-5交易日)/中线(1-4周)/长线(1-6月)三档影响持续性推演（hypothesis）。
    内部统一走注入的预判实现（生产是 domain.prediction.prediction_service.predict_sector，
    与主链级联同一入口；落库 source_type="sector_prediction" → 16:00 到期验证 →
    板块预判迭代样本）。

    Args:
        sector_name: 板块中文名，如 存储、半导体、白酒（带"板块/概念/行业"后缀亦可）；非 BK 码
    """
    from aistock_agent.utils.date import shanghai_today

    name = (sector_name or "").strip()
    if not name:
        return "缺少板块名称，无法预判。请用 get_wind_leaders 或用户问题确认板块中文名"
    predictor = _predict_sector_impl
    renderer = _render_prediction_impl
    if predictor is None or renderer is None:
        return "板块预判能力未就绪（预判实现未注入），请稍后重试或联系维护者。"
    prediction = await predictor(
        report_date=shanghai_today().isoformat(),
        sector_name=name,
        sector_snapshot={},
    )
    if prediction is None:
        return (
            f"板块【{name}】暂无法预判（板块解析失败或推演未产出）。"
            "可先用 get_wind_leaders 了解板块热度与主线再评估"
        )
    return renderer(prediction)


def _format_leaders(data: dict[str, object]) -> str:
    """格式化龙头股数据（Tushare 返回 tag_code + leaders 数组）"""
    tag_name = data.get("tag_code", data.get("tag_name", "未知板块"))
    leaders_raw = data.get("leaders", [])
    if not isinstance(leaders_raw, list) or not leaders_raw:
        return f"板块【{tag_name}】暂无龙头股数据"

    lines = [f"板块【{tag_name}】龙头股："]
    for i, stock in enumerate(leaders_raw[:5], 1):
        if not isinstance(stock, dict):
            continue
        name = stock.get("name", "-")
        code = stock.get("code", "-")
        change_pct = stock.get("change_pct", "-")
        reason = stock.get("reason", "")
        lines.append(f"  {i}. {name}({code}) 涨跌: {change_pct}%  {reason}")
    return "\n".join(lines)


def _format_wind_leaders(data: dict[str, object]) -> str:
    """格式化风口龙头数据 → 长线链简报 + 短线链简报（供早上风口龙头 agent 生成综合报告）"""
    update_time = data.get("update_time", "")
    sectors_raw = data.get("hot_sectors", [])
    if not isinstance(sectors_raw, list) or not sectors_raw:
        return "暂无风口龙头数据"
    lines = [f"风口龙头（更新: {update_time}）"] if update_time else ["风口龙头"]
    long_board = [
        s for s in sectors_raw
        if isinstance(s, dict) and s.get("cycle") in ("long", "both")
    ]
    short_board = [
        s for s in sectors_raw
        if isinstance(s, dict) and (s.get("cycle") or "short") in ("short", "both")
    ]

    def fmt_sector(s: dict[str, object]) -> str:
        ai = s.get("ai_analysis") or {}
        if not isinstance(ai, dict):
            ai = {}
        name = s.get("name", "未知板块")
        today = s.get("today_change", "-")
        leader = s.get("leading_stock", "-")
        return (
            f"{name} 今日涨幅{today}% 龙头{leader} "
            f"长线{ai.get('long_term_days', 0)}天/置信{ai.get('long_confidence', 0)}："
            f"{ai.get('long_reason', '-')} "
            f"短线{ai.get('short_term_days', 0)}天/热度{ai.get('short_heat', 0)}："
            f"{ai.get('short_reason', '-')}"
        )

    if long_board:
        lines.append("【长线链研判】")
        for i, s in enumerate(long_board[:8], 1):
            lines.append(f"  {i}. {fmt_sector(s)}")
    if short_board:
        lines.append("【短线链研判】")
        for i, s in enumerate(short_board[:8], 1):
            lines.append(f"  {i}. {fmt_sector(s)}")
    return "\n".join(lines)


# ── 自注册到 Tool Registry ──────────────────────────────────────────
from aistock_agent.tools.registry import register  # noqa: E402

register("sector", get_leader_stocks, capabilities=["quote"])
register("sector", get_wind_leaders, capabilities=["quote"])
register("sector", predict_sector_trend, capabilities=["indicator"])
register("wind_leader", get_wind_leaders)
# advisor agent 复用
register("advisor", get_leader_stocks)
