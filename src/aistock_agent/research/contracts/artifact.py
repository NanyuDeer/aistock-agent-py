"""1 档以上 artifact 的公共外层（P1）。

统一外层字段，避免每个 worker 自造 display_report dict。
类型化契约（RankingArtifact / DualLayerScript）继承本类。
"""

from datetime import date, datetime
from typing import Literal

from pydantic import Field

from . import V4Contract

ArtifactStatus = Literal["ok", "partial", "insufficient"]
ConfidenceLevel = Literal["high", "medium", "low"]
ParentStatus = Literal["ok", "parent_missing"]
ArtifactRelation = Literal[
    "confirm", "weaken", "revise", "reverse", "explain", "verify", "carry_forward"
]


class ArtifactEnvelope(V4Contract):
    """所有 1 档 artifact 的最小公共字段。"""

    artifact_id: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    report_date: date
    as_of: datetime
    data_cutoff: datetime
    run_id: str = Field(min_length=1)
    status: ArtifactStatus
    confidence: ConfidenceLevel
    evidence_ids: list[str] = Field(default_factory=list)
    render_targets: list[str] = Field(default_factory=list)
    schema_version: str = "1.0"
    judgment_id: str | None = None
    parent_judgment_ids: list[str] = Field(default_factory=list)
    parent_status: ParentStatus = "ok"
    relation: ArtifactRelation | None = None


class ReportSection(V4Contract):
    """报告段落：heading + body + 该段引用的证据。"""

    heading: str = Field(min_length=1)
    body: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)


class ReportArtifact(ArtifactEnvelope):
    """stock / sector / event 的通用报告契约（规范 §5.6）。"""

    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    sections: list[ReportSection] = Field(default_factory=list)


class AttributionArtifact(ArtifactEnvelope):
    """sector_trace / stock_trace 的归因契约（规范 §5.6）。

    ``primary_cause`` 是因果结论（不是现象描述）；``evidence_quotes`` 保存可核验的
    来源摘录；``source_level`` 标明证据层级（如 ``market_fact`` / ``event_evidence``）。
    """

    target: str = Field(min_length=1)
    primary_cause: str = Field(min_length=1)
    evidence_quotes: list[str] = Field(default_factory=list)
    source_level: str = Field(default="market_fact", min_length=1)
