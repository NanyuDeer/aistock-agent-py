"""平台 lineage helper：只引用已落库的上游 judgment_id。"""

from __future__ import annotations

import pytest

from aistock_agent.research.lineage import ParentSpec, resolve_persisted_parents

DATE = "2026-12-01"


def _fetch_from(present: set[str], *, errors: set[str] | None = None):
    async def _fetch(report_type: str, report_date: str) -> object | None:
        if errors and report_type in errors:
            raise RuntimeError(f"{report_type} read failed")
        return {"report_type": report_type} if report_type in present else None

    return _fetch


@pytest.mark.asyncio
async def test_empty_specs_returns_no_status() -> None:
    resolution = await resolve_persisted_parents(DATE, [], fetch=_fetch_from(set()))

    assert resolution.parent_judgment_ids == ()
    assert resolution.parent_status is None


@pytest.mark.asyncio
async def test_all_persisted_returns_canonical_ids() -> None:
    resolution = await resolve_persisted_parents(
        DATE,
        [ParentSpec("morning", "morning"), ParentSpec("midday", "midday")],
        fetch=_fetch_from({"morning", "midday"}),
    )

    assert resolution.parent_judgment_ids == (f"morning:{DATE}", f"midday:{DATE}")
    assert resolution.parent_status == "ok"


@pytest.mark.asyncio
async def test_partial_missing_marks_parent_missing() -> None:
    resolution = await resolve_persisted_parents(
        DATE,
        [ParentSpec("morning", "morning"), ParentSpec("midday", "midday")],
        fetch=_fetch_from({"morning"}),
    )

    # 只引用实际存在的上游，不补造缺失 ID
    assert resolution.parent_judgment_ids == (f"morning:{DATE}",)
    assert resolution.parent_status == "parent_missing"


@pytest.mark.asyncio
async def test_none_persisted_returns_empty_and_no_status() -> None:
    resolution = await resolve_persisted_parents(
        DATE, [ParentSpec("review", "review")], fetch=_fetch_from(set())
    )

    assert resolution.parent_judgment_ids == ()
    assert resolution.parent_status is None


@pytest.mark.asyncio
async def test_read_error_marks_parent_missing_and_keeps_others() -> None:
    resolution = await resolve_persisted_parents(
        DATE,
        [ParentSpec("morning", "morning"), ParentSpec("review", "review")],
        fetch=_fetch_from({"morning", "review"}, errors={"review"}),
    )

    assert resolution.parent_judgment_ids == (f"morning:{DATE}",)
    assert resolution.parent_status == "parent_missing"
