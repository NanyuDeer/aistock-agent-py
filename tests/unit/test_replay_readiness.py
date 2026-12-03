"""回放就绪验收：morning / midday / broadcast_evening 三件套 + 共享切片读取 + 隔离。

失败预期（实现前）：
- `_build_state` 三者落入 event 的 `messages` 兜底形状；
- 三者不在 `REPLAY_READY_AGENTS`，morning 也没有 adapter；
- `NodeApiClient.get/get_analysis_report` 不服务 `/internal/analysis-reports/...` 切片；
- `get_intraday_sectors` 经 `_get_dict` 绕过 `get`，回放会触达真实网络；
- morning 顶层 from-import 的缓存/归档函数未被 patch，回放会读 Redis / 写 run archive。
"""

from unittest import mock
from unittest.mock import AsyncMock

import pytest

from aistock_agent.iterate import replay_layer
from aistock_agent.iterate.adapters import get_adapter, iterable_agent_ids
from aistock_agent.iterate.replay_layer import (
    apply_replay_patches,
    remove_replay_patches,
)
from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS, _build_state

_TRADE_DATE = "2026-07-31"
_REPLAY_WAVE1 = ("morning", "midday", "broadcast_evening")


def _case() -> dict[str, object]:
    """构造含新切片字段的合成案例（只用于单测，不落盘、不产片）。"""
    return {
        "case_id": f"case_{_TRADE_DATE}_replay_wave1",
        "agent_id": "morning",
        "event_title": "回放就绪验收",
        "event_time": f"{_TRADE_DATE}T08:30:00+08:00",
        "window_before": {
            "cls_telegraph": [
                {
                    "time": f"{_TRADE_DATE}T07:00:00+08:00",
                    "title": "隔夜美股收涨",
                    "content": "纳指涨 2%",
                    "url": "https://cls.cn/detail/1",
                }
            ],
            "market_snapshot": {"trade_date": _TRADE_DATE},
            "global_markets": [
                {
                    "ticker": "^IXIC",
                    "change_pct": 2.0,
                    "asof": f"{_TRADE_DATE}T04:00:00+08:00",
                }
            ],
            "morning_report": {
                "report_type": "morning",
                "report_date": _TRADE_DATE,
                "content": {
                    "display_report": {"details": "隔夜美股走强，A股开盘预期偏暖。"}
                },
            },
            "brief_evening": {
                "id": 7,
                "report_type": "brief_evening",
                "report_date": _TRADE_DATE,
                "content": {
                    "schema_version": "brief.v1",
                    "items": [{"title": "归因结论", "conclusion": "量能不足导致指数分化。"}],
                },
            },
            "intraday_sectors": {
                "indexes": {"上证指数": {"change_pct": 0.5}},
                "breadth": {"up": 3000, "down": 1800},
                "gainers": [{"name": "半导体", "change_pct": 2.1}],
                "losers": [],
                "availability": "available",
            },
        },
        "meta": {"trade_date": _TRADE_DATE},
    }


def _window() -> dict[str, object]:
    window = _case()["window_before"]
    assert isinstance(window, dict)
    return window


@pytest.mark.parametrize(
    ("agent_id", "expected"),
    [
        ("morning", {"report_date": _TRADE_DATE}),
        ("midday", {"report_date": _TRADE_DATE}),
        (
            "broadcast_evening",
            {"brief_type": "evening", "report_date": _TRADE_DATE},
        ),
    ],
)
def test_build_state_not_event_fallback(
    agent_id: str, expected: dict[str, object]
) -> None:
    """三者必须走自己的 state 分支，不得落入 event 的 messages 兜底。"""
    state = _build_state(agent_id, _case())
    assert state == expected
    assert "messages" not in state


def test_replay_ready_agents_cover_replay_wave1() -> None:
    """三者必须登记进 REPLAY_READY_AGENTS，且 ready ⊆ iterable。"""
    assert set(_REPLAY_WAVE1) <= REPLAY_READY_AGENTS
    assert REPLAY_READY_AGENTS <= set(iterable_agent_ids())


def test_morning_adapter_registered_for_replay() -> None:
    """morning 必须新增 iterate adapter（含回放 data_deps / briefing 评分器）。"""
    adapter = get_adapter("morning")
    assert adapter.module_path == "aistock_agent.agents.workers.morning"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "briefing"
    assert adapter.data_deps == {
        "news": "cls_telegraph",
        "market": "market_snapshot",
        "global": "global_markets",
    }
    assert adapter.case_sources == ()


@pytest.mark.asyncio
async def test_analysis_report_slice_reads_morning_and_brief_evening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get/get_analysis_report 按 path/参数读切片；未命中返回 None 且不触网。"""
    snapshot = _window()
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    apply_replay_patches(get_adapter("review"))
    try:
        from aistock_agent.tools.data.data_client import NodeApiClient, node_api

        with mock.patch.object(
            NodeApiClient,
            "_request",
            new=AsyncMock(side_effect=AssertionError("回放不应触网")),
        ) as request_spy:
            morning_report = await node_api.get_analysis_report("morning", _TRADE_DATE)
            brief_evening = await node_api.get_analysis_report(
                "brief_evening", _TRADE_DATE
            )
            assert morning_report == snapshot["morning_report"]
            assert brief_evening == snapshot["brief_evening"]
            assert await node_api.get_analysis_report("review", _TRADE_DATE) is None
            assert await node_api.get_analysis_report("morning", "2026-07-30") is None
            request_spy.assert_not_called()
    finally:
        remove_replay_patches()


@pytest.mark.asyncio
async def test_node_get_path_serves_analysis_report_slice() -> None:
    """共享 node_read 也按 /internal/analysis-reports/... 路径返回切片。"""
    snapshot = _window()
    reader = replay_layer._make_service_node_reader(snapshot)
    assert (
        await reader(f"/internal/analysis-reports/morning/{_TRADE_DATE}")
        == snapshot["morning_report"]
    )
    assert (
        await reader(f"/internal/analysis-reports/brief_evening/{_TRADE_DATE}")
        == snapshot["brief_evening"]
    )
    assert await reader("/internal/analysis-reports/morning/2026-07-30") is None
    assert await reader(f"/internal/analysis-reports/review/{_TRADE_DATE}") is None


@pytest.mark.asyncio
async def test_intraday_sectors_isolated_without_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_intraday_sectors 必须读切片字段；缺失返回 None，不得走 _request。"""
    snapshot = _window()
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    apply_replay_patches(get_adapter("review"))
    try:
        from aistock_agent.tools.data.data_client import NodeApiClient, node_api

        with mock.patch.object(
            NodeApiClient,
            "_request",
            new=AsyncMock(side_effect=AssertionError("回放不应触网")),
        ) as request_spy:
            sectors = await node_api.get_intraday_sectors()
            assert sectors == snapshot["intraday_sectors"]
            request_spy.assert_not_called()
    finally:
        remove_replay_patches()


@pytest.mark.asyncio
async def test_morning_cache_and_archive_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """morning 顶层 from-import 的缓存/归档绑定名必须被 patch。"""
    snapshot = _window()
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    from aistock_agent.agents.workers import morning

    with (
        mock.patch.object(
            morning, "get_cached_briefing", new=AsyncMock(return_value="cached")
        ) as cached_spy,
        mock.patch.object(morning, "set_cached_briefing", new=AsyncMock()) as set_spy,
        mock.patch.object(
            morning, "try_set_cached_market_push_sent", new=AsyncMock(return_value=True)
        ) as push_spy,
        mock.patch.object(
            morning, "release_cached_market_push_sent", new=AsyncMock()
        ) as release_spy,
        mock.patch.object(
            morning, "archive_morning", return_value=None
        ) as archive_spy,
        mock.patch.object(
            morning, "write_run_archive", return_value=None
        ) as run_archive_spy,
    ):
        apply_replay_patches(get_adapter("review"))
        try:
            assert await morning.get_cached_briefing() is None
            await morning.set_cached_briefing("x")
            assert await morning.try_set_cached_market_push_sent("m", "h") is False
            await morning.release_cached_market_push_sent("m", "h")
            assert morning.archive_morning("x", _TRADE_DATE) is True
            assert (
                morning.write_run_archive(
                    profile="morning",
                    run_id="r",
                    report_date=_TRADE_DATE,
                    payload={},
                )
                is True
            )
            cached_spy.assert_not_called()
            set_spy.assert_not_called()
            push_spy.assert_not_called()
            release_spy.assert_not_called()
            archive_spy.assert_not_called()
            run_archive_spy.assert_not_called()
        finally:
            remove_replay_patches()


@pytest.mark.asyncio
async def test_midday_broadcast_run_archive_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """midday / broadcast 顶层的 write_run_archive 绑定名必须被 patch。"""
    snapshot = _window()
    monkeypatch.setattr(replay_layer, "load_replay_snapshot", lambda: snapshot)
    from aistock_agent.agents.workers import broadcast, midday

    with (
        mock.patch.object(midday, "write_run_archive", return_value=None) as midday_spy,
        mock.patch.object(
            broadcast, "write_run_archive", return_value=None
        ) as broadcast_spy,
    ):
        apply_replay_patches(get_adapter("review"))
        try:
            assert (
                midday.write_run_archive(
                    profile="midday",
                    run_id="r",
                    report_date=_TRADE_DATE,
                    payload={},
                )
                is True
            )
            assert (
                broadcast.write_run_archive(
                    profile="broadcast",
                    run_id="r",
                    report_date=_TRADE_DATE,
                    payload={},
                )
                is True
            )
            midday_spy.assert_not_called()
            broadcast_spy.assert_not_called()
        finally:
            remove_replay_patches()


def test_replay_ready_includes_rhythm_master_with_state_branch() -> None:
    """T11：adapter + _build_state + 切片三件套齐备 → 必须登记，否则门控 fail-closed。

    反向守卫：白名单与实现脱节时（登记了却没有分支）这里会红。
    """
    from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS

    assert "rhythm_master" in REPLAY_READY_AGENTS
    state = _build_state(
        "rhythm_master",
        {
            "window_before": {
                "rhythm_frames": [{"slot": "after_close", "run_date": _TRADE_DATE}],
                "rhythm_responses": {"get_fear_greed||{}": {"index": 40}},
            }
        },
    )
    assert state["refresh_slot"] == "after_close"
    assert state["rhythm_responses"] == {"get_fear_greed||{}": {"index": 40}}


def test_replay_ready_agents_are_all_registered_adapters() -> None:
    """白名单 ⊆ 迭代注册表：防止登记了一个没有 adapter 的 agent（回放必崩）。"""
    from aistock_agent.iterate.adapters import iterable_agent_ids
    from aistock_agent.iterate.replay_runner import REPLAY_READY_AGENTS

    assert REPLAY_READY_AGENTS <= set(iterable_agent_ids())
