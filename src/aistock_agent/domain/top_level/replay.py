"""S13/F4-A：冻结输入的确定性回放。

一段链路，一次算完，产物可直接冻结成 JSON：

    冻结输入（case / slot / sources / claim 草稿 / 缺口 / PIT 证据）
      → EvidenceEnvelope（含被排除证据与原因）
      → ClaimEnvelope（状态由证据推）
      → JudgmentEnvelope（五问 + 四块）
      → WorldStateView（父版本、方法版本、状态与共识 claim 引用）
      → ReplaySnapshot（回放快照）

三条硬约束：

1. **确定性**：不读时钟、不查库、不调 LLM；同一输入两次回放逐字段相同
   （排序在构造时固定，证据与 claim 列表都按 id 排）。
2. **不补**：冻结输入缺什么就是缺什么，缺口写进 ``missing``，不用默认文本或
   实时数据补齐。
3. **不新增生命周期**：快照只**包住** P0 的 JudgmentEnvelope 与其 claim/evidence
   对象，字段身份仍由 P0 决定（judgment_id / claim_id / evidence_id）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aistock_agent.domain.top_level.evidence_projection import (
    ClaimDraft,
    EvidenceProjection,
    project_claims,
    project_evidence,
)
from aistock_agent.domain.top_level.judgment_projection import (
    DEFAULT_IMPLIED_CONDITIONS_MISSING,
    DEFAULT_REPRICING_TRIGGER_MISSING,
    JudgmentInput,
    project_judgment,
)
from aistock_agent.domain.top_level.world_state_view import (
    WORLD_MODEL_METHOD_VERSION,
    WorldStateView,
    project_world_state_view,
)
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    ClaimEnvelope,
    EvidenceEnvelope,
    InvalidIf,
    JudgmentEnvelope,
    PricingQuestionState,
    QuestionKind,
    QuestionState,
    SectionState,
    SlotEnvelope,
    SlotName,
)

ReplayKind = Literal["real", "synthetic"]


class ReplayProvenance(BaseModel):
    """这份回放是拿什么算出来的——真实冻结数据还是构造样本。"""

    model_config = ConfigDict(extra="forbid")

    fixture_group: str = Field(min_length=1)
    fixture_kind: ReplayKind
    source_note: str = ""
    # V1-M2：把回放模式与三段时间做成**结构化**溯源（旧调用方不传，行为不变）。
    # replay_mode 即准入结论：只有 strict 才能被下游（节奏）消费。
    replay_mode: Literal["strict", "reconstructed_post_hoc", "blocked"] | None = None
    artifact_id: str | None = None
    # 输入的行版本（具体到一次计算），与「日期 + 规则版本」分开记
    row_version: str | None = None
    admitted: bool | None = None
    computed_at: datetime | None = None
    available_at: datetime | None = None
    exported_at: datetime | None = None

    @model_validator(mode="after")
    def _synthetic_must_say_so(self) -> ReplayProvenance:
        # 构造样本必须自带说明：防止把构造能力说成生产能力（任务书第三阶段第 6/7 条）。
        if self.fixture_kind == "synthetic" and not self.source_note.strip():
            raise ValueError("fixture_kind=synthetic 时必须写明 source_note（数值来源与局限）")
        return self


class ReplayExclusion(BaseModel):
    """回放中被排除的证据与原因（审计用，不参与 claim）。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=1)
    reasons: list[str] = Field(default_factory=list)


class ReplayWorldStateRefs(BaseModel):
    """WorldStateView 的引用面（不重复携带 judgment，避免快照里出现两份结论）。"""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["cn_market"] = "cn_market"
    method_version: str = Field(min_length=1)
    parent_judgment_id: str | None = None
    change_summary: str = ""
    state_claim_ids: list[str] = Field(default_factory=list)
    consensus_claim_ids: list[str] = Field(default_factory=list)
    source_revision_id: str | None = None


class ReplaySnapshot(BaseModel):
    """一份可冻结、可逐字段对比的回放结果。"""

    model_config = ConfigDict(extra="forbid")

    judgment: JudgmentEnvelope
    claims: list[ClaimEnvelope]
    evidence: list[EvidenceEnvelope]
    world_state: ReplayWorldStateRefs
    excluded_evidence: list[ReplayExclusion] = Field(default_factory=list)
    provenance: ReplayProvenance

    @model_validator(mode="after")
    def _claims_match_judgment(self) -> ReplaySnapshot:
        # 快照里的 claim 必须与 judgment 引用一一对应，否则「回放」就是假的。
        known = {claim.claim_id for claim in self.claims}
        missing = [claim_id for claim_id in self.judgment.claims if claim_id not in known]
        if missing:
            raise ValueError(f"ReplaySnapshot 缺少 judgment 引用的 claim：{missing}")
        extra = sorted(known - set(self.judgment.claims))
        if extra:
            raise ValueError(f"ReplaySnapshot 含有 judgment 未引用的 claim：{extra}")
        # 证据引用必须落在快照的 evidence 里
        evidence_ids = {item.evidence_id for item in self.evidence}
        dangling = sorted(
            {
                evidence_id
                for claim in self.claims
                for evidence_id in claim.evidence_ids
                if evidence_id not in evidence_ids
            }
        )
        if dangling:
            raise ValueError(f"ReplaySnapshot 缺少被 claim 引用的证据：{dangling}")
        # 世界状态的引用必须落在本份 judgment 的 claim 内
        unknown = [
            claim_id
            for claim_id in (*self.world_state.state_claim_ids, *self.world_state.consensus_claim_ids)
            if claim_id not in known
        ]
        if unknown:
            raise ValueError(f"WorldStateView 引用了快照之外的 claim：{sorted(set(unknown))}")
        return self

    # ---- 便捷访问器（值都来自上面的信封，不额外派生状态） ----

    @property
    def case_id(self) -> str:
        return self.judgment.case_id

    @property
    def slot(self) -> SlotName:
        return self.judgment.slot

    @property
    def as_of(self) -> datetime:
        return self.judgment.as_of

    @property
    def data_cutoff(self) -> datetime:
        return self.judgment.data_cutoff

    @property
    def method_version(self) -> str:
        return self.world_state.method_version

    @property
    def judgment_id(self) -> str:
        return self.judgment.judgment_id

    @property
    def claim_ids(self) -> list[str]:
        return list(self.judgment.claims)

    @property
    def evidence_ids(self) -> list[str]:
        return [item.evidence_id for item in self.evidence]

    @property
    def questions(self) -> dict[str, QuestionState | PricingQuestionState]:
        return dict(self.judgment.questions)

    @property
    def sections(self) -> dict[str, SectionState]:
        return dict(self.judgment.sections)

    @property
    def invalidation_conditions(self) -> list[InvalidIf]:
        return list(self.judgment.invalidation_conditions)

    @property
    def verify_at(self) -> date:
        return self.judgment.verify_at

    @property
    def missing_by_question(self) -> dict[str, list[str]]:
        """五问各自的缺口；pricing 把三个子问的缺口并起来。"""
        result: dict[str, list[str]] = {}
        for key, state in self.judgment.questions.items():
            if isinstance(state, PricingQuestionState):
                result[key] = [
                    *state.priced_in.missing,
                    *state.not_priced_in.missing,
                    *state.repricing_trigger.missing,
                ]
            else:
                result[key] = list(state.missing)
        return result

    def claim(self, claim_id: str) -> ClaimEnvelope:
        for item in self.claims:
            if item.claim_id == claim_id:
                return item
        raise KeyError(claim_id)


@dataclass(frozen=True)
class ReplayInputs:
    """冻结输入。全字段显式传入，缺省值一律是常量而不是时钟或库。"""

    case: CaseEnvelope
    slot: SlotEnvelope
    sources: Mapping[str, SourceRecord]
    drafts: Sequence[ClaimDraft]
    gaps: Mapping[QuestionKind, Sequence[str]]
    thesis: str
    provenance: ReplayProvenance
    expectation_evidence: Sequence[EvidenceEnvelope] = ()
    market_move: Mapping[str, Any] | None = None
    counter_evidence: Sequence[str] = ()
    parent_judgment_id: str | None = None
    method_version: str = WORLD_MODEL_METHOD_VERSION
    implied_conditions_missing: Sequence[str] = DEFAULT_IMPLIED_CONDITIONS_MISSING
    repricing_trigger_missing: Sequence[str] = DEFAULT_REPRICING_TRIGGER_MISSING
    change_summary: str = ""
    # 一条 claim 都没有时（例如冻结输入里该段证据在 cutoff 前不可得），
    # verify_at 无法从 claim.invalid_if 推出，必须由调用方显式给；二者至少一个非空。
    invalidation_conditions: Sequence[InvalidIf] = ()
    verify_at: date | None = None
    # 显式指定「哪些 world_change claim 算状态」；None = 沿用自动挑选（旧行为）。
    state_claim_ids: Sequence[str] | None = None
    # 输入事实版本（如 state_daily:D@spec_version）；None = 旧行为（不记录）
    source_revision_id: str | None = None
    # 显式 judgment_id（用于让不同冻结版本可唯一定位）；None = 沿用 P0 默认命名
    judgment_id: str | None = None


@dataclass(frozen=True)
class ReplayResult:
    """回放结果 + 构造过程中的中间件（便于测试断言「谁被排除、为什么」）。"""

    snapshot: ReplaySnapshot
    projection: EvidenceProjection = field(default_factory=EvidenceProjection)
    world_state_view: WorldStateView | None = None


def replay_frozen_case(inputs: ReplayInputs) -> ReplayResult:
    """跑完整链路，返回可冻结的回放快照。

    顺序固定：证据 → claim → judgment → world state → 快照。任何一步都不引入
    外部状态；同一份 ``ReplayInputs`` 两次调用必须得到逐字段相同的 ``snapshot``。
    """
    projection = project_evidence(
        inputs.sources, trade_date=inputs.case.anchor_date, slot=inputs.slot
    )
    evidence: dict[str, EvidenceEnvelope] = dict(projection.by_id)
    for envelope in inputs.expectation_evidence:
        evidence[envelope.evidence_id] = envelope

    claims, dropped = project_claims(
        inputs.drafts,
        case_id=inputs.case.case_id,
        slot=inputs.slot,
        evidence=evidence,
    )
    judgment = project_judgment(
        JudgmentInput(
            case=inputs.case,
            slot=inputs.slot,
            claims=claims,
            thesis=inputs.thesis,
            gaps=inputs.gaps,
            counter_evidence=inputs.counter_evidence,
            market_move=inputs.market_move,
            implied_conditions_missing=inputs.implied_conditions_missing,
            repricing_trigger_missing=inputs.repricing_trigger_missing,
            invalidation_conditions=inputs.invalidation_conditions,
            verify_at=inputs.verify_at,
            judgment_id=inputs.judgment_id,
        )
    )
    world_state = project_world_state_view(
        judgment,
        claims,
        method_version=inputs.method_version,
        parent_judgment_id=inputs.parent_judgment_id,
        change_summary=inputs.change_summary,
        source_revision_id=inputs.source_revision_id,
        state_claim_ids=inputs.state_claim_ids,
    )

    # 排序只为让回放产物可逐字节对比：顺序不是语义，id 集合才是。
    ordered_claims = sorted(claims, key=lambda item: item.claim_id)
    ordered_evidence = sorted(evidence.values(), key=lambda item: item.evidence_id)
    exclusions = sorted(
        (
            ReplayExclusion(evidence_id=item.evidence_id, reasons=list(item.reasons))
            for item in projection.exclusions
        ),
        key=lambda item: item.evidence_id,
    )
    # 被 claim 引用但最终没进证据集的引用（草稿写了、投影没给）也要留痕
    for item in dropped:
        exclusions.append(ReplayExclusion(evidence_id=item.evidence_id, reasons=list(item.reasons)))

    snapshot = ReplaySnapshot(
        judgment=judgment,
        claims=ordered_claims,
        evidence=ordered_evidence,
        world_state=ReplayWorldStateRefs(
            scope=world_state.scope,
            method_version=world_state.method_version,
            parent_judgment_id=world_state.parent_judgment_id,
            change_summary=world_state.change_summary,
            state_claim_ids=list(world_state.state_claim_ids),
            consensus_claim_ids=list(world_state.consensus_claim_ids),
            source_revision_id=world_state.source_revision_id,
        ),
        excluded_evidence=sorted(exclusions, key=lambda item: item.evidence_id),
        provenance=inputs.provenance,
    )
    return ReplayResult(snapshot=snapshot, projection=projection, world_state_view=world_state)
