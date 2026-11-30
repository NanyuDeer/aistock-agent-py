"""event_conduction 服务单元测试

验证：
- run_single_event_conduction：构建消息 → 调 event_agent.run() → 返回结构化结果
- run_event_conduction_batch：并行执行多个事件，单个失败不阻断其他
- 空标题事件跳过
- 缓存命中也算成功
"""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.domain.event.event_conduction import (
    EventConductionOutput,
    run_event_conduction_batch,
    run_single_event_conduction,
)

_MODULE = "aistock_agent.domain.event.event_conduction"
_EVENT_RUN = "aistock_agent.agents.workers.event.run"


# ── run_single_event_conduction ──


@pytest.mark.asyncio
async def test_single_success() -> None:
    """正常流程：event_agent.run 返回有效结果 → success=True。"""
    mock_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "测试事件"},
            "event_podcast_brief": "A" * 150,
            "event_generated": True,
            "event_persisted": True,
            "event_id": "evt_test123",
        },
    }
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        result = await run_single_event_conduction(
            {"title": "美联储加息", "summary": "加息25bp", "url": "https://example.com"}
        )

    assert isinstance(result, EventConductionOutput)
    assert result.status.success is True
    assert result.status.title == "美联储加息"
    assert result.status.event_generated is True
    assert result.status.error is None
    # event_cached 从 event_agent 显式状态读取；mock 未提供 → False
    assert result.status.cached is False


@pytest.mark.asyncio
async def test_single_agent_exception() -> None:
    """event_agent.run 抛异常 → success=False，error 非空。"""
    with patch(_EVENT_RUN, new_callable=AsyncMock, side_effect=RuntimeError("LLM 不可用")):
        result = await run_single_event_conduction({"title": "测试事件"})

    assert result.status.success is False
    assert result.status.event_generated is False
    assert result.status.error is not None
    assert "LLM 不可用" in result.status.error


@pytest.mark.asyncio
async def test_single_degraded_response() -> None:
    """event_agent.run 返回降级文案 → success=False。"""
    mock_result = {
        "final_response": "事件分析暂时不可用，请稍后重试",
        "analysis_reports": {
            "event_generated": False,
            "event_persisted": False,
            "event_cached": False,
            "event_id": "evt_abc",
        },
    }
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        result = await run_single_event_conduction({"title": "测试事件"})

    assert result.status.success is False
    assert result.status.event_generated is False


@pytest.mark.asyncio
async def test_single_empty_title_skipped() -> None:
    """空标题事件 → success=False，不调 event_agent。"""
    with patch(_EVENT_RUN, new_callable=AsyncMock) as mock_run:
        result = await run_single_event_conduction({"title": "", "summary": "无标题"})

    mock_run.assert_not_called()
    assert result.status.success is False
    assert "title" in (result.status.error or "").lower()


@pytest.mark.asyncio
async def test_single_cache_hit_counts_as_success() -> None:
    """缓存命中返回有效播报 → success=True。"""
    mock_result = {
        "final_response": "缓存播报文本",
        "analysis_reports": {
            "event_podcast_brief": "缓存播报文本",
            "event_understanding": {"summary": "缓存事件"},
            "event_generated": True,
            "event_persisted": True,
            "event_cached": True,
            "event_id": "evt_cached123",
        },
    }
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        result = await run_single_event_conduction({"title": "缓存事件"})

    assert result.status.success is True
    assert result.status.event_generated is True
    # 缓存命中 → event_cached 从显式状态读取为 True
    assert result.status.cached is True


@pytest.mark.asyncio
async def test_single_builds_user_message_with_summary_and_url() -> None:
    """验证用户消息包含 title + summary + url。"""
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value={
        "final_response": "ok", "analysis_reports": {},
    }) as mock_run:
        await run_single_event_conduction(
            {"title": "加息", "summary": "25bp", "url": "https://news.example.com"}
        )

    state = mock_run.call_args.args[0]
    messages = state["messages"]
    content = messages[0]["content"]
    assert "加息" in content
    assert "25bp" in content
    assert "https://news.example.com" in content


@pytest.mark.asyncio
async def test_single_passes_event_source_in_state() -> None:
    """验证 event_source（来自 url）传入 event_agent 初始 state 的 analysis_reports。

    来源元数据从 major_events 的 url 字段提取，通过 state.analysis_reports.event_source
    传递给 event agent，使后者能在 event_meta.source 中落库真实来源。
    """
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value={
        "final_response": "ok", "analysis_reports": {},
    }) as mock_run:
        await run_single_event_conduction(
            {"title": "加息", "summary": "25bp", "url": "https://news.example.com/source"}
        )

    state = mock_run.call_args.args[0]
    initial_reports = state.get("analysis_reports", {})
    assert isinstance(initial_reports, dict)
    assert initial_reports.get("event_source") == "https://news.example.com/source"


@pytest.mark.asyncio
async def test_single_no_url_event_source_empty() -> None:
    """无 url 的事件 → event_source 为空字符串（不缺失 key）。"""
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value={
        "final_response": "ok", "analysis_reports": {},
    }) as mock_run:
        await run_single_event_conduction(
            {"title": "无链接事件", "summary": "摘要"}
        )

    state = mock_run.call_args.args[0]
    initial_reports = state.get("analysis_reports", {})
    assert initial_reports.get("event_source") == ""


# ── run_event_conduction_batch ──


@pytest.mark.asyncio
async def test_batch_multiple_events_parallel() -> None:
    """多事件并行执行，全部成功。"""
    mock_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_generated": True,
            "event_persisted": True,
            "event_id": "evt_batch1",
        },
    }
    events = [
        {"title": "事件A", "summary": "摘要A"},
        {"title": "事件B", "summary": "摘要B"},
        {"title": "事件C", "summary": "摘要C"},
    ]
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        results = await run_event_conduction_batch(events)

    assert len(results) == 3
    assert all(r.status.success for r in results)


@pytest.mark.asyncio
async def test_batch_caps_parallel_events() -> None:
    """并发上限：不设上限时收盘全量 100+ 事件会同时打数百个 LLM 请求。

    2026-11-30 事故：上游 relay 返回 503 "No available channel"，整批事件
    understanding 失败后被永久丢弃（event_conduction 断供）。批量入口必须
    限制同时在跑的事件数。
    """
    active = 0
    peak = 0

    async def fake_run(state: object) -> dict[str, object]:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {
            "final_response": "A" * 150,
            "analysis_reports": {
                "event_understanding": {"summary": "ok"},
                "event_generated": True,
                "event_persisted": True,
                "event_id": "evt_cap",
            },
        }

    events = [{"title": f"事件{i}"} for i in range(12)]
    with patch(_EVENT_RUN, new_callable=AsyncMock, side_effect=fake_run):
        results = await run_event_conduction_batch(events, max_parallel=3)

    assert len(results) == 12
    assert all(r.status.success for r in results)
    assert peak <= 3, f"并发峰值 {peak} 超过上限 3"
    assert peak >= 2, "批量应保持并行而非退化为串行"


@pytest.mark.asyncio
async def test_batch_single_failure_does_not_block_others() -> None:
    """单个事件失败不阻断其他事件。"""
    ok_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_generated": True,
            "event_persisted": True,
            "event_id": "evt_ok1",
        },
    }
    fail_result = {
        "final_response": "事件分析暂时不可用，请稍后重试",
        "analysis_reports": {
            "event_generated": False,
            "event_persisted": False,
            "event_cached": False,
            "event_id": "evt_fail1",
        },
    }

    call_count = [0]

    async def side_effect(state):
        call_count[0] += 1
        if call_count[0] == 2:
            return fail_result
        return ok_result

    events = [
        {"title": "成功事件1"},
        {"title": "失败事件"},
        {"title": "成功事件2"},
    ]
    with patch(_EVENT_RUN, new_callable=AsyncMock, side_effect=side_effect):
        results = await run_event_conduction_batch(events)

    assert len(results) == 3
    successes = [r for r in results if r.status.success]
    failures = [r for r in results if not r.status.success]
    assert len(successes) == 2
    assert len(failures) == 1


@pytest.mark.asyncio
async def test_batch_empty_list() -> None:
    """空事件列表 → 返回空列表。"""
    results = await run_event_conduction_batch([])
    assert results == []


@pytest.mark.asyncio
async def test_batch_exception_does_not_block_others() -> None:
    """event_agent.run 抛异常 → 该事件失败，其他不受影响。"""
    ok_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_generated": True,
            "event_persisted": True,
            "event_id": "evt_ok2",
        },
    }

    call_count = [0]

    async def side_effect(state):
        call_count[0] += 1
        if call_count[0] == 1:
            raise RuntimeError("网络超时")
        return ok_result

    events = [
        {"title": "崩溃事件"},
        {"title": "正常事件"},
    ]
    with patch(_EVENT_RUN, new_callable=AsyncMock, side_effect=side_effect):
        results = await run_event_conduction_batch(events)

    assert len(results) == 2
    assert results[0].status.success is False
    assert results[1].status.success is True


@pytest.mark.asyncio
async def test_batch_per_event_timeout_isolates_slow_event() -> None:
    """P0-2：单事件超时只影响该事件，其他事件正常完成且不丢失。"""
    import asyncio

    ok_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_generated": True,
            "event_persisted": True,
            "event_id": "evt_ok3",
        },
    }

    async def side_effect(state):
        content = state.get("messages", [{}])[0].get("content", "")
        if "慢事件" in str(content):
            await asyncio.sleep(10)  # 模拟超时挂起
        return ok_result

    events = [
        {"title": "慢事件"},
        {"title": "正常事件1"},
        {"title": "正常事件2"},
    ]
    with patch(_EVENT_RUN, new_callable=AsyncMock, side_effect=side_effect):
        results = await run_event_conduction_batch(events, per_event_timeout=0.5)

    assert len(results) == 3
    assert results[0].status.success is False
    assert results[0].status.error_type == "TimeoutError"
    assert results[0].status.error is not None
    assert results[1].status.success is True
    assert results[2].status.success is True


@pytest.mark.asyncio
async def test_single_persist_failure_sets_success_false() -> None:
    """P1-2：分析成功（event_generated=True）但落库失败（event_persisted=False）
    → success=False，该事件不得进入 GI（GI 输入=已落库事件）。"""
    mock_result = {
        "final_response": "A" * 150,
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_podcast_brief": "A" * 150,
            "event_generated": True,
            "event_complete": True,
            "can_persist": True,
            "event_persisted": False,
            "event_persist_error": {"stage": "persist", "reason": "node api failed"},
            "event_id": "evt_pf1",
        },
    }
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        result = await run_single_event_conduction({"title": "测试事件"})

    assert result.status.event_generated is True
    assert result.status.persisted is False
    assert result.status.success is False
    assert result.status.error_type == "persist_failed"
    assert result.status.error is not None


@pytest.mark.asyncio
async def test_single_can_persist_false_but_persisted_counts_success() -> None:
    """P0-1：can_persist=False（如播报摘要不合规）但已成功落库 → 仍计成功进入 GI。"""
    mock_result = {
        "final_response": "太短",
        "analysis_reports": {
            "event_understanding": {"summary": "ok"},
            "event_podcast_brief": "太短",
            "event_generated": True,
            "event_complete": True,
            "can_persist": False,
            "event_persisted": True,
            "event_id": "evt_cp1",
        },
    }
    with patch(_EVENT_RUN, new_callable=AsyncMock, return_value=mock_result):
        result = await run_single_event_conduction({"title": "测试事件"})

    assert result.status.event_generated is True
    assert result.status.persisted is True
    assert result.status.success is True
