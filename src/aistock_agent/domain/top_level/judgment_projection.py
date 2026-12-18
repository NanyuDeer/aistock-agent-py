"""S13/F3：把 claim 集合投影成 P0 JudgmentEnvelope（五问 + 四块）。

纪律：

- **五问状态由 claim 状态聚合**，聚合规则只有 ``aggregate_children_status`` 一份；
- **pricing 是复合问**：价格反应与隐含条件分别给状态，外层取两者的聚合（V10）；
- **缺口必须写明**：某问没有 claim 时必须显式给出缺什么，不允许留空或填默认文案
  （PRD §8.1「缺证据正确为 insufficient」）；
- **归因状态与归因区块对齐**：``attribution_status`` 直接取 attribution 区块的状态（V9）；
- **不产资产方向**：本模块不生成任何「利好/利空」判断，surprise 与价格反应各归其问。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from aistock_agent.domain.top_level.derive import aggregate_status
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    ClaimEnvelope,
    ConflictEntry,
    InvalidIf,
    JudgmentEnvelope,
    NodeStatus,
    PricingQuestionState,
    QuestionKind,
    QuestionState,
    SectionState,
    SlotEnvelope,
    ValidFor,
)

# 隐含条件缺口的默认说明：V1 没有估值模型与经营假设，这一问固定不可判。
DEFAULT_IMPLIED_CONDITIONS_MISSING: tuple[str, ...] = ("valuation_model_and_assumptions",)
# 重定价触发条件缺口的默认说明：投影层不发明触发条件，没有输入就写缺口。
DEFAULT_REPRICING_TRIGGER_MISSING: tuple[str, ...] = ("缺少可验证的重新定价触发条件",)

# 非复合的四问（pricing 单独处理）。
PLAIN_QUESTIONS: tuple[QuestionKind, ...] = (
    "world_change",
    "transmission",
    "expectation",
    "regime_break",
)

# 四块投影覆盖的问题（V8 要求 attribution 恰好投影前两问）。
SECTION_QUESTIONS: dict[str, tuple[QuestionKind, ...]] = {
    "attribution": ("world_change", "transmission"),
    "expectation": ("expectation",),
    "pricing": ("pricing",),
    "regime_break": ("regime_break",),
}


def build_judgment_id(case: CaseEnvelope) -> str:
    """judgment id 的确定性命名：``judgment_{anchor}_{subject}_{horizon}``。"""
    return (
        f"judgment_{case.anchor_date:%Y%m%d}_{case.subject.type}_"
        f"{case.subject.code.upper()}_{case.horizon}"
    )


@dataclass(frozen=True)
class JudgmentInput:
    """投影输入：case / slot / 已投影 claim / 缺口 / 失效条件。"""

    case: CaseEnvelope
    slot: SlotEnvelope
    claims: Sequence[ClaimEnvelope]
    thesis: str
    gaps: Mapping[QuestionKind, Sequence[str]]
    counter_evidence: Sequence[str] = ()
    conflicts: Sequence[ConflictEntry] = ()
    invalidation_conditions: Sequence[InvalidIf] = ()
    market_move: Mapping[str, Any] | None = None
    judgment_id: str | None = None
    verify_at: date | None = None
    implied_conditions_missing: Sequence[str] = DEFAULT_IMPLIED_CONDITIONS_MISSING
    repricing_trigger_missing: Sequence[str] = DEFAULT_REPRICING_TRIGGER_MISSING


def _claims_of(claims: Sequence[ClaimEnvelope], question: QuestionKind) -> list[ClaimEnvelope]:
    return [claim for claim in claims if claim.question == question]


def _question_state(
    claims: Sequence[ClaimEnvelope],
    question: QuestionKind,
    gaps: Mapping[QuestionKind, Sequence[str]],
) -> QuestionState:
    """单问聚合：无 claim 时必须给出缺口，有 claim 时按子状态聚合。"""
    missing = [str(item) for item in gaps.get(question, ()) if str(item).strip()]
    selected = _claims_of(claims, question)
    if not selected:
        if not missing:
            raise ValueError(
                f"F3：{question} 没有任何 claim，但没有说明缺口；"
                "缺证据必须写明缺什么，不能靠默认文案补位"
            )
        return QuestionState(status="insufficient", claims=[], missing=missing)
    return QuestionState(
        status=aggregate_status([claim.status for claim in selected]),
        claims=[claim.claim_id for claim in selected],
        missing=missing,
    )


def _pricing_state(
    claims: Sequence[ClaimEnvelope],
    gaps: Mapping[QuestionKind, Sequence[str]],
    implied_missing: Sequence[str],
    repricing_missing: Sequence[str],
) -> PricingQuestionState:
    """pricing 复合问：已含可 confirmed，未含/重定价在无模型时固定 insufficient。"""
    priced_in_missing = [str(item) for item in gaps.get("pricing", ()) if str(item).strip()]
    selected = _claims_of(claims, "pricing")
    if selected:
        priced_in = QuestionState(
            status=aggregate_status([claim.status for claim in selected]),
            claims=[claim.claim_id for claim in selected],
            missing=priced_in_missing,
        )
    else:
        if not priced_in_missing:
            raise ValueError("F3：pricing 没有任何 claim，但没有说明价格反应缺什么")
        priced_in = QuestionState(status="insufficient", claims=[], missing=priced_in_missing)

    implied_missing_list = [str(item) for item in implied_missing if str(item).strip()]
    if not implied_missing_list:
        raise ValueError(
            "F3：not_priced_in/implied_conditions 必须说明缺什么"
            "（V1 无估值模型时不得输出默认条件清单）"
        )
    not_priced_in = QuestionState(
        status="insufficient", claims=[], missing=implied_missing_list
    )

    repricing_missing_list = [str(item) for item in repricing_missing if str(item).strip()]
    if not repricing_missing_list:
        raise ValueError("F3：repricing_trigger 必须说明缺什么（不得用默认触发条件补位）")
    repricing = QuestionState(
        status="insufficient", claims=[], missing=repricing_missing_list
    )
    return PricingQuestionState(
        status=aggregate_status([priced_in.status, not_priced_in.status, repricing.status]),
        priced_in=priced_in,
        not_priced_in=not_priced_in,
        repricing_trigger=repricing,
    )


def _resolve_verify_at(payload: JudgmentInput) -> date:
    """验证日取所有失效条件里最早的一个；没有失效条件就必须显式给。"""
    candidates = [item.verify_at for item in payload.invalidation_conditions]
    for claim in payload.claims:
        candidates.extend(item.verify_at for item in claim.invalid_if)
    if candidates:
        return min(candidates)
    if payload.verify_at is None:
        raise ValueError("F3：既没有失效条件也没有显式 verify_at，研判无法被验证")
    return payload.verify_at


def _has_invalidator(payload: JudgmentInput) -> bool:
    """研判层面是否有可用的失效条件：区块级失效条件或任一 claim 的 invalid_if。"""
    if payload.invalidation_conditions:
        return True
    return any(claim.invalid_if for claim in payload.claims)


def _missing_of(state: QuestionState | PricingQuestionState) -> list[str]:
    """取一个问题的缺口：pricing 把三个子问的缺口并起来。"""
    if isinstance(state, PricingQuestionState):
        return [
            *state.priced_in.missing,
            *state.not_priced_in.missing,
            *state.repricing_trigger.missing,
        ]
    return list(state.missing)


def _section(
    questions: Mapping[str, QuestionState | PricingQuestionState],
    claim_ids_by_question: Mapping[QuestionKind, Sequence[str]],
    question_keys: Sequence[QuestionKind],
) -> SectionState:
    statuses: list[NodeStatus] = [questions[key].status for key in question_keys]
    claim_ids = [
        claim_id for key in question_keys for claim_id in claim_ids_by_question.get(key, ())
    ]
    # 缺口去重（保序）：同一句缺口在 pricing 的两个子问里重复出现时只说一次——
    # 缺口的语义是「缺什么」，重复不携带信息。
    missing: list[str] = []
    for key in question_keys:
        for item in _missing_of(questions[key]):
            if item not in missing:
                missing.append(item)
    return SectionState(
        status=aggregate_status(statuses),
        questions=list(question_keys),
        claims=claim_ids,
        missing=missing,
    )


def project_judgment(payload: JudgmentInput) -> JudgmentEnvelope:
    """claim 集合 → JudgmentEnvelope。

    五问 key 与四块 key 在 P0 是固定集合（V8），这里只负责填内容。
    """
    questions: dict[str, QuestionState | PricingQuestionState] = {}
    for question in PLAIN_QUESTIONS:
        questions[question] = _question_state(payload.claims, question, payload.gaps)
    questions["pricing"] = _pricing_state(
        payload.claims,
        payload.gaps,
        payload.implied_conditions_missing,
        payload.repricing_trigger_missing,
    )

    claim_ids_by_question: dict[QuestionKind, list[str]] = {
        "world_change": [claim.claim_id for claim in _claims_of(payload.claims, "world_change")],
        "transmission": [claim.claim_id for claim in _claims_of(payload.claims, "transmission")],
        "expectation": [claim.claim_id for claim in _claims_of(payload.claims, "expectation")],
        "pricing": [claim.claim_id for claim in _claims_of(payload.claims, "pricing")],
        "regime_break": [claim.claim_id for claim in _claims_of(payload.claims, "regime_break")],
    }
    sections = {
        name: _section(questions, claim_ids_by_question, keys)
        for name, keys in SECTION_QUESTIONS.items()
    }

    return JudgmentEnvelope(
        judgment_id=payload.judgment_id or build_judgment_id(payload.case),
        case_id=payload.case.case_id,
        slot=payload.slot.slot,
        as_of=payload.slot.as_of,
        data_cutoff=payload.slot.data_cutoff,
        valid_for=ValidFor(target_date=payload.slot.target_date, horizon=payload.case.horizon),
        thesis=payload.thesis,
        claims=[claim.claim_id for claim in payload.claims],
        counter_evidence=list(payload.counter_evidence),
        conflicts=list(payload.conflicts),
        market_move=dict(payload.market_move) if payload.market_move is not None else None,
        questions=questions,
        sections=sections,
        # V9：归因状态只有一个来源——attribution 区块。
        attribution_status=sections["attribution"].status,
        invalidation_conditions=list(payload.invalidation_conditions),
        invalidation_status="available" if _has_invalidator(payload) else "no_valid_invalidator",
        verify_at=_resolve_verify_at(payload),
    )
