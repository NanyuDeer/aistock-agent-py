"""Run alert candidate branches within one shared deadline."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Generic, TypeVar

BranchValue = TypeVar("BranchValue")

ALERT_CANDIDATE_DEADLINE_SECONDS = 60.0


@dataclass(frozen=True)
class AlertStageResult(Generic[BranchValue]):
    completed: dict[str, BranchValue]
    failed: frozenset[str]
    timed_out: frozenset[str]


class AlertCandidateDeadline:
    """Reuse one instance across evidence collection, preview and detail."""

    def __init__(self, seconds: float = ALERT_CANDIDATE_DEADLINE_SECONDS) -> None:
        self._loop = asyncio.get_running_loop()
        self._expires_at = self._loop.time() + seconds

    async def run_stage(
        self, branches: Mapping[str, Callable[[], Awaitable[BranchValue]]]
    ) -> AlertStageResult[BranchValue]:
        remaining = self._expires_at - self._loop.time()
        if remaining <= 0 or not branches:
            return AlertStageResult({}, frozenset(), frozenset(branches))

        async def invoke(branch: Callable[[], Awaitable[BranchValue]]) -> BranchValue:
            return await branch()

        tasks = {name: self._loop.create_task(invoke(branch)) for name, branch in branches.items()}
        completed: dict[str, BranchValue] = {}
        failed: set[str] = set()
        timed_out: set[str] = set()
        try:
            done, _ = await asyncio.wait(tasks.values(), timeout=remaining)
            for name, task in tasks.items():
                if task not in done:
                    timed_out.add(name)
                    continue
                if task.cancelled() or task.exception() is not None:
                    failed.add(name)
                    continue
                completed[name] = task.result()
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
                # Cleanup can involve network clients. It must not extend the caller's wait.
                task.add_done_callback(_consume_task_result)

        return AlertStageResult(completed, frozenset(failed), frozenset(timed_out))


def _consume_task_result(task: asyncio.Future[BranchValue]) -> None:
    if not task.cancelled():
        task.exception()
