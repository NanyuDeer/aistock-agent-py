"""MORNING-T1 Task 6：T1 Runner（5 stages + 08:58 硬截止 + 独立 TokenMeter）。

fake searcher / fake writer，全程不触网、不调真 LLM。
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import run_morning_t1
from aistock_agent.research.token_meter import (
    TokenMeter,
    activate,
    current_meter,
    deactivate,
)

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")
NOW = datetime.fromisoformat("2026-12-01T08:35:00+08:00")
DEADLINE = datetime.fromisoformat("2026-12-01T08:58:00+08:00")

EVENT_RECORDS: list[dict[str, object]] = [
    {
        "event_id": "e1",
        "title": "美联储维持利率",
        "summary": "隔夜美股走弱",
        "impact_score": 5,
        "published_at": "2026-12-01T07:00:00+08:00",
    }
]


async def _searcher(query: str) -> list[dict[str, object]]:
    return [
        {
            "title": "美联储会议纪要公布",
            "url": "https://x/1",
            "published_at": "2026-12-01T07:10:00+08:00",
        }
    ]


async def _writer(payload: dict[str, object]) -> dict[str, object]:
    return {
        "headline": "今日关注美联储",
        "summary": "隔夜美股走弱",
        "today_baseline": "盘前偏弱",
        "scenarios": [
            {
                "scenario_id": "s1",
                "label": "低开震荡",
                "trigger_conditions": ["开盘跌超1%"],
                "expected_path": "冲高回落",
                "invalidator": "放量反弹",
                "evidence_ids": ["evt:e1"],
            }
        ],
        "invalidators": ["放量反弹"],
        "key_event_ids": ["evt:e1"],
    }


@pytest.mark.asyncio
async def test_runner_happy_path_returns_envelope() -> None:
    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=_searcher,
        writer=_writer,
        deadline=DEADLINE,
        now=lambda: NOW,
    )

    assert result.status == "ok"
    assert result.envelope is not None
    assert result.envelope.profile == "briefing_morning"
    assert result.state.ambiguities
    assert result.state.sufficiency
    assert result.error is None
    assert result.tokens["meter"] == "morning_t1"


@pytest.mark.asyncio
async def test_runner_deadline_passed_returns_timeout() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        raise AssertionError("deadline 已过，不应触发补搜")

    async def writer(payload: dict[str, object]) -> dict[str, object]:
        raise AssertionError("deadline 已过，不应触发写者")

    late = datetime.fromisoformat("2026-12-01T08:59:00+08:00")

    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=searcher,
        writer=writer,
        deadline=DEADLINE,
        now=lambda: late,
    )

    assert result.status == "timeout"
    assert result.envelope is None
    assert result.tokens["meter"] == "morning_t1"


@pytest.mark.asyncio
async def test_runner_timeout_cancels_running_stage_and_restores_meter() -> None:
    """截止前的真实超时：wait_for 取消 stage，且不泄漏 meter。"""
    deactivate()
    deadline = datetime.fromisoformat("2026-12-01T08:35:00.050000+08:00")

    async def slow_searcher(query: str) -> list[dict[str, object]]:
        await asyncio.sleep(10)
        return []

    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=slow_searcher,
        writer=_writer,
        deadline=deadline,
        now=lambda: NOW,
    )

    assert result.status == "timeout"
    assert result.envelope is None
    assert current_meter() is None


@pytest.mark.asyncio
async def test_runner_meter_is_visible_to_writer() -> None:
    """独立 meter 必须真正激活给 stage 内 LLM 调用使用，而不只是事后恢复。"""
    seen: list[str | None] = []

    async def writer(payload: dict[str, object]) -> dict[str, object]:
        meter = current_meter()
        seen.append(meter.name if meter is not None else None)
        return await _writer(payload)

    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=_searcher,
        writer=writer,
        deadline=DEADLINE,
        now=lambda: NOW,
    )

    assert result.status == "ok"
    assert seen == ["morning_t1"]


@pytest.mark.asyncio
async def test_runner_stage_failure_returns_failed() -> None:
    async def writer(payload: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("boom")

    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=_searcher,
        writer=writer,
        deadline=DEADLINE,
        now=lambda: NOW,
    )

    assert result.status == "failed"
    assert result.envelope is None
    assert result.error is not None
    assert "RuntimeError" in result.error


@pytest.mark.asyncio
async def test_runner_uses_independent_meter_without_global_side_effect() -> None:
    outer = TokenMeter(name="outer", budget=123)
    activate(outer)
    try:
        result = await run_morning_t1(
            report_date=REPORT_DATE,
            as_of=AS_OF,
            event_records=EVENT_RECORDS,
            searcher=_searcher,
            writer=_writer,
            deadline=DEADLINE,
            token_budget=42,
            now=lambda: NOW,
        )

        assert result.tokens["meter"] == "morning_t1"
        assert result.tokens["budget"] == 42
        # 外层 meter 未被覆盖或丢失
        assert current_meter() is outer
    finally:
        deactivate()


@pytest.mark.asyncio
async def test_runner_restores_empty_meter_when_none_active() -> None:
    deactivate()

    result = await run_morning_t1(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        event_records=EVENT_RECORDS,
        searcher=_searcher,
        writer=_writer,
        deadline=DEADLINE,
        now=lambda: NOW,
    )

    assert result.status == "ok"
    assert current_meter() is None
