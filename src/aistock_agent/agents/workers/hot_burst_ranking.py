"""Point-in-time ranking from the existing institution-research precheck page."""

from datetime import UTC, datetime, timedelta
from math import isfinite

from aistock_agent.research.contracts.ranking import RankingArtifact, RankingItem
from aistock_agent.utils.hot_burst_history import deduplicate_history

HISTORY_SOURCE = "internal/institution-research/history"
SLICE_FIELD = "hot_burst_ranking"
_SNAPSHOT_FIELDS = (
    "id", "symbol", "stock_name", "resonance_count", "resonance_score",
    "resonance_level", "detected_at", "keywords",
)


def parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def _within_window(row: dict[str, object], as_of: datetime) -> bool:
    detected_at = parse_timestamp(row.get("detected_at"))
    upper = as_of.astimezone(UTC)
    return detected_at is not None and upper - timedelta(hours=24) <= detected_at <= upper


def snapshot_has_valid_times(snapshot: dict[str, object], as_of: datetime) -> bool:
    records = snapshot.get("items")
    return isinstance(records, list) and all(
        isinstance(row, dict) and _within_window(row, as_of) for row in records
    )


def snapshot_is_complete(snapshot: dict[str, object]) -> bool:
    records = snapshot.get("items")
    total = snapshot.get("total")
    return (
        snapshot.get("complete") is True and type(total) is int
        and isinstance(records, list) and total == len(records)
    )


def freeze_hot_burst_snapshot(
    source_data: dict[str, object], as_of: datetime
) -> dict[str, object] | None:
    """Archive only timestamped source rows; live quote overlays are not point-in-time data."""
    records = source_data.get("records")
    if not isinstance(records, list):
        return None
    rows = [
        {key: row[key] for key in _SNAPSHOT_FIELDS if key in row}
        for row in records
        if isinstance(row, dict) and _within_window(row, as_of)
    ]
    total = source_data.get("total")
    return {
        "as_of": as_of.isoformat(),
        "items": rows,
        "total": total if type(total) is int and total >= 0 else None,
        "complete": type(total) is int and total == len(records) == len(rows),
    }


def _as_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        parsed = float(value)
    except (ValueError, OverflowError):
        return None
    return parsed if isfinite(parsed) else None


def build_hot_burst_ranking(
    snapshot: dict[str, object],
    *,
    report_date: str,
    run_id: str,
) -> RankingArtifact | None:
    as_of = parse_timestamp(snapshot.get("as_of"))
    records = snapshot.get("items")
    if as_of is None or not isinstance(records, list):
        return None

    if not snapshot_has_valid_times(snapshot, as_of):
        return None
    items: list[tuple[RankingItem, str]] = []
    invalid_rows = False
    for row in deduplicate_history(records):
        detected_at = parse_timestamp(row.get("detected_at"))
        symbol = str(row.get("symbol") or "").strip()
        name = str(row.get("stock_name") or "").strip()
        row_id = row.get("id")
        score = _as_number(row.get("resonance_score"))
        count = _as_number(row.get("resonance_count"))
        if (
            not symbol or not name or type(row_id) is not int or row_id <= 0
            or detected_at is None or score is None or count is None
            or not count.is_integer() or not 2 <= count <= 4
        ):
            invalid_rows = True
            continue
        items.append((
            RankingItem(
                rank=1, symbol=symbol, name=name, score=score,
                reason=f"共振分数 {score:g}，{int(count)} 个来源命中",
                source=HISTORY_SOURCE, as_of=detected_at,
            ),
            f"institution_research_history:{row_id}",
        ))
    if not items:
        return None

    ordered = sorted(items, key=lambda pair: (-(pair[0].score or 0), pair[0].symbol or ""))
    partial = invalid_rows or not snapshot_is_complete(snapshot)
    return RankingArtifact(
        artifact_id=f"ranking_hot_burst:{report_date}",
        judgment_id=f"hot_burst:{report_date}",
        profile="hot_burst",
        report_date=datetime.fromisoformat(report_date).date(),
        run_id=run_id,
        as_of=as_of,
        data_cutoff=max(item.as_of for item, _ in ordered),
        status="partial" if partial else "ok",
        confidence="low" if partial else "medium",
        evidence_ids=[evidence_id for _, evidence_id in ordered],
        render_targets=["list", "card"],
        method="institution_research_history",
        match_source="fallback",
        items=[item.model_copy(update={"rank": rank}) for rank, (item, _) in enumerate(ordered, 1)],
    )
