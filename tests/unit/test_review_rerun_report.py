"""review_rerun 报告内容构造单测（G13）。"""

from aistock_agent.common.review_rerun_report import (
    SCHEMA_VERSION,
    build_review_rerun_content,
    summarize_arm,
)


def _record(status: str, primary: str | None, *, evidence: int = 0, revisions: int = 0):
    return {
        "trace": {
            "attribution_status": status,
            "primary_chain_id": primary,
            "confidence": "medium",
            "candidates": [{"id": "a"}, {"id": "b"}, {"id": "c"}, {"id": "d"}],
            "attribution_summary": f"{status} summary",
        },
        "search_sources": evidence,
        "revision_events": [{"revision_id": f"rev_{i}"} for i in range(revisions)],
        "tokens": {"total": 1234},
        "duration_ms": 5678,
        "error": None,
    }


def test_summarize_arm_extracts_display_fields():
    arm = summarize_arm(_record("hypothesis", None, evidence=5, revisions=3))

    assert arm["status"] == "hypothesis"
    assert arm["primary"] is None
    assert arm["candidates"] == 4
    assert arm["evidence"] == 5
    assert arm["revisions"] == 3
    assert arm["summary"] == "hypothesis summary"
    assert arm["tokens"] == 1234


def test_build_content_keeps_both_arms_and_discovery_change():
    content = build_review_rerun_content(
        date="2026-12-02",
        discovery={
            "snapshot_id": "trace-quick-20261202",
            "discovery_before": "no_phenomenon",
            "discovery_after": "detected",
            "discovery_primary": "broad_rally",
        },
        baseline=_record("confirmed", "industry_technology_supply"),
        candidate=_record("hypothesis", None, evidence=5, revisions=3),
        generated_at="2026-12-05T18:00:00+08:00",
    )

    assert content["schema_version"] == SCHEMA_VERSION
    assert content["date"] == "2026-12-02"
    assert content["discovery"]["primary"] == "broad_rally"
    assert content["baseline"]["status"] == "confirmed"
    assert content["candidate"]["status"] == "hypothesis"
    assert "不覆盖历史 review" in content["note"]
