"""P1-1a：研究内核 runner 骨架 + Stage 协议的纯编排行为。"""

from datetime import datetime

import pytest

from aistock_agent.research.kernel import Stage, StageContext, run_profile

AS_OF = datetime.fromisoformat("2026-11-30T10:00:00+08:00")
DATA_CUTOFF = datetime.fromisoformat("2026-11-30T09:30:00+08:00")


def _context(**metadata: object) -> StageContext:
    return StageContext(
        run_id="run-1",
        profile="review",
        as_of=AS_OF,
        data_cutoff=DATA_CUTOFF,
        snapshot_id="snap-1",
        metadata=dict(metadata),
    )


class _Stage:
    """按协议实现的极简 stage：把 name 追加到 metadata["order"]。"""

    def __init__(
        self,
        name: str,
        *,
        enabled: bool = True,
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self._enabled = enabled
        self._error = error
        self.calls = 0

    def enabled(self, context: StageContext) -> bool:
        return self._enabled

    async def run(self, context: StageContext) -> StageContext:
        self.calls += 1
        order = context.metadata.setdefault("order", [])
        assert isinstance(order, list)
        order.append(self.name)
        if self._error is not None:
            raise self._error
        return context


def _order(context: StageContext) -> list[object]:
    order = context.metadata.get("order", [])
    assert isinstance(order, list)
    return order


def _assert_is_stage(stage: Stage) -> None:
    """协议可静态套用（mypy 层面；运行时不做 isinstance）。"""
    assert stage.name


@pytest.mark.asyncio
async def test_stages_run_in_order_and_append_metadata():
    first = _Stage("research")
    second = _Stage("synthesis")
    context = _context()

    result = await run_profile([first, second], context)

    assert _order(result) == ["research", "synthesis"]
    assert (first.calls, second.calls) == (1, 1)
    _assert_is_stage(first)


@pytest.mark.asyncio
async def test_disabled_stage_is_skipped():
    skipped = _Stage("debate", enabled=False)
    enabled = _Stage("writer")
    context = _context()

    result = await run_profile([skipped, enabled], context)

    assert _order(result) == ["writer"]
    assert skipped.calls == 0


@pytest.mark.asyncio
async def test_exception_propagates_and_later_stages_do_not_run():
    failing = _Stage("debate", error=RuntimeError("boom"))
    later = _Stage("writer")
    context = _context()

    with pytest.raises(RuntimeError, match="boom"):
        await run_profile([failing, later], context)

    assert _order(context) == ["debate"]
    assert later.calls == 0


@pytest.mark.asyncio
async def test_runner_returns_same_mutated_context_object():
    context = _context()

    result = await run_profile([_Stage("research")], context)

    assert result is context
    assert _order(context) == ["research"]


@pytest.mark.asyncio
async def test_empty_stage_list_leaves_context_unchanged():
    context = _context()

    result = await run_profile([], context)

    assert result is context
    assert context.metadata == {}


def test_stage_context_metadata_defaults_are_isolated():
    first = _context()
    second = _context()

    assert first.metadata == {}
    assert first.ledger is None
    first.metadata["order"] = []
    assert second.metadata == {}
