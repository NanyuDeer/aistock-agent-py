"""Shared card contract for alert and watchlist insight."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from .artifact import ArtifactEnvelope

NonBlankText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class AlertCard(ArtifactEnvelope):
    """An evidence-backed attribution for a card or notification.

    The inherited status describes artifact completeness. Judgment status
    describes whether the attribution is provisional or confirmed.
    """

    profile: Literal["alert", "insight"]
    judgment_status: Literal["provisional", "confirmed"]
    event_id: NonBlankText | None = None
    primary_cause: NonBlankText | None = None
    evidence_ids: list[NonBlankText] = Field(default_factory=list)
    evidence_quotes: list[NonBlankText] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_attribution(self) -> "AlertCard":
        if self.as_of.utcoffset() is None or self.data_cutoff.utcoffset() is None:
            raise ValueError("as_of and data_cutoff must have explicit time zones")
        if self.data_cutoff > self.as_of:
            raise ValueError("data_cutoff cannot be after as_of")
        if self.primary_cause is not None and not (self.evidence_ids and self.evidence_quotes):
            raise ValueError("primary_cause requires evidence IDs and quotes")
        if self.status == "insufficient" and self.primary_cause is not None:
            raise ValueError("insufficient cards cannot assert a primary_cause")
        if self.judgment_status == "confirmed" and (
            self.event_id is None or self.primary_cause is None
        ):
            raise ValueError("confirmed cards require an event_id and an evidence-backed primary_cause")
        return self

    @model_validator(mode="after")
    def validate_parent_lineage(self) -> "AlertCard":
        if "parent_missing" in self.parent_judgment_ids:
            raise ValueError("parent_missing is a status, not a parent judgment ID")
        if bool(self.parent_judgment_ids) != (self.relation is not None):
            raise ValueError("parent judgment IDs and relation must be provided together")
        if self.parent_status == "parent_missing" and (
            self.parent_judgment_ids or self.status == "ok"
        ):
            raise ValueError("parent_missing requires a degraded card with no parent judgment IDs")
        return self
