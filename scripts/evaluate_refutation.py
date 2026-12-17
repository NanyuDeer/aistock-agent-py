"""Score reviewed, pre-labelled historical runs locally, without a model call."""

import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from aistock_agent.research.refutation.engine import RefutationResult


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    result_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    label: Literal["correct", "wrong"]
    labeled_at: AwareDatetime
    run_id: str = Field(min_length=1)
    created_at: AwareDatetime
    reviewer: str = Field(min_length=1)
    review_note: str = Field(min_length=1)
    report: RefutationResult


def score(raw: object) -> dict[str, object]:
    cases = TypeAdapter(list[Case]).validate_python(raw)
    if len(cases) != 6 or sum(c.label == "wrong" for c in cases) != 3:
        raise ValueError("need three wrong and three correct judgments")
    for field in ("result_id", "snapshot_id", "run_id"):
        if len({getattr(c, field) for c in cases}) != 6:
            raise ValueError(f"duplicate {field}")
    if any(c.labeled_at >= c.created_at for c in cases):
        raise ValueError("labels must precede evaluation")
    for c in cases:
        r = c.report
        if r.overall_verdict == "overturned" and (
            not r.evidence_ids
            or not r.coverage.admitted
            or not any(i.verdict == "overturned" for i in r.claim_refutations)
        ):
            raise ValueError("unsupported overturn")
    hits = sum(c.label == "wrong" and c.report.overall_verdict == "overturned" for c in cases)
    errors = sum(c.label == "correct" and c.report.overall_verdict == "overturned" for c in cases)
    return {
        "TD-6": hits,
        "TD-7": errors,
        "threshold_met": hits >= 2 and errors <= 1,
        "cases": [
            dict(
                result_id=c.result_id,
                label=c.label,
                verdict=c.report.overall_verdict,
                evidence_ids=c.report.evidence_ids,
                review_note=c.review_note,
            )
            for c in cases
        ],
    }


if __name__ == "__main__":
    summary = score(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    sys.exit(0 if summary["threshold_met"] else 1)
