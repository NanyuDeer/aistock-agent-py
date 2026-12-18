"""Project into copies of the caller's validated Pydantic envelopes."""

from typing import TypeVar
from zoneinfo import ZoneInfo

from pydantic import BaseModel

from .engine import RefutationResult

J = TypeVar("J", bound=BaseModel)
C = TypeVar("C", bound=BaseModel)


def project(result: RefutationResult, judgment: J, claims: list[C]) -> tuple[J, list[C]]:
    data = judgment.model_dump()
    issues = {i.claim_id: i for i in result.claim_refutations}
    updated = []
    for claim in claims:
        fields = claim.model_dump()
        issue = issues.pop(fields["claim_id"], None)
        if issue:
            if fields["claim_id"] not in data["claims"]:
                raise ValueError("claim outside judgment")
            if issue.alternative and issue.alternative not in fields["alternative_explanations"]:
                fields["alternative_explanations"].append(issue.alternative)
            if issue.invalid_if:
                condition = issue.invalid_if.model_dump()
                condition["verify_at"] = issue.invalid_if.verify_at.astimezone(
                    ZoneInfo("Asia/Shanghai")
                ).date()
                if condition not in fields["invalid_if"]:
                    fields["invalid_if"].append(condition)
            if issue.verdict in ("overturned", "weakened"):
                record = f"{issue.claim_id} {issue.reason} [{', '.join(issue.evidence_ids)}]"
                if record not in data["counter_evidence"]:
                    data["counter_evidence"].append(record)
        updated.append(type(claim).model_validate(fields))
    if issues:
        raise ValueError("missing claim")
    return type(judgment).model_validate(data), updated
