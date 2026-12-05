"""review 新旧链回放对照（review_rerun）内容构造。

G13：APP 只读 `agent_analysis_reports` 的 `review` 行，rerun 不能写回 review
（12-03 有真实 18:30 full 报告），所以新增独立类型 `review_rerun`。本模块只负责
把回放产物（baseline/candidate 归档 + discovery.json）压成前端可读的稳定内容，
不做任何判断，也不读写数据库。
"""

from __future__ import annotations

from typing import Any

SCHEMA_VERSION = "review_rerun.v1"


def _number(value: object) -> int:
    return value if isinstance(value, int) else 0


def summarize_arm(record: dict[str, Any]) -> dict[str, Any]:
    """把单臂回放归档压成列表卡需要的字段。"""
    trace = record.get("trace")
    trace = trace if isinstance(trace, dict) else {}
    candidates = trace.get("candidates")
    revisions = record.get("revision_events")
    tokens = record.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    search_sources = record.get("search_sources")
    return {
        "status": trace.get("attribution_status"),
        "primary": trace.get("primary_chain_id"),
        "confidence": trace.get("confidence"),
        "candidates": len(candidates) if isinstance(candidates, list) else 0,
        "evidence": _number(search_sources) or _number(record.get("ledger_entries")),
        "revisions": len(revisions) if isinstance(revisions, list) else 0,
        "summary": trace.get("attribution_summary"),
        "tokens": _number(tokens.get("total")),
        "duration_ms": record.get("duration_ms"),
        "error": record.get("error"),
    }


def build_review_rerun_content(
    *,
    date: str,
    discovery: dict[str, Any],
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    generated_at: str | None = None,
) -> dict[str, Any]:
    """构造 `review_rerun` 报告的 content（只读对照，不是当日生产归因）。"""
    content: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "date": date,
        "snapshot_id": discovery.get("snapshot_id"),
        "discovery": {
            "before": discovery.get("discovery_before"),
            "after": discovery.get("discovery_after"),
            "primary": discovery.get("discovery_primary"),
        },
        "baseline": summarize_arm(baseline),
        "candidate": summarize_arm(candidate),
        "note": "只读回放：review_rerun 独立类型，不覆盖历史 review 报告",
    }
    if generated_at:
        content["generated_at"] = generated_at
    return content


__all__ = ["SCHEMA_VERSION", "build_review_rerun_content", "summarize_arm"]
