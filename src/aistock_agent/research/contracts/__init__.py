"""研究内核契约（层2 编排 / 层4 状态契约）—— 实体内核，不再桥接 brain_v4。

来源：brain_v4/contracts 的公共契约（2026-11-28 实体化，brain_v4 后续删除）。
契约统一约束：
- 全部 `extra="forbid"`，未知字段必须报错；
- 时间边界 `as_of` / `data_cutoff` / `snapshot_id` 由调用方显式传入；
- 任何字段不得默认取系统当前时间。

顺序敏感：V4Contract 必须先在**本文件**定义，子模块用 ``from . import V4Contract``
取它；若把子模块 import 提到定义之前会触发循环导入。
"""

from pydantic import BaseModel, ConfigDict


class V4Contract(BaseModel):
    """契约基类：拒绝未知字段，避免静默吞掉上游新增字段。"""

    model_config = ConfigDict(extra="forbid")


# ---- 子模块 re-export（必须在 V4Contract 定义之后）----
from .alert import AlertCard  # noqa: E402
from .artifact import (  # noqa: E402
    ArtifactEnvelope,
    ArtifactRelation,
    ArtifactStatus,
    AttributionArtifact,
    ConfidenceLevel,
    ParentStatus,
    ReportArtifact,
    ReportSection,
)
from .briefing import (  # noqa: E402
    BriefingEnvelope,
    EveningBody,
    MiddayBody,
    MorningBody,
    Scenario,
)
from .dual_layer import DualLayerScript  # noqa: E402
from .events import (  # noqa: E402
    CanonicalEventRecord,
    EventObservation,
)
from .evidence import (  # noqa: E402
    EvidenceItem,
    EvidenceKind,
    EvidenceLedger,
    QualityLevel,
)
from .judgment import V4Judgment  # noqa: E402
from .ranking import RankingArtifact, RankingItem  # noqa: E402
from .research import (  # noqa: E402
    CausalEdge,
    EdgeType,
    GapType,
    Hypothesis,
    HypothesisStatus,
    ResearchGap,
    ResearchRequest,
    RevisionAction,
    RevisionEvent,
    RoundLedger,
)
from .shadow import ShadowComparisonEnvelope, ShadowSide  # noqa: E402

__all__ = [
    "V4Contract",
    "V4Judgment",
    # briefing
    "BriefingEnvelope",
    "EveningBody",
    "MiddayBody",
    "MorningBody",
    "Scenario",
    # events
    "CanonicalEventRecord",
    "EventObservation",
    # evidence
    "EvidenceItem",
    "EvidenceLedger",
    "EvidenceKind",
    "QualityLevel",
    # research
    "CausalEdge",
    "EdgeType",
    "GapType",
    "Hypothesis",
    "HypothesisStatus",
    "ResearchGap",
    "ResearchRequest",
    "RevisionAction",
    "RevisionEvent",
    "RoundLedger",
    # shadow
    "ShadowComparisonEnvelope",
    "ShadowSide",
    # artifact / ranking / dual-layer
    "AlertCard",
    "ArtifactEnvelope",
    "ArtifactRelation",
    "ArtifactStatus",
    "AttributionArtifact",
    "ConfidenceLevel",
    "ParentStatus",
    "ReportArtifact",
    "ReportSection",
    "RankingArtifact",
    "RankingItem",
    "DualLayerScript",
    # deliberation
    "AgendaItem",
    "BeliefUpdate",
    "CaseFile",
    "CollaborationDecision",
    "CouncilDecision",
    "DeliberationRoundLedger",
    "InfluenceEdge",
    "Objection",
    "PeerBrief",
    "PositionPaper",
    "ProgressLedger",
    "Rebuttal",
    "RevisionProposal",
]
