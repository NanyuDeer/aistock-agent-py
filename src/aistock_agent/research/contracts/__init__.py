"""研究内核契约桥接包（import 不复制）。

brain_v4 已冻结。这里只 re-export brain_v4/contracts 的公共契约，供主代码库
在假设版本化回改（RevisionEvent/Hypothesis）、充分性（ResearchGap）等场景复用，
不复制任何实现。

契约统一约束（继承 brain_v4/contracts）：
- 全部 extra="forbid"；
- 时间边界 as_of / data_cutoff / snapshot_id 由调用方显式传入；
- 任何字段不得默认取系统当前时间。
"""

from aistock_agent.brain_v4.contracts import V4Contract
from aistock_agent.brain_v4.contracts.deliberation import (
    AgendaItem,
    BeliefUpdate,
    CaseFile,
    CollaborationDecision,
    CouncilDecision,
    DeliberationRoundLedger,
    InfluenceEdge,
    Objection,
    PeerBrief,
    PositionPaper,
    ProgressLedger,
    Rebuttal,
    RevisionProposal,
)
from aistock_agent.brain_v4.contracts.evidence import (
    EvidenceItem,
    EvidenceLedger,
    EvidenceKind,
    QualityLevel,
)
from aistock_agent.brain_v4.contracts.judgment import V4Judgment
from aistock_agent.brain_v4.contracts.research import (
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

__all__ = [
    "V4Contract",
    "V4Judgment",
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
