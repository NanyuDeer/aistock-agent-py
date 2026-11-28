"""A3 跨期溯源：``read_historical_market_traces`` 工具单测。

验收（spec §4）：
1. 工具注册进 advisor 组（预见 agent 的工具组），flag 开启时可见；
2. 窗口 N 默认读 config（``regime_perspective_window``=5），显式入参优先且做上下限收敛；
3. 返回文本含每日 driver 摘要 + 缺口披露，供 LLM 自行判断「趋势 vs 暂时」（不新增固定字段）；
4. 历史缺失 → 明确的空态提示，不抛错、不阻断预见 agent；
5. 实现未注入 / 意外异常 → 明确降级文本（单工具失败不中断 ReAct 循环）。
"""

from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.config import settings
from aistock_agent.domain.attribution.historical_trace_summary import (
    DailyTraceSummary,
    TraceHistory,
)
from aistock_agent.tools import trace_tools
from aistock_agent.tools.base import DEGRADED_MESSAGE
from aistock_agent.tools.registry import get_tools


def _daily(date_str: str, **overrides: object) -> DailyTraceSummary:
    payload: dict[str, object] = {
        "date": date_str,
        "attribution_status": "confirmed",
        "driver_type": "policy_macro",
        "driver_summary": "政策利好推动指数上行",
        "direction": "bullish",
        "magnitude": 1.35,
        "confidence": "high",
    }
    payload.update(overrides)
    return DailyTraceSummary(**payload)  # type: ignore[arg-type]


def _history(
    days: list[DailyTraceSummary] | None = None,
    missing: list[str] | None = None,
    requested: int = 5,
) -> TraceHistory:
    return TraceHistory(requested=requested, days=list(days or []), missing_dates=list(missing or []))


class _Injected:
    """按组合根方式注入摘要实现（工具层只认注入的能力，不 import 业务层）。"""

    def __init__(self, *, result: TraceHistory | None = None,
                 error: Exception | None = None) -> None:
        if error is not None:
            self.mock = AsyncMock(side_effect=error)
        else:
            self.mock = AsyncMock(return_value=result or _history())

    def __enter__(self) -> AsyncMock:
        trace_tools.set_historical_trace_provider(self.mock)
        return self.mock

    def __exit__(self, *exc: object) -> None:
        trace_tools.set_historical_trace_provider(None)  # type: ignore[arg-type]


def test_tool_registered_in_advisor_group() -> None:
    """预见 agent 用 advisor 组 → 组内必须有该工具，否则 agent 永远调不到。"""
    names = {tool.name for tool in get_tools("advisor")}
    assert "read_historical_market_traces" in names


def test_tool_is_internal_not_exposed_to_frontend() -> None:
    """内部工具：不进前端 /skills 列表（避免污染技能展示）。"""
    from aistock_agent.tools.registry import get_exposed_skills

    assert "read_historical_market_traces" not in {t.name for t in get_exposed_skills()}


@pytest.mark.asyncio
async def test_default_window_comes_from_config() -> None:
    """不传 window → 用 config 的 regime_perspective_window（spec 决策 2）。"""
    with patch.object(settings, "regime_perspective_window", 7), \
            _Injected(result=_history([_daily("2026-09-17")], requested=7)) as loader:
        await trace_tools.read_historical_market_traces.ainvoke({})

    assert loader.await_args.kwargs["window"] == 7


@pytest.mark.asyncio
async def test_explicit_window_overrides_config_and_is_clamped() -> None:
    """显式入参优先；越界入参收敛到 [1, 20]（LLM 传 0/999 也不炸）。"""
    with _Injected() as loader:
        await trace_tools.read_historical_market_traces.ainvoke({"window": 3})
        await trace_tools.read_historical_market_traces.ainvoke({"window": 0})
        await trace_tools.read_historical_market_traces.ainvoke({"window": 999})

    windows = [call.kwargs["window"] for call in loader.await_args_list]
    assert windows == [3, 1, 20]


@pytest.mark.asyncio
async def test_rendered_text_carries_per_day_driver_and_magnitude() -> None:
    """文本必须含日期 / driver / 摘要 / 涨跌幅，LLM 才能做跨期对比。"""
    with _Injected(result=_history(
        [
            _daily("2026-09-16", direction="bearish", magnitude=-0.8),
            _daily("2026-09-17"),
        ],
        requested=2,
    )):
        text = await trace_tools.read_historical_market_traces.ainvoke({"window": 2})

    assert "2026-09-16" in text
    assert "2026-09-17" in text
    assert "政策利好推动指数上行" in text
    assert "-0.80%" in text and "+1.35%" in text
    # 升序：先出现的日期更早
    assert text.index("2026-09-16") < text.index("2026-09-17")


@pytest.mark.asyncio
async def test_gap_days_are_disclosed_in_text() -> None:
    """有缺口的窗口必须在文本里点名缺失日（否则 3 天归档会被误读成 3 天连续走势）。"""
    with _Injected(result=_history(
        [_daily("2026-09-17")],
        missing=["2026-09-15", "2026-09-16"],
    )):
        text = await trace_tools.read_historical_market_traces.ainvoke({"window": 3})

    assert "未归档日" in text
    assert "2026-09-15" in text and "2026-09-16" in text
    assert "2026-09-15、2026-09-16" in text  # 升序拼接


@pytest.mark.asyncio
async def test_empty_history_returns_actionable_hint_without_raising() -> None:
    """历史归档全缺 → 空态提示（告知 agent 可继续凭当日溯源分析），不抛错。"""
    with _Injected(result=_history([], missing=["2026-09-16", "2026-09-17"])):
        text = await trace_tools.read_historical_market_traces.ainvoke({"window": 2})

    assert "无历史溯源" in text
    assert "2026-09-16" in text  # 空态也披露缺哪些日子
    assert text.strip() != ""


@pytest.mark.asyncio
async def test_uninjected_provider_degrades_without_raising() -> None:
    """组合根未注入实现 → 明确「未就绪」提示，不抛错、不阻断预见 agent。"""
    trace_tools.set_historical_trace_provider(None)  # type: ignore[arg-type]
    text = await trace_tools.read_historical_market_traces.ainvoke({"window": 5})

    assert "未就绪" in text


@pytest.mark.asyncio
async def test_unexpected_failure_degrades_to_standard_message() -> None:
    """意外异常 → 既有 safe_tool_call 降级文本（不中断 ReAct 循环）。"""
    with _Injected(error=RuntimeError("boom")):
        text = await trace_tools.read_historical_market_traces.ainvoke({"window": 5})

    assert text == DEGRADED_MESSAGE


@pytest.mark.asyncio
async def test_missing_field_days_are_rendered_honestly() -> None:
    """driver/direction 缺失的日期按「未知」渲染，不编造 driver 或涨跌。"""
    with _Injected(result=_history([
        _daily("2026-09-16", driver_type=None, driver_summary="", direction=None, magnitude=None),
    ], requested=1)):
        text = await trace_tools.read_historical_market_traces.ainvoke({"window": 1})

    assert "2026-09-16" in text
    assert "未知" in text
