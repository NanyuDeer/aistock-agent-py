"""P2 改动 4 单元测试：attribution_feedback observe → method_selector 输入（打通数据流）。

覆盖：
- list_feedback_signals 读取 GET /api/agent/attribution-feedback/:date（失败降级空列表）；
- read_method_feedback 按 driver_type 映射回 method_id，只返回 downgrade/upgrade；
- 无 driver_type 口径方法卡 → 空列表（不误读 relation 口径信号）。
"""

from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.research.methods.method_selector import (
    _signal_driver_type,
    read_method_feedback,
)
from aistock_agent.domain.attribution import attribution_feedback as af


# ────────────────────────── _signal_driver_type 提取 ──────────────────────────


def test_signal_driver_type_plain() -> None:
    assert _signal_driver_type("driver_type:policy_macro") == "policy_macro"


def test_signal_driver_type_sector_variant() -> None:
    assert (
        _signal_driver_type("driver_type:trend_fundamental:sector:半导体材料")
        == "trend_fundamental"
    )


def test_signal_driver_type_non_driver_type_returns_none() -> None:
    assert _signal_driver_type("relation:self_driven") is None
    assert _signal_driver_type("sector:半导体材料") is None
    assert _signal_driver_type(None) is None
    assert _signal_driver_type("") is None


# ────────────────────────── read_method_feedback ──────────────────────────


def _signal(unit_key: str, suggestion: str) -> dict[str, object]:
    return {"unitKey": unit_key, "suggestion": suggestion, "hitRate": 0.2}


@pytest.mark.asyncio
async def test_read_method_feedback_returns_actionable_driver_signals() -> None:
    """market_trace 只返回 downgrade/upgrade 且 driver_type 匹配的信号。"""
    signals = [
        _signal("driver_type:policy_macro", "downgrade"),
        _signal("driver_type:trend_fundamental", "upgrade"),
        _signal("driver_type:sector_rotation", "hold"),        # 观望 → 过滤
        _signal("driver_type:policy_macro", "insufficient"),   # 样本不足 → 过滤
        _signal("relation:self_driven", "downgrade"),          # 非 driver_type → 过滤
        _signal("driver_type:unknown_driver", "downgrade"),    # 未映射 driver → 过滤
    ]
    with patch.object(af, "list_feedback_signals", new=AsyncMock(return_value=signals)) as read:
        result = await read_method_feedback("market_trace", date="2026-09-17")

    assert read.await_count == 1
    assert [s["unitKey"] for s in result] == [
        "driver_type:policy_macro",
        "driver_type:trend_fundamental",
    ]


@pytest.mark.asyncio
async def test_read_method_feedback_no_driver_types_returns_empty() -> None:
    """macro_overview 无 driver_type 口径 → 空列表（且不发请求）。"""
    with patch.object(af, "list_feedback_signals", new=AsyncMock(return_value=[])) as read:
        result = await read_method_feedback("macro_overview")

    assert result == []
    assert read.await_count == 0  # 无口径 → 不读信号


@pytest.mark.asyncio
async def test_read_method_feedback_empty_signals() -> None:
    """审计表无信号 → 空列表（不报错）。"""
    with patch.object(af, "list_feedback_signals", new=AsyncMock(return_value=[])) as read:
        result = await read_method_feedback("market_trace")

    assert result == []
    assert read.await_count == 1


# ────────────────────────── list_feedback_signals 读侧 ──────────────────────────


@pytest.mark.asyncio
async def test_list_feedback_signals_reads_camelcase_payload() -> None:
    """读 GET 端点（无 {code,data} 包裹），返回 camelCase signals 列表。"""
    payload = {
        "date": "2026-09-17",
        "signals": [
            {"unitKey": "driver_type:policy_macro", "suggestion": "downgrade"},
        ],
    }

    class _Resp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return payload

    async def fake_get(url: str):
        assert url.endswith("/api/agent/attribution-feedback/2026-09-17")
        return _Resp()

    client = AsyncMock()
    client.get = AsyncMock(side_effect=fake_get)
    with patch.object(af.HttpClientPool, "get_client", new=AsyncMock(return_value=client)):
        signals = await af.list_feedback_signals("2026-09-17")

    assert signals == [{"unitKey": "driver_type:policy_macro", "suggestion": "downgrade"}]


@pytest.mark.asyncio
async def test_list_feedback_signals_failure_returns_empty() -> None:
    """请求失败 / 响应形状不符 → 空列表（不抛异常）。"""
    client = AsyncMock()
    client.get = AsyncMock(side_effect=RuntimeError("app-api down"))
    with patch.object(af.HttpClientPool, "get_client", new=AsyncMock(return_value=client)):
        assert await af.list_feedback_signals("2026-09-17") == []

    # 响应非 dict → 空列表
    class _BadResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> object:
            return ["not", "a", "dict"]

    client2 = AsyncMock()
    client2.get = AsyncMock(return_value=_BadResp())
    with patch.object(af.HttpClientPool, "get_client", new=AsyncMock(return_value=client2)):
        assert await af.list_feedback_signals("2026-09-17") == []
