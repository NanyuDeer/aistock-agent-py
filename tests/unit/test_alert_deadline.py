import asyncio
from contextlib import suppress

import pytest

from aistock_agent.agents.workers.alert_deadline import AlertCandidateDeadline


@pytest.mark.asyncio
async def test_alert_deadline_keeps_success_when_another_branch_fails_or_times_out() -> None:
    cancelled = asyncio.Event()

    async def preview() -> str:
        return "supported preview"

    async def news() -> str:
        raise RuntimeError("provider unavailable")

    async def detail() -> str:
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
        raise AssertionError("unreachable")

    result = await AlertCandidateDeadline(0.03).run_stage(
        {"preview": preview, "news": news, "detail": detail}
    )

    assert result.completed == {"preview": "supported preview"}
    assert result.failed == {"news"}
    assert result.timed_out == {"detail"}
    await asyncio.wait_for(cancelled.wait(), timeout=1)


@pytest.mark.asyncio
async def test_alert_deadline_does_not_renew_the_budget_for_the_next_stage() -> None:
    async def wait_forever() -> str:
        await asyncio.Future()
        raise AssertionError("unreachable")

    async def must_not_start() -> str:
        pytest.fail("expired stages must not start any branches")

    deadline = AlertCandidateDeadline(0.03)
    first = await deadline.run_stage({"news": wait_forever})
    second = await deadline.run_stage({"detail": must_not_start})

    assert first.timed_out == {"news"}
    assert second.timed_out == {"detail"}


@pytest.mark.asyncio
async def test_alert_deadline_propagates_caller_cancellation() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def detail() -> None:
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    work = asyncio.create_task(AlertCandidateDeadline().run_stage({"detail": detail}))
    await asyncio.wait_for(started.wait(), timeout=1)
    work.cancel()
    with suppress(asyncio.CancelledError):
        await work
    assert work.cancelled()
    await asyncio.wait_for(cancelled.wait(), timeout=1)
