"""Deterministic D2 evaluation against the signed Stock Trace event and snapshot."""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aistock_agent.agents.workers.stock_trace_attribution import (
    StockTraceReplayCase,
    _visible_at,
)
from aistock_agent.iterate.replay_layer import read_stock_trace_slice


@dataclass(frozen=True)
class StockTraceEvaluation:
    frozen: StockTraceReplayCase
    status: str
    causes: frozenset[str]
    evidence_ids: frozenset[str]

    def score(self, output: Mapping[str, object], *, candidate: bool) -> float:
        structured = output.get("structured")
        if not isinstance(structured, dict):
            return 0.0
        result = self.frozen.result
        if candidate:
            artifact = self.frozen.build_artifact()
            cause = artifact.primary_cause
            if structured != {**artifact.model_dump(mode="json"), "report_text": cause}:
                return 0.0
            status: str = artifact.status
            ids = set(artifact.evidence_ids)
        else:
            cause = result.primary_phrase
            if structured != self.frozen.baseline:
                return 0.0
            status = {"confirmed": "ok", "hypothesis": "partial"}.get(
                result.attribution_status, result.attribution_status,
            )
            ids = set()
            if status == "insufficient" and (
                result.primary_chain_id is not None or any(c.role == "primary" for c in result.chains)
            ):
                return 0.0
            if status in {"partial", "ok"}:
                primary = next((c for c in result.chains if c.chain_id == result.primary_chain_id), None)
                if primary is None:
                    return 0.0
                driver = next(c for c in result.candidates if c.candidate_id == primary.candidate_id)
                ids = set(driver.supporting_evidence_ids)
        if output.get("final_response") != cause or status != self.status:
            return 0.0
        if status == "insufficient":
            return float(not ids)
        return float(cause in self.causes and ids == self.evidence_ids)


def prepare_stock_trace_evaluation(
    case: dict[str, object], gt: Mapping[str, object], data_dir: Path,
) -> StockTraceEvaluation:
    frozen = read_stock_trace_slice(case).get("stock_trace_context")
    if not isinstance(frozen, StockTraceReplayCase):
        raise ValueError("invalid_frozen_slice")
    meta = case.get("meta")
    cutoff = gt.get("data_cutoff")
    if (
        not isinstance(meta, dict)
        or not meta.get("archive_fingerprint")
        or gt.get("archive_fingerprint") != meta["archive_fingerprint"]
        or gt.get("replay_scope") != "production_shadow"
        or case.get("agent_id") != "stock_trace"
        or case.get("event_title") != frozen.run_id
        or not case.get("case_id")
        or case["case_id"] != gt.get("case_id")
        or case.get("ground_truth_ref") != gt.get("gt_id")
        or gt.get("event_id") != frozen.event_id
        or gt.get("trigger_revision") != frozen.trigger_revision
        or gt.get("analysis_version") != frozen.analysis_version
        or gt.get("snapshot_id") != frozen.snapshot.snapshot_id
        or not isinstance(cutoff, str)
        or datetime.fromisoformat(cutoff) != frozen.data_cutoff
    ):
        raise ValueError("stock_trace_binding_mismatch")
    # Bind the signed fingerprint to the original bytes and the entire frozen input.
    try:
        raw = (data_dir / "archives" / f"{frozen.run_id}.json").read_bytes()
        archive = json.loads(raw)
    except OSError as exc:
        raise ValueError("missing_production_archive") from exc
    if (
        hashlib.sha256(raw).hexdigest() != gt["archive_fingerprint"]
        or not isinstance(archive, dict)
        or archive.get("run_id") != frozen.run_id
        or archive.get("profile") != "stock_trace"
        or archive.get("comparison") != {"stock_trace_context": frozen.model_dump(mode="json")}
    ):
        raise ValueError("stock_trace_archive_mismatch")
    rubric = gt.get("attribution")
    if not isinstance(rubric, dict):
        raise ValueError("missing_stock_trace_rubric")
    status = rubric.get("status")
    cause = rubric.get("primary_cause")
    ids = rubric.get("evidence_ids")
    if not isinstance(ids, list) or not all(isinstance(i, str) and i.strip() for i in ids):
        raise ValueError("invalid_evidence_ids")
    if status == "insufficient" and "primary_cause" in rubric and cause is None and not ids:
        return StockTraceEvaluation(frozen, status, frozenset(), frozenset())
    aliases = rubric.get("accepted_phrases", [])
    if (
        status not in ("partial", "ok")
        or not isinstance(cause, str) or not cause.strip()
        or not isinstance(aliases, list)
        or not all(isinstance(a, str) and a.strip() for a in aliases)
        or not ids or len(set(ids)) != len(ids)
    ):
        raise ValueError("invalid_stock_trace_rubric")
    eligible = {
        source.source_id for source in frozen.snapshot.source_records
        if source.kind not in {"trigger_fact", "quote_fact"}
        and _visible_at(source, frozen.data_cutoff)
    }
    if not set(ids) <= eligible:
        raise ValueError("approved_evidence_outside_frozen_cutoff")
    return StockTraceEvaluation(frozen, status, frozenset([cause, *aliases]), frozenset(ids))
