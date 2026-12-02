"""Ranking provenance comes from the fixed-window history endpoint."""

from datetime import datetime

from aistock_agent.agents.workers.hot_burst_ranking import (
    build_hot_burst_ranking,
    freeze_hot_burst_snapshot,
)

_AS_OF = datetime.fromisoformat("2026-12-02T09:00:00+08:00")


def _row(row_id, symbol, score, detected_at):
    return {
        "id": row_id,
        "symbol": symbol,
        "stock_name": symbol,
        "resonance_score": score,
        "resonance_count": 2,
        "detected_at": detected_at,
        "change_pct": 1.4,
    }


def test_ranking_uses_latest_per_stock_and_archive_contains_no_live_quotes():
    records = [
        _row(4, "000002", "5", "2026-12-02T08:00:00+08:00"),
        _row(3, "000001", "5", "2026-12-02T07:00:00+08:00"),
        _row(2, "000002", 99, "2026-12-02T06:00:00+08:00"),
        _row(1, "000003", 4, "2026-12-01T01:00:00Z"),
    ]
    snapshot = freeze_hot_burst_snapshot({"total": len(records), "records": records}, _AS_OF)
    assert snapshot["complete"] is True
    assert all("change_pct" not in row for row in snapshot["items"])

    artifact = build_hot_burst_ranking(snapshot, report_date="2026-12-02", run_id="test")
    assert artifact.status == "ok"
    assert [(item.rank, item.symbol, item.score) for item in artifact.items] == [
        (1, "000001", 5), (2, "000002", 5), (3, "000003", 4),
    ]
    assert artifact.items[0].change is None
    assert artifact.evidence_ids == [
        "institution_research_history:3",
        "institution_research_history:4",
        "institution_research_history:1",
    ]
    assert artifact.data_cutoff.isoformat() == "2026-12-02T08:00:00+08:00"


def test_ranking_labels_incomplete_capture_and_rejects_future_rows_in_case():
    future_row = _row(2, "000002", 12, "2026-12-02T09:01:00+08:00")
    records = [future_row, _row(1, "000001", 6, "2026-12-02T08:00:00+08:00")]
    snapshot = freeze_hot_burst_snapshot({"total": 75, "records": records}, _AS_OF)
    assert snapshot["complete"] is False
    assert len(snapshot["items"]) == 1

    artifact = build_hot_burst_ranking(snapshot, report_date="2026-12-02", run_id="test")
    assert artifact.status == "partial"
    assert [item.symbol for item in artifact.items] == ["000001"]

    snapshot["items"].insert(0, future_row)
    assert build_hot_burst_ranking(snapshot, report_date="2026-12-02", run_id="test") is None
