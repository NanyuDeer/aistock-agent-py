"""历史溯源工具（A3）— 读过去 N 个交易日的大盘溯源摘要，供预见 agent 按需调用。

北极星 §2.5/§3.7：预见 agent 要「联系之前的溯源情况形成预见性观点」，但历史不能预塞进
prompt（挤占上下文、也无法按需）——故以工具形式暴露，由模型在 ReAct 循环里自己决定何时读、
读多长窗口。

返回的是**事实序列**（每日 driver / 摘要 / 涨跌），不是判断：「趋势 vs 暂时、回归还是观望」
由 LLM 自己得出，落到 PredictionResult 的 evolution_narrative / phase（不新增字段）。

## 分层纪律：依赖倒置（照抄 sector_tools 的 predict_sector_trend 先例）

摘要聚合实现在层2 ``domain.attribution.historical_trace_summary``，工具层**不 import 业务层**
（六层原则4「工具独立可演化」，分层适应度测试会失败）。故此处只声明"需要什么能力"，
由组合根 ``main.py`` 启动时注入实现；未注入时工具返回明确的"未就绪"降级文本，不阻断 agent。

``expose=False``：内部工具，不进前端 /api/agent/skills 列表。注册进 ``advisor`` 组——
该组当前只有预见 agent 全量消费；review 按 ``_RESEARCH_TOOL_NAMES`` 白名单取工具，不外溢。
"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.tools import tool

from aistock_agent.config import settings
from aistock_agent.tools.base import safe_tool_call

#: 摘要载入实现签名：async (end_date, window) -> list[DailyTraceSummary]
#: （``DailyTraceSummary`` 属层2 domain，工具层不在类型层引用，故用 Any——
#:   分层适应度测试会拦 TYPE_CHECKING 下的跨层 import）
HistoricalTraceLoader = Callable[..., Awaitable[list[Any]]]

_loader_impl: HistoricalTraceLoader | None = None

#: 窗口上下限：下限 1（至少看昨天），上限 20（≈一个月交易日；再长只会把上下文喂满，
#: 与北极星 §3.8「省 token 不牺牲可达性」冲突——需要更长序列时由模型多次调用更窄窗口）。
_MIN_WINDOW = 1
_MAX_WINDOW = 20

#: driver_type → 展示标签（仅此层做中文渲染，driver 口径本身仍归 domain）。
_DRIVER_LABELS: dict[str, str] = {
    "policy_macro": "政策/宏观",
    "trend_fundamental": "产业趋势/基本面",
    "sector_rotation": "资金主线/轮动",
    "event_shock": "事件冲击",
    "transient_market": "短期情绪",
}

_STATUS_LABELS: dict[str, str] = {
    "confirmed": "已确认",
    "hypothesis": "假设",
    "insufficient": "依据不足",
    "not_applicable": "不适用",
}


def set_historical_trace_provider(loader: HistoricalTraceLoader) -> None:
    """注入历史溯源摘要实现（由组合根 ``main.py`` 启动时调用；测试可直接注入）。"""
    global _loader_impl
    _loader_impl = loader


def _clamp_window(window: int | None) -> int:
    """入参窗口 → 生效窗口。None → config；越界收敛（LLM 传 0/999 也不炸）。"""
    fallback = int(settings.regime_perspective_window)
    if window is None:
        return max(_MIN_WINDOW, min(_MAX_WINDOW, fallback))
    try:
        value = int(window)
    except (TypeError, ValueError):
        value = fallback
    return max(_MIN_WINDOW, min(_MAX_WINDOW, value))


def render_trace_summaries(history: Any, *, window: int) -> str:
    """结构化摘要 → 供 LLM 阅读的紧凑文本（升序；缺失字段标「未知」，缺口显式列出）。"""
    days: list[Any] = list(getattr(history, "days", []) or [])
    missing: list[str] = list(getattr(history, "missing_dates", []) or [])
    if not days:
        hint = f"（无归档日期：{'、'.join(missing)}）" if missing else ""
        return (
            f"过去 {window} 个交易日无历史溯源归档{hint}。"
            "请仅依据今日溯源结果与可用搜索继续分析，不要编造历史。"
        )
    lines = [f"过去 {window} 个交易日大盘溯源（按时间升序，共 {len(days)} 天有归档）："]
    for item in days:
        driver = _DRIVER_LABELS.get(item.driver_type or "", "未知")
        move = f"{item.magnitude:+.2f}%" if item.magnitude is not None else "未知"
        status = _STATUS_LABELS.get(item.attribution_status or "", "未知")
        confidence = item.confidence or "未知"
        summary = item.driver_summary or "（无主因摘要）"
        lines.append(
            f"- {item.date}｜驱动：{driver}（{status}/置信{confidence}）"
            f"｜上证：{move}｜主因：{summary}"
        )
    if missing:
        # PIT 纪律：缺口必须让阅读方看见，否则连续 3 天的归档会被误读成 3 天连续走势
        lines.append(
            f"未归档日（序列有缺口，判断趋势时请据此打折）：{'、'.join(missing)}"
        )
    return "\n".join(lines)


@tool
@safe_tool_call
async def read_historical_market_traces(window: int | None = None) -> str:
    """读取过去 N 个交易日的大盘溯源摘要（每天：驱动类型、主因结论、上证涨跌）。

    用于「跨期对比」：把今天的主因与历史序列对比，判断今日驱动是新的、持续的还是
    正在消退，从而决定当前现象是趋势性（拐点/持续）还是暂时性（会回归），
    并给出回归/持续/观望的长远判断。窗口默认 5 个交易日（可传 1-20）。
    历史归档缺失时返回空态提示，此时请仅依据今日溯源与搜索继续分析。
    """
    from aistock_agent.utils.date import shanghai_today

    loader = _loader_impl
    if loader is None:
        # 组合根未注入：只降级本工具，不让预见 agent 失败（历史读不到 ≠ 分析不能做）
        return (
            "历史溯源能力未就绪（摘要实现未注入），本次请仅依据今日溯源结果继续分析，"
            "不要编造历史。"
        )
    effective = _clamp_window(window)
    history = await loader(end_date=shanghai_today().isoformat(), window=effective)
    return render_trace_summaries(history, window=effective)


# ── 自注册到 Tool Registry ──────────────────────────────────────────
from aistock_agent.tools.registry import register  # noqa: E402

# 预见 agent 工具组（advisor）；内部工具不暴露给前端 /skills
register(
    "advisor",
    read_historical_market_traces,
    capabilities=["indicator"],
    expose=False,
)
