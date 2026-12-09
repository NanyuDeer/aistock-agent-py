"""S13 F2/F3 冻结样本的装载与投影支持（不含断言，供三个测试模块共用）。

样本分两组：

- ``01_real_20250407``：真实历史行情（2025-04-07 收盘快照的真实指数、广度、涨跌停、
  成交额、板块数据），没有事件类证据；
- ``02_synthetic_complete``：**构造样本**，用于覆盖时点边界（窗口内 / 盘后 / 截止后）
  与 PIT 共识（共识、首发实际值、修订）。数值是构造的，不冒充真实观测。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aistock_agent.domain.attribution.market_move import build_market_move_profile
from aistock_agent.domain.top_level.evidence_projection import (
    ClaimDraft,
    ClaimProjection,
    DraftSupport,
    EvidenceExclusion,
    EvidenceProjection,
    project_claim,
    project_claims,
    project_evidence,
)
from aistock_agent.domain.top_level.expectation import (
    ActualOutcome,
    ExpectationSnapshot,
    actual_evidence,
    consensus_evidence,
)
from aistock_agent.domain.top_level.judgment_projection import JudgmentInput, project_judgment
from aistock_agent.domain.top_level.replay import (
    ReplayInputs,
    ReplayProvenance,
    ReplayResult,
    replay_frozen_case,
)
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    ClaimEnvelope,
    EvidenceEnvelope,
    InvalidIf,
    JudgmentEnvelope,
    PricingDetail,
    SlotEnvelope,
)

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "s13_f2f3"
REAL_GROUP = "01_real_20250407"
SYNTHETIC_GROUP = "02_synthetic_complete"


def _raw(group: str, name: str) -> Any:
    return json.loads((FIXTURES / group / name).read_text(encoding="utf-8"))


def load_case(group: str) -> CaseEnvelope:
    return CaseEnvelope.model_validate(_raw(group, "case.json"))


def load_slot(group: str) -> SlotEnvelope:
    return SlotEnvelope.model_validate(_raw(group, "slot.json"))


def load_sources(group: str) -> dict[str, SourceRecord]:
    return {
        source_id: SourceRecord.model_validate(payload)
        for source_id, payload in _raw(group, "sources.json").items()
    }


def load_expected(group: str) -> dict[str, Any]:
    return dict(_raw(group, "expected.json"))


def _draft_from_payload(payload: Mapping[str, Any]) -> ClaimDraft:
    pricing_detail = payload.get("pricing_detail")
    return ClaimDraft(
        claim_id=str(payload["claim_id"]),
        question=payload["question"],
        statement=str(payload["statement"]),
        supports=tuple(
            DraftSupport(
                evidence_id=str(item["evidence_id"]),
                relation=item["relation"],
                reason=str(item.get("reason", "")),
            )
            for item in payload.get("supports", ())
        ),
        assumptions=tuple(payload.get("assumptions", ())),
        alternative_explanations=tuple(payload.get("alternative_explanations", ())),
        unknowns=tuple(payload.get("unknowns", ())),
        pricing_detail=(
            PricingDetail.model_validate(pricing_detail) if pricing_detail else None
        ),
        invalid_if=tuple(
            InvalidIf.model_validate(item) for item in payload.get("invalid_if", ())
        ),
    )


def load_drafts(group: str) -> list[ClaimDraft]:
    return [_draft_from_payload(item) for item in _raw(group, "drafts.json")]


def load_expectation(group: str) -> tuple[list[ExpectationSnapshot], list[ActualOutcome]]:
    payload = _raw(group, "expectation.json")
    snapshots = [ExpectationSnapshot(**item) for item in payload["consensus"]]
    outcomes = [ActualOutcome(**item) for item in payload["actuals"]]
    return snapshots, outcomes


def expectation_evidence(group: str) -> list[EvidenceEnvelope]:
    """PIT 共识/实际值证据（只有构造组有）。"""
    if not (FIXTURES / group / "expectation.json").exists():
        return []
    snapshots, outcomes = load_expectation(group)
    return [
        *(consensus_evidence(snapshot) for snapshot in snapshots),
        *(actual_evidence(outcome) for outcome in outcomes),
    ]


@dataclass(frozen=True)
class CaseBundle:
    """一组样本的投影结果。"""

    group: str
    case: CaseEnvelope
    slot: SlotEnvelope
    projection: EvidenceProjection
    claims: list[ClaimEnvelope]
    dropped: tuple[EvidenceExclusion, ...]
    expected: dict[str, Any]

    @property
    def evidence(self) -> dict[str, EvidenceEnvelope]:
        """可用证据 + PIT 共识/实际值证据，供 claim 引用。"""
        return dict(self.projection.by_id)

    def judgment(self, *, extra_gaps: Mapping[str, tuple[str, ...]] | None = None) -> JudgmentEnvelope:
        gaps: dict[str, Any] = dict(self.expected.get("gaps", {}))
        if extra_gaps:
            gaps.update(extra_gaps)
        return project_judgment(
            JudgmentInput(
                case=self.case,
                slot=self.slot,
                claims=self.claims,
                thesis="构造/真实样本的研判结论：按五问逐项给状态，缺证据的项保留缺口。",
                gaps=gaps,
            )
        )


def build_bundle(group: str, *, slot: SlotEnvelope | None = None) -> CaseBundle:
    """装载样本并跑一遍 F2 投影（可传入替换的 slot 以对照时间闸门）。"""
    case = load_case(group)
    effective_slot = slot or load_slot(group)
    projection = project_evidence(
        load_sources(group), trade_date=case.anchor_date, slot=effective_slot
    )
    evidence: dict[str, EvidenceEnvelope] = dict(projection.by_id)
    for envelope in expectation_evidence(group):
        evidence[envelope.evidence_id] = envelope
    claims, dropped = project_claims(
        load_drafts(group), case_id=case.case_id, slot=effective_slot, evidence=evidence
    )
    return CaseBundle(
        group=group,
        case=case,
        slot=effective_slot,
        projection=projection,
        claims=claims,
        dropped=dropped,
        expected=load_expected(group),
    )


def claims_by_question(claims: list[ClaimEnvelope], question: str) -> list[ClaimEnvelope]:
    return [claim for claim in claims if claim.question == question]


def single_claim(bundle: CaseBundle, claim_id: str) -> ClaimEnvelope:
    for claim in bundle.claims:
        if claim.claim_id == claim_id:
            return claim
    raise AssertionError(f"样本中没有 claim {claim_id}")


def project_single(
    bundle: CaseBundle, draft: ClaimDraft, *, evidence: Mapping[str, EvidenceEnvelope] | None = None
) -> ClaimProjection:
    """用同一 slot 投影一条自定义草稿（用于构造 partial / 缺证据变体）。"""
    return project_claim(
        draft,
        case_id=bundle.case.case_id,
        slot=bundle.slot,
        evidence=bundle.evidence if evidence is None else evidence,
    )


# ---------------- S13/F4-A：冻结回放输入 ----------------

HISTORICAL_SNAPSHOT = (
    Path(__file__).resolve().parents[1] / "fixtures" / "historical_snapshots" / "2025-04-07.json"
)
# 构造组的行情输入（数值与 02 组 breadth/limits/turnover 一致，非真实观测）
_SYNTHETIC_A_SHARE: dict[str, Any] = {
    "indexes": {
        "SH000300": {"ts_code": "000300.SH", "change_pct": 1.02},
        "SH000001": {"ts_code": "000001.SH", "change_pct": 0.95},
    },
    "breadth": {
        "total_count": 5578,
        "advance_count": 4016,
        "decline_count": 1492,
        "flat_count": 70,
        "advance_ratio": 0.72,
        "equal_weight_change_pct": 1.35,
        "median_change_pct": 1.2,
    },
    "limits": {"up_count": 96, "down_count": 5, "broken_count": 12},
    "turnover": {"change_pct": 11.8},
    "sectors": {
        "top_gainers": [{"pct_change": 3.1}, {"pct_change": 2.8}],
        "top_losers": [{"pct_change": -0.4}, {"pct_change": -0.3}],
    },
}

# 真实组以历史快照为准；构造组用上面的显式输入。两者都走同一个 F1 纯函数。
REPLAY_PARENT_JUDGMENT_ID = "judgment_20261205_market_ALL_1d"


def market_move_payload(group: str) -> dict[str, Any]:
    """F1 行情现象（冻结进回放快照的 ``market_move``）。"""
    case = load_case(group)
    if group == REAL_GROUP:
        raw = json.loads(HISTORICAL_SNAPSHOT.read_text(encoding="utf-8"))
        a_share: dict[str, Any] = {
            key: raw[key] for key in ("indexes", "breadth", "turnover", "limits", "sectors")
        }
        a_share["indexes"] = {item["ts_code"]: item for item in raw["indexes"]}
    else:
        a_share = _SYNTHETIC_A_SHARE
    profile = build_market_move_profile(a_share, load_sources(group), case.anchor_date.isoformat())
    return dict(profile.model_dump(mode="json"))


def _provenance(group: str) -> ReplayProvenance:
    if group == REAL_GROUP:
        return ReplayProvenance(
            fixture_group=group,
            fixture_kind="real",
            source_note="2025-04-07 真实收盘快照（指数/广度/涨跌停/成交额/板块），无事件类证据",
        )
    return ReplayProvenance(
        fixture_group=group,
        fixture_kind="synthetic",
        source_note=(
            "构造样本：行情与事件时点、PIT 共识/首发/修订数值均为构造值，"
            "只用于验证规则，不代表任何真实观测或生产数据能力"
        ),
    )


def replay_inputs(group: str) -> ReplayInputs:
    """装载冻结输入（case/slot/sources/drafts/gaps/PIT 证据/行情上下文）。"""
    expected = load_expected(group)
    return ReplayInputs(
        case=load_case(group),
        slot=load_slot(group),
        sources=load_sources(group),
        drafts=load_drafts(group),
        gaps=dict(expected.get("gaps", {})),
        thesis="冻结回放：按五问逐项给状态，缺证据的项保留缺口，不用默认文本补齐。",
        provenance=_provenance(group),
        expectation_evidence=expectation_evidence(group),
        market_move=market_move_payload(group),
        parent_judgment_id=None if group == REAL_GROUP else REPLAY_PARENT_JUDGMENT_ID,
        change_summary="首版" if group == REAL_GROUP else "维持上一版状态，补充盘中共识事件",
    )


def replay(group: str) -> ReplayResult:
    return replay_frozen_case(replay_inputs(group))
