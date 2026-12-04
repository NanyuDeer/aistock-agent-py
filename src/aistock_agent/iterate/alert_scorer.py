"""Score both alert arms against the human-approved primary cause and evidence."""

import json
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from aistock_agent.agents.workers.alert_input import AlertReplayCase
from aistock_agent.iterate.replay_layer import read_alert_slice
from aistock_agent.research.contracts import AlertCard


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", "", text).strip(".。!?！？;；")


def _strings(raw: object) -> set[str]:
    if not isinstance(raw, list):
        return set()
    return {entry.strip() for entry in raw if isinstance(entry, str) and entry.strip()}


@dataclass(frozen=True)
class AlertEvaluation:
    frozen: AlertReplayCase
    accepted_causes: frozenset[str]
    evidence_ids: frozenset[str]

    def matches_cause(self, text: str) -> bool:
        return any(
            _normalize(clause) in self.accepted_causes
            for clause in re.split(r"[。！？；\n]+", text)
        )

    def score(self, output: Mapping[str, object], *, candidate: bool) -> float:
        if not candidate:
            raw = output.get("final_response")
            if not isinstance(raw, str) or raw != self.frozen.baseline:
                return 0.0
            try:
                parsed = json.loads(raw)
            except ValueError:
                return 0.0
            display = parsed.get("display_report") if isinstance(parsed, dict) else None
            summary = display.get("summary") if isinstance(display, dict) else None
            return float(isinstance(summary, str) and self.matches_cause(summary))

        raw_card = output.get("structured")
        if not isinstance(raw_card, dict):
            return 0.0
        try:
            card = AlertCard.model_validate({
                key: value for key, value in raw_card.items() if key != "report_text"
            })
        except ValueError:
            return 0.0
        evidence = self.frozen.inputs.evidence()
        expected = self.frozen.inputs.card(self.frozen.proposal, evidence=evidence)
        if card != expected or card.primary_cause is None:
            return 0.0
        if not set(card.evidence_ids) <= self.evidence_ids:
            return 0.0
        return float(self.matches_cause(card.primary_cause))


def prepare_alert_evaluation(
    case: dict[str, object], ground_truth: Mapping[str, object],
) -> AlertEvaluation:
    frozen = read_alert_slice(case).get("alert_context")
    if not isinstance(frozen, AlertReplayCase):
        raise ValueError("invalid_frozen_slice")
    if frozen.inputs.event is None or frozen.inputs.snapshot is None:
        raise ValueError("missing_authoritative_event")
    if not case.get("case_id") or ground_truth.get("case_id") != case["case_id"]:
        raise ValueError("ground_truth_case_mismatch")
    rubric = ground_truth.get("alert_card")
    if not isinstance(rubric, dict):
        raise ValueError("missing_alert_rubric")
    causes = frozenset(filter(None, map(_normalize, _strings(rubric.get("accepted_primary_causes")))))
    evidence_ids = frozenset(_strings(rubric.get("supporting_evidence_ids")))
    if not causes or not evidence_ids:
        raise ValueError("missing_approved_causes_or_evidence")
    if not evidence_ids <= {item.id for item in frozen.inputs.evidence()}:
        raise ValueError("approved_evidence_outside_frozen_cutoff")
    return AlertEvaluation(frozen, causes, evidence_ids)
