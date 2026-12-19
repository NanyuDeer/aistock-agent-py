"""任务 7 review 适配器：把 MarketTraceResult + MarketTraceSnapshot 确定性投影成
P0 ``JudgmentEnvelope`` / ``ClaimEnvelope`` / ``EvidenceEnvelope`` 与五问 payload。

纪律：

1. **确定性**：不读时钟、不查库、不调 LLM、不用随机数；同一输入重复投影逐字段相同；
   ``as_of`` / ``data_cutoff`` / ``date`` 只来自快照或显式参数；
2. **不编造**：文本只取自 trace 候选结论 / 因果链节点 / 现象摘要 / 显式缺口；
   找不到证据就写成 ``insufficient`` + 具体 ``missing``，不引用不存在的 ``evidence_id``；
3. **契约优先**：五问/四块/三句 pricing/传导深度都满足 V1–V19；Q3 保持
   ``insufficient`` 且 ``missing`` 带机器码 ``official_release_proof_unavailable``；
4. **旧字段兼容**：Task 3 才会给 ``MarketTraceResult`` 加 ``transmission_assessment`` /
   ``pricing_statements`` / ``question_conflicts``，这里一律用 ``getattr`` 读取，缺失即走
   确定性降级。
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import structlog
from pydantic import BaseModel, ValidationError

from aistock_agent.domain.top_level.derive import (
    aggregate_status,
    check_evidence_admission,
    derive_claim_status,
)
from aistock_agent.domain.top_level.evidence_projection import market_close_at
from aistock_agent.domain.top_level.expectation_source import (
    OFFICIAL_PROOF_BLOCKER,
    unavailable_q3,
)
from aistock_agent.domain.top_level.judgment_projection import build_judgment_id
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    ClaimEnvelope,
    ConflictEntry,
    EvidenceAdmission,
    EvidenceEnvelope,
    EvidenceSupport,
    InvalidIf,
    JudgmentEnvelope,
    NodeStatus,
    PricingDetail,
    PricingQuestionState,
    QuestionKind,
    QuestionState,
    SectionState,
    SlotEnvelope,
    SubjectRef,
    TransmissionDepth,
    ValidFor,
    build_case_id,
    contains_precise_pricing_percentage,
    resolve_transmission_depth,
)

logger = structlog.get_logger()

_SHANGHAI = ZoneInfo("Asia/Shanghai")
_PRECISION_UNVERIFIED = "published_at_precision_unverified"
_PRODUCER = "review_adapter"

FIVE_QUESTIONS: tuple[tuple[QuestionKind, str], ...] = (
    ("world_change", "世界在变什么"),
    ("transmission", "怎么影响经济-产业-公司"),
    ("expectation", "市场形成了什么预期"),
    ("pricing", "价格里反映多少"),
    ("regime_break", "什么会打破平衡"),
)
_FIVE_QUESTION_KEYS: frozenset[str] = frozenset(key for key, _ in FIVE_QUESTIONS)

_INFLOW_WORDS: tuple[str, ...] = ("资金流入", "资金回流", "净流入", "增量资金")
_PRICED_WORDS: tuple[str, ...] = ("已反映", "充分定价", "已定价", "已计入", "完全反映")
_TRANSMISSION_STAGES: tuple[str, ...] = ("trigger", "transmission", "exposure", "repricing")

_ADMISSION_RANK: dict[str, int] = {"ok": 0, "partial": 1, "failed": 2}

_FALLBACK_NOT_PRICED_IN = "缺少估值模型与经营假设，无法识别尚未计入价格的预期"
_FALLBACK_REPRICING_TRIGGER = "缺少可验证的重新定价触发条件"


def _ensure_tz(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _resolve_date(report_date: str | None, snapshot: MarketTraceSnapshot) -> date:
    raw = report_date if report_date else snapshot.trade_date
    text = str(raw).strip()
    try:
        return date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"review_adapter：无法解析报告日期 {raw!r}") from exc


def _local_date(value: datetime) -> date:
    return value.astimezone(_SHANGHAI).date()


def _field(obj: object, name: str, default: object = None) -> object:
    """同时兼容 Pydantic 对象、普通对象与 Mapping（Task 3 字段 / model_construct）。"""
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _str_list(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, list | tuple):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _weaken(left: EvidenceAdmission, right: EvidenceAdmission) -> EvidenceAdmission:
    return left if _ADMISSION_RANK[left] >= _ADMISSION_RANK[right] else right


def _slug(value: str) -> str:
    return re.sub(r"\s+", "_", value.strip()) or "item"


# ---------------- 证据投影 ----------------


def _is_precision_unverified(
    source_id: str, record: SourceRecord, snapshot: MarketTraceSnapshot
) -> bool:
    """任务 6 口径：检索证据的 published_at 精度未经核验，不得支撑 confirmed。"""
    try:
        dumped = record.model_dump(mode="json")
        if _PRECISION_UNVERIFIED in str(dumped):
            return True
    except Exception:  # pragma: no cover - 防御非标准对象
        pass
    looks_search = source_id.startswith("SEARCH_") or record.provider.lower().startswith(
        "search:"
    )
    if not looks_search:
        return False
    for status in snapshot.collection_status.values():
        reason = str(getattr(status, "reason", "") or "")
        if _PRECISION_UNVERIFIED in reason:
            return True
    # 检索登记表里的 SEARCH_* 本身就来自精度未核验的共享检索通道
    return True


def _source_evidence(
    source_id: str,
    record: SourceRecord,
    *,
    anchor_date: date,
    slot: SlotEnvelope,
    snapshot: MarketTraceSnapshot,
) -> EvidenceEnvelope:
    observed_at: datetime | None = None
    if record.kind == "market_fact":
        anchor = _local_date(record.occurred_at) if record.occurred_at is not None else anchor_date
        observed_at = market_close_at(anchor)
    base = EvidenceEnvelope(
        evidence_id=source_id,
        kind="structured" if record.kind == "market_fact" else "news",
        source=record.provider,
        source_ref=record.url or f"{record.provider}:{source_id}",
        title=record.title,
        content=record.content,
        occurred_at=_ensure_tz(record.occurred_at),
        published_at=_ensure_tz(record.published_at),
        observed_at=observed_at,
        fetched_at=(
            _ensure_tz(record.captured_at)
            or _ensure_tz(snapshot.captured_at)
            or datetime.fromtimestamp(0, UTC)
        ),
        admission="ok",
        source_quality=record.quality,
    )
    gate, _gate_reasons = check_evidence_admission(base, slot)
    cap: EvidenceAdmission = "ok"
    if (
        record.kind == "market_fact"
        and record.occurred_at is not None
        and _local_date(record.occurred_at) != anchor_date
    ):
        cap = "partial"
    if _is_precision_unverified(source_id, record, snapshot):
        # 任务 6 口径：检索证据（SEARCH_*/search: provider）的发布时间精度未经核验，
        # 不得支撑 confirmed；这里降为 partial（不直接拒绝），由 confirmed 准入门槛拦住。
        cap = "partial"
    admission = _weaken(gate, cap)
    return base.model_copy(update={"admission": admission})


def _merged_sources(
    snapshot: MarketTraceSnapshot, extra_sources: Mapping[str, SourceRecord] | None
) -> dict[str, SourceRecord]:
    merged: dict[str, SourceRecord] = {}
    if extra_sources:
        merged.update(dict(extra_sources))
    merged.update(dict(snapshot.sources))
    return merged


def _build_evidence(
    snapshot: MarketTraceSnapshot,
    extra_sources: Mapping[str, SourceRecord] | None,
    *,
    anchor_date: date,
    slot: SlotEnvelope,
) -> list[EvidenceEnvelope]:
    records = _merged_sources(snapshot, extra_sources)
    envelopes = [
        _source_evidence(
            source_id,
            records[source_id],
            anchor_date=anchor_date,
            slot=slot,
            snapshot=snapshot,
        )
        for source_id in sorted(records)
    ]
    return envelopes


# ---------------- claim 构造 ----------------


def _support_reason(evidence_id: str, relation: str) -> str:
    # 注意：reason 必须通过 V7 的 reason_is_specific（≥12 字且不含空泛词）。
    if relation == "direct":
        return f"冻结来源 {evidence_id} 直接记录该判断所需事实，构成直接证据支持"
    return f"冻结来源 {evidence_id} 作为背景事实被引用，用于界定该判断的证据边界"


def _supports_for(
    specs: Sequence[tuple[str, str]],
    evidence_by_id: Mapping[str, EvidenceEnvelope],
) -> list[EvidenceSupport]:
    supports: list[EvidenceSupport] = []
    seen: set[str] = set()
    for evidence_id, relation in specs:
        if evidence_id in seen:
            continue
        envelope = evidence_by_id.get(evidence_id)
        if envelope is None or envelope.admission == "failed":
            continue
        seen.add(evidence_id)
        supports.append(
            EvidenceSupport(
                evidence_id=evidence_id,
                relation=relation,  # type: ignore[arg-type]
                reason=_support_reason(evidence_id, relation),
            )
        )
    return supports


def _build_claim(
    *,
    claim_id: str,
    question: QuestionKind,
    statement: str,
    support_specs: Sequence[tuple[str, str]],
    evidence_by_id: Mapping[str, EvidenceEnvelope],
    case: CaseEnvelope,
    slot: SlotEnvelope,
    trace_status: str | None = None,
    pricing_detail: PricingDetail | None = None,
    invalid_if: Sequence[InvalidIf] = (),
    allow_confirm: bool = True,
) -> ClaimEnvelope:
    supports = _supports_for(support_specs, evidence_by_id)
    ok_ids = {
        support.evidence_id
        for support in supports
        if evidence_by_id[support.evidence_id].admission == "ok"
    }
    status: NodeStatus = derive_claim_status(
        supports=supports,
        admitted_ids=ok_ids,
        unknowns=[],
        alternatives=[],
    )
    ok_supports = [support for support in supports if support.evidence_id in ok_ids]
    if status == "confirmed" and len(ok_supports) != len(supports):
        status = "hypothesis"
    elif status == "insufficient" and supports:
        status = "hypothesis"
    if trace_status == "weak" and status == "confirmed":
        status = "hypothesis"
    if trace_status in ("rejected", "insufficient"):
        status = "insufficient"
    if not allow_confirm and status == "confirmed":
        status = "hypothesis"
    return ClaimEnvelope(
        claim_id=claim_id,
        case_id=case.case_id,
        slot=slot.slot,
        question=question,
        statement=statement,
        evidence_ids=[support.evidence_id for support in supports],
        evidence_support=supports,
        pricing_detail=pricing_detail,
        invalid_if=list(invalid_if),
        invalidation_status="available" if invalid_if else "no_valid_invalidator",
        status=status,
        produced_by=_PRODUCER,
    )


def _invalidation_conditions(
    trace: MarketTraceResult, target_date: date
) -> list[InvalidIf]:
    result: list[InvalidIf] = []
    seen: set[str] = set()
    for text in _str_list(_field(trace, "invalidation_conditions", [])):
        if text in seen:
            continue
        seen.add(text)
        result.append(
            InvalidIf(condition=text, window="1 个交易日", verify_at=target_date)
        )
    return result


def _candidate_id(candidate: object, index: int) -> str:
    raw = str(_field(candidate, "id", "") or "").strip()
    return _slug(raw) if raw else f"candidate_{index + 1}"


def _candidate_nodes(candidate: object) -> list[object]:
    chain = _field(candidate, "chain", None)
    if chain is None:
        return []
    nodes = _field(chain, "nodes", None)
    if nodes is None and isinstance(chain, list | tuple):
        nodes = chain
    if not isinstance(nodes, list | tuple):
        return []
    return [node for node in nodes]


def _unique_claim_id(base: str, used: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate)
    return candidate


# ---------------- 投影主流程 ----------------


@dataclass(frozen=True)
class _Projection:
    anchor_date: date
    target_date: date
    case: CaseEnvelope
    slot: SlotEnvelope
    judgment: JudgmentEnvelope
    claims: tuple[ClaimEnvelope, ...]
    evidence: tuple[EvidenceEnvelope, ...]
    pricing_detail: PricingDetail


def _model_chain_and_self_assessed(
    trace: MarketTraceResult,
) -> tuple[list[str], bool]:
    assessment = getattr(trace, "transmission_assessment", None)
    if assessment is None:
        return [], False
    self_assessed = _as_bool(_field(assessment, "self_assessed", False))
    raw_chain = _field(assessment, "chain", None) or []
    if isinstance(raw_chain, list | tuple):
        chain = [str(item).strip() for item in raw_chain if str(item).strip()]
    else:
        chain = []
    return chain, self_assessed


def _safe_pricing_text(
    value: object,
    fallback: str,
    *,
    field_name: str,
    reject_any_percentage: bool,
) -> str:
    text = str(value or "").strip()
    if not text:
        return fallback
    if contains_precise_pricing_percentage(text) or (reject_any_percentage and "%" in text):
        logger.warning(
            "pricing_statement_dropped",
            field=field_name,
            reason="precise_percentage_not_allowed",
        )
        return fallback
    return text


def _fallback_priced_in(primary_candidate: object | None) -> str:
    if primary_candidate is not None:
        verdict = str(_field(primary_candidate, "verdict", "") or "").strip()
        if (
            verdict
            and "%" not in verdict
            and not contains_precise_pricing_percentage(verdict)
        ):
            return f"现有价格反应已体现主因线索（{verdict[:80]}）"
    return "现有价格反应仅体现行情事实，主因尚未确认"


def _resolve_pricing_detail(
    trace: MarketTraceResult, primary_candidate: object | None
) -> PricingDetail:
    fallback_priced_in = _fallback_priced_in(primary_candidate)
    unresolved = _str_list(_field(trace, "unresolved_questions", []))
    invalidation = _str_list(_field(trace, "invalidation_conditions", []))
    fallback_not_priced_in = _safe_pricing_text(
        unresolved[0] if unresolved else None,
        _FALLBACK_NOT_PRICED_IN,
        field_name="not_priced_in",
        reject_any_percentage=True,
    )
    fallback_trigger = _safe_pricing_text(
        invalidation[0] if invalidation else None,
        _FALLBACK_REPRICING_TRIGGER,
        field_name="repricing_trigger",
        reject_any_percentage=True,
    )

    statements = getattr(trace, "pricing_statements", None)
    if statements is not None:
        priced_in = _safe_pricing_text(
            _field(statements, "priced_in", None),
            fallback_priced_in,
            field_name="priced_in",
            reject_any_percentage=False,
        )
        not_priced_in = _safe_pricing_text(
            _field(statements, "not_priced_in", None),
            fallback_not_priced_in,
            field_name="not_priced_in",
            reject_any_percentage=False,
        )
        repricing_trigger = _safe_pricing_text(
            _field(statements, "repricing_trigger", None),
            fallback_trigger,
            field_name="repricing_trigger",
            reject_any_percentage=False,
        )
    else:
        priced_in = fallback_priced_in
        not_priced_in = fallback_not_priced_in
        repricing_trigger = fallback_trigger

    try:
        return PricingDetail(
            priced_in=priced_in,
            not_priced_in=not_priced_in,
            repricing_trigger=repricing_trigger,
        )
    except ValidationError:  # pragma: no cover - 双保险：任何异常值都退回安全三句
        logger.warning("pricing_detail_fallback", reason="validation_failed")
        return PricingDetail(
            priced_in="现有价格反应仅体现行情事实，主因尚未确认",
            not_priced_in=_FALLBACK_NOT_PRICED_IN,
            repricing_trigger=_FALLBACK_REPRICING_TRIGGER,
        )


def _read_question_conflicts(trace: MarketTraceResult) -> list[ConflictEntry]:
    raw_conflicts = getattr(trace, "question_conflicts", None) or []
    if not isinstance(raw_conflicts, list | tuple):
        return []
    result: list[ConflictEntry] = []
    for item in raw_conflicts:
        kind = str(_field(item, "kind", "") or "").strip()
        resolution = str(_field(item, "resolution", "") or "").strip()
        parties_raw = _field(item, "parties", None) or []
        if not kind or not resolution or not isinstance(parties_raw, list | tuple):
            continue
        if not parties_raw:
            continue
        parties = [str(party).strip() for party in parties_raw]
        if any(not party or party not in _FIVE_QUESTION_KEYS for party in parties):
            continue
        reason = str(_field(item, "reason", "") or "").strip()
        result.append(
            ConflictEntry(
                kind=kind,
                parties=parties,
                resolution=resolution,
                reason=reason,
            )
        )
    return result


def _derive_conflicts(
    trace: MarketTraceResult,
    *,
    transmission_chain: Sequence[str],
    transmission_claims: Sequence[ClaimEnvelope],
    pricing_detail: PricingDetail,
) -> list[ConflictEntry]:
    items = _read_question_conflicts(trace)
    primary = str(trace.primary_chain_id or "").strip()
    alternative = str(trace.alternative_chain_id or "").strip()
    if primary and alternative and primary != alternative:
        items.append(
            ConflictEntry(
                kind="competing_hypotheses",
                # parties 只用五问 key（前端 FB-8 直接渲染）；候选英文 id 放 reason。
                parties=["world_change", "transmission"],
                resolution=f"主因采信 {primary}，备选 {alternative} 保留为弱假设",
                reason=(
                    f"主因 {primary} 与备选 {alternative} 因果链同时存在，"
                    "保留竞争假设供后续验证"
                ),
            )
        )
    q2_text = " ".join(transmission_chain) + " " + " ".join(
        claim.statement for claim in transmission_claims
    )
    q4_text = " ".join(
        [pricing_detail.priced_in, pricing_detail.not_priced_in, pricing_detail.repricing_trigger]
    )
    if any(word in q2_text for word in _INFLOW_WORDS) and any(
        word in q4_text for word in _PRICED_WORDS
    ):
        items.append(
            ConflictEntry(
                kind="transmission_vs_pricing",
                parties=["transmission", "pricing"],
                resolution="保留分歧并降级定价判断",
                reason="传导问提到资金流入类表述，定价问称价格已反映，两者口径存在分歧",
            )
        )
    deduped: list[ConflictEntry] = []
    seen: set[tuple[str, tuple[str, ...]]] = set()
    for item in items:
        key = (item.kind, tuple(item.parties))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
    return deduped


def _question_missing(state: QuestionState | PricingQuestionState) -> list[str]:
    if isinstance(state, PricingQuestionState):
        raw = [
            *state.priced_in.missing,
            *state.not_priced_in.missing,
            *state.repricing_trigger.missing,
        ]
    else:
        raw = list(state.missing)
    deduped: list[str] = []
    for item in raw:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _question_claim_ids(state: QuestionState | PricingQuestionState) -> list[str]:
    if isinstance(state, PricingQuestionState):
        raw = [
            *state.priced_in.claims,
            *state.not_priced_in.claims,
            *state.repricing_trigger.claims,
        ]
    else:
        raw = list(state.claims)
    deduped: list[str] = []
    for item in raw:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _project(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    report_date: str | None = None,
) -> _Projection:
    anchor_date = _resolve_date(report_date, snapshot)
    target_date = anchor_date + timedelta(days=1)
    as_of = _ensure_tz(snapshot.captured_at)
    assert as_of is not None
    subject = SubjectRef(type="market", code="ALL", name="A股市场")
    case = CaseEnvelope(
        case_id=build_case_id("market_insight", subject, anchor_date, "1d"),
        profile="market_insight",
        subject=subject,
        anchor_date=anchor_date,
        horizon="1d",
        baseline="收盘冻结快照与市场现象发现",
        trigger="review",
        created_at=as_of,
    )
    slot = SlotEnvelope(
        case_id=case.case_id,
        slot="daily_chain",
        run_date=anchor_date,
        target_date=target_date,
        as_of=as_of,
        started_at=as_of,
        data_cutoff=as_of,
        purpose="explain_market_window",
        market_window_end=as_of,
    )

    evidence_list = _build_evidence(
        snapshot, extra_sources, anchor_date=anchor_date, slot=slot
    )
    evidence_by_id = {item.evidence_id: item for item in evidence_list}
    date_tag = f"{anchor_date:%Y%m%d}"
    used_ids: set[str] = set()
    all_claims: list[ClaimEnvelope] = []
    trace_invalidation = _invalidation_conditions(trace, target_date)

    # 候选与主因选择
    candidates = list(trace.candidates)
    candidate_keys = [_candidate_id(candidate, index) for index, candidate in enumerate(candidates)]
    primary_id = str(trace.primary_chain_id or "").strip()
    primary_index: int | None = None
    for index, candidate in enumerate(candidates):
        if candidate_keys[index] == _slug(primary_id) or str(
            _field(candidate, "id", "")
        ).strip() == primary_id:
            primary_index = index
            break
    primary_candidate: object | None = (
        candidates[primary_index] if primary_index is not None else None
    )
    live_pairs = [
        (index, candidate)
        for index, candidate in enumerate(candidates)
        if str(_field(candidate, "status", "") or "").strip() in ("supported", "weak")
    ]
    selected_pairs = (
        [(primary_index, candidates[primary_index])]
        if primary_index is not None
        else live_pairs
    )

    # ---- Q1：现象 + 候选结论 ----
    world_claims: list[ClaimEnvelope] = []
    discovery = snapshot.phenomenon_discovery
    if discovery.primary is not None:
        phenomenon = discovery.primary
        fact_specs = [
            (fact_id, "direct")
            for fact_id in phenomenon.fact_ids
            if fact_id in evidence_by_id and evidence_by_id[fact_id].admission != "failed"
        ]
        statement = phenomenon.summary.strip() or f"市场现象：{phenomenon.kind}"
        claim = _build_claim(
            claim_id=_unique_claim_id(f"claim_{date_tag}_phenomenon", used_ids),
            question="world_change",
            statement=statement,
            support_specs=fact_specs,
            evidence_by_id=evidence_by_id,
            case=case,
            slot=slot,
            invalid_if=trace_invalidation,
        )
        world_claims.append(claim)

    for index, candidate in enumerate(candidates):
        candidate_key = candidate_keys[index]
        verdict = str(_field(candidate, "verdict", "") or "").strip()
        nodes = _candidate_nodes(candidate)
        if not verdict:
            verdict = "；".join(
                str(_field(node, "claim", "") or "").strip()
                for node in nodes
                if str(_field(node, "claim", "") or "").strip()
            )
        if not verdict:
            continue
        support_ids = _str_list(_field(candidate, "supporting_evidence_ids", []))
        claim = _build_claim(
            claim_id=_unique_claim_id(f"claim_{date_tag}_{candidate_key}", used_ids),
            question="world_change",
            statement=verdict,
            support_specs=[(eid, "direct") for eid in support_ids],
            evidence_by_id=evidence_by_id,
            case=case,
            slot=slot,
            trace_status=str(_field(candidate, "status", "") or ""),
            invalid_if=trace_invalidation,
        )
        world_claims.append(claim)

    all_claims.extend(world_claims)
    if world_claims:
        q1_status: NodeStatus = aggregate_status([claim.status for claim in world_claims])
    else:
        q1_status = "insufficient"
    q1_missing: list[str] = []
    if not world_claims:
        q1_missing.append("缺少市场现象与候选归因证据，无法回答世界在变什么")
    elif q1_status == "insufficient":
        q1_missing.append("现有证据不足以确认世界在变什么")
    q1_state = QuestionState(
        status=q1_status,
        claims=[claim.claim_id for claim in world_claims],
        missing=q1_missing,
    )

    # ---- Q2：传导链与四级深度 ----
    node_chain: list[str] = []
    transmission_claims: list[ClaimEnvelope] = []
    for cand_index, selected in selected_pairs:
        candidate_key = candidate_keys[cand_index]
        nodes = _candidate_nodes(selected)
        staged_nodes = [
            node
            for node in nodes
            if str(_field(node, "stage", "") or "").strip() in _TRANSMISSION_STAGES
        ]
        if not staged_nodes:
            staged_nodes = nodes
        parts = [
            str(_field(node, "claim", "") or "").strip()
            for node in staged_nodes
            if str(_field(node, "claim", "") or "").strip()
        ]
        node_chain.extend(parts)
        if not parts:
            continue
        support_ids = _str_list(_field(selected, "supporting_evidence_ids", []))
        for node in staged_nodes:
            for eid in _str_list(_field(node, "evidence_ids", [])):
                if eid not in support_ids:
                    support_ids.append(eid)
        statement = "→".join(parts) if len(parts) > 1 else parts[0]
        claim = _build_claim(
            claim_id=_unique_claim_id(
                f"claim_{date_tag}_{candidate_key}_transmission", used_ids
            ),
            question="transmission",
            statement=statement,
            support_specs=[(eid, "direct") for eid in support_ids],
            evidence_by_id=evidence_by_id,
            case=case,
            slot=slot,
            trace_status=str(_field(selected, "status", "") or ""),
            invalid_if=trace_invalidation,
        )
        transmission_claims.append(claim)

    model_chain, self_assessed = _model_chain_and_self_assessed(trace)
    chain = model_chain if model_chain else node_chain
    transmission_depth, depth_warnings = resolve_transmission_depth(
        chain=chain, self_assessed=self_assessed
    )
    if depth_warnings:
        logger.warning(
            "transmission_depth_downgraded",
            trade_date=anchor_date.isoformat(),
            depth=transmission_depth.depth,
            self_assessed=self_assessed,
            warnings=depth_warnings,
        )

    all_claims.extend(transmission_claims)
    if transmission_claims:
        q2_status: NodeStatus = aggregate_status(
            [claim.status for claim in transmission_claims]
        )
    else:
        q2_status = "insufficient"
    q2_missing: list[str] = []
    if not chain:
        q2_missing.append("缺少传导链文本，无法回答怎么影响经济-产业-公司")
    elif not transmission_claims:
        q2_missing.append("传导链存在但缺少可投影的传导判断")
    if q2_status == "insufficient" and not q2_missing:
        q2_missing.append("缺少可验证的传导证据，无法确认传导链条")
    q2_state = QuestionState(
        status=q2_status,
        claims=[claim.claim_id for claim in transmission_claims],
        missing=q2_missing,
        transmission_depth=transmission_depth,
    )

    # ---- Q3：预期始终 insufficient + 机器码缺口（不硬填） ----
    q3 = unavailable_q3(
        reason="expectation_ledger_not_consulted",
        extra_blockers=(OFFICIAL_PROOF_BLOCKER,),
    )
    q3_state = QuestionState(
        status="insufficient",
        claims=[],
        missing=list(q3.missing),
    )

    # ---- Q4：价格三句话 + pricing claim ----
    pricing_detail = _resolve_pricing_detail(trace, primary_candidate)
    pricing_specs: list[tuple[str, str]] = []
    if primary_candidate is not None:
        for eid in _str_list(_field(primary_candidate, "supporting_evidence_ids", [])):
            pricing_specs.append((eid, "direct"))
    else:
        for _index, live_candidate in live_pairs:
            for eid in _str_list(_field(live_candidate, "supporting_evidence_ids", [])):
                pricing_specs.append((eid, "direct"))
    structured_ids = [
        source_id
        for source_id in sorted(evidence_by_id)
        if evidence_by_id[source_id].kind == "structured"
        and evidence_by_id[source_id].admission != "failed"
    ]
    for source_id in structured_ids[:2]:
        pricing_specs.append((source_id, "context"))
    pricing_statement = (
        f"价格已含：{pricing_detail.priced_in}；尚未计入：{pricing_detail.not_priced_in}；"
        f"重定价触发：{pricing_detail.repricing_trigger}"
    )
    pricing_claim = _build_claim(
        claim_id=_unique_claim_id(f"claim_{date_tag}_pricing", used_ids),
        question="pricing",
        statement=pricing_statement,
        support_specs=pricing_specs,
        evidence_by_id=evidence_by_id,
        case=case,
        slot=slot,
        pricing_detail=pricing_detail,
        invalid_if=trace_invalidation,
        allow_confirm=False,
    )
    all_claims.append(pricing_claim)
    pricing_status: NodeStatus = pricing_claim.status
    pricing_claim_ids = [pricing_claim.claim_id]
    if pricing_status == "insufficient":
        pricing_missing_by_branch = {
            "priced_in": "缺少价格反应证据，无法判断价格已包含哪些预期",
            "not_priced_in": "缺少估值模型与经营假设，无法判断尚未计入哪些预期",
            "repricing_trigger": "缺少可验证的重新定价触发条件",
        }
    else:
        pricing_missing_by_branch = {
            "priced_in": "",
            "not_priced_in": "",
            "repricing_trigger": "",
        }

    def _pricing_substate(branch: str) -> QuestionState:
        missing_text = pricing_missing_by_branch[branch]
        return QuestionState(
            status=pricing_status,
            claims=list(pricing_claim_ids),
            missing=[missing_text] if missing_text else [],
        )

    q4_state = PricingQuestionState(
        status=pricing_status,
        priced_in=_pricing_substate("priced_in"),
        not_priced_in=_pricing_substate("not_priced_in"),
        repricing_trigger=_pricing_substate("repricing_trigger"),
    )

    # ---- Q5：失效条件与观察项 ----
    regime_claims: list[ClaimEnvelope] = []
    context_specs = [
        (source_id, "context")
        for source_id in sorted(evidence_by_id)
        if evidence_by_id[source_id].kind == "structured"
        and evidence_by_id[source_id].admission != "failed"
    ][:2]
    for index, text in enumerate(
        _str_list(_field(trace, "invalidation_conditions", [])), start=1
    ):
        regime_claims.append(
            _build_claim(
                claim_id=_unique_claim_id(f"claim_{date_tag}_regime_condition_{index}", used_ids),
                question="regime_break",
                statement=f"失效条件：{text}",
                support_specs=context_specs,
                evidence_by_id=evidence_by_id,
                case=case,
                slot=slot,
                invalid_if=trace_invalidation,
            )
        )
    for index, text in enumerate(
        _str_list(_field(trace, "observation_items", [])), start=1
    ):
        regime_claims.append(
            _build_claim(
                claim_id=_unique_claim_id(f"claim_{date_tag}_regime_observation_{index}", used_ids),
                question="regime_break",
                statement=f"观察项：{text}",
                support_specs=context_specs,
                evidence_by_id=evidence_by_id,
                case=case,
                slot=slot,
                invalid_if=trace_invalidation,
            )
        )
    all_claims.extend(regime_claims)
    if regime_claims:
        q5_status: NodeStatus = aggregate_status([claim.status for claim in regime_claims])
    else:
        q5_status = "insufficient"
    q5_missing: list[str] = []
    if not regime_claims:
        q5_missing.append("缺少可验证的破局条件与观察项，无法回答什么会打破平衡")
    elif q5_status == "insufficient":
        q5_missing.append("缺少可验证的破局条件证据，无法确认什么会打破平衡")
    q5_state = QuestionState(
        status=q5_status,
        claims=[claim.claim_id for claim in regime_claims],
        missing=q5_missing,
    )

    questions: dict[str, QuestionState | PricingQuestionState] = {
        "world_change": q1_state,
        "transmission": q2_state,
        "expectation": q3_state,
        "pricing": q4_state,
        "regime_break": q5_state,
    }

    conflicts = _derive_conflicts(
        trace,
        transmission_chain=chain,
        transmission_claims=transmission_claims,
        pricing_detail=pricing_detail,
    )

    # ---- 四块 section ----
    attribution_status: NodeStatus = aggregate_status(
        [q1_state.status, q2_state.status]
    )
    attribution_missing: list[str] = []
    for item in [*q1_state.missing, *q2_state.missing]:
        if item not in attribution_missing:
            attribution_missing.append(item)
    sections: dict[str, SectionState] = {
        "attribution": SectionState(
            status=attribution_status,
            questions=["world_change", "transmission"],
            claims=[claim.claim_id for claim in [*world_claims, *transmission_claims]],
            missing=attribution_missing,
        ),
        "expectation": SectionState(
            status=q3_state.status,
            questions=["expectation"],
            claims=[],
            missing=list(q3_state.missing),
        ),
        "pricing": SectionState(
            status=q4_state.status,
            questions=["pricing"],
            claims=list(pricing_claim_ids),
            missing=_question_missing(q4_state),
        ),
        "regime_break": SectionState(
            status=q5_state.status,
            questions=["regime_break"],
            claims=[claim.claim_id for claim in regime_claims],
            missing=list(q5_state.missing),
        ),
    }

    thesis = str(trace.attribution_summary or "").strip()
    if not thesis and primary_candidate is not None:
        thesis = str(_field(primary_candidate, "verdict", "") or "").strip()
    if not thesis and discovery.primary is not None:
        thesis = discovery.primary.summary.strip()
    if not thesis:
        thesis = f"{anchor_date.isoformat()} 收盘复盘：五问按证据投影，未确认事项如实写入缺口。"

    has_invalidator = bool(trace_invalidation) or any(claim.invalid_if for claim in all_claims)
    market_move = (
        snapshot.market_move.model_dump(mode="json")
        if snapshot.market_move is not None
        else None
    )
    judgment = JudgmentEnvelope(
        judgment_id=build_judgment_id(case),
        case_id=case.case_id,
        slot=slot.slot,
        as_of=as_of,
        data_cutoff=as_of,
        valid_for=ValidFor(target_date=target_date, horizon=case.horizon),
        thesis=thesis,
        claims=[claim.claim_id for claim in all_claims],
        counter_evidence=[],
        conflicts=conflicts,
        market_move=market_move,
        questions=questions,
        sections=sections,
        attribution_status=attribution_status,
        invalidation_conditions=trace_invalidation,
        invalidation_status="available" if has_invalidator else "no_valid_invalidator",
        verify_at=target_date,
    )
    return _Projection(
        anchor_date=anchor_date,
        target_date=target_date,
        case=case,
        slot=slot,
        judgment=judgment,
        claims=tuple(all_claims),
        evidence=tuple(evidence_list),
        pricing_detail=pricing_detail,
    )


def trace_to_judgment(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    report_date: str | None = None,
) -> tuple[JudgmentEnvelope, list[ClaimEnvelope], list[EvidenceEnvelope]]:
    """MarketTraceResult + 快照 → (JudgmentEnvelope, claims, evidence)。"""
    projection = _project(
        trace, snapshot, extra_sources=extra_sources, report_date=report_date
    )
    return (
        projection.judgment,
        list(projection.claims),
        list(projection.evidence),
    )


# ---------------- payload 辅助 ----------------


def _mapping_copy(value: object | None) -> dict[str, object] | None:
    if value is None:
        return None
    if isinstance(value, BaseModel):
        dumped = value.model_dump(mode="json")
        return copy.deepcopy(dumped) if isinstance(dumped, dict) else None
    if isinstance(value, Mapping):
        return copy.deepcopy({str(key): item for key, item in value.items()})
    return None


def _refutation_note(refutation: Mapping[str, object] | None) -> str:
    if refutation is None:
        return "本日未运行独立反证"
    coverage = refutation.get("coverage")
    admitted: object = None
    if isinstance(coverage, Mapping):
        admitted = coverage.get("admitted")
    elif coverage is not None:
        admitted = getattr(coverage, "admitted", None)
    if isinstance(admitted, int) and not isinstance(admitted, bool):
        return f"仅基于 {admitted} 条自有证据，未含搜索结果"
    return "已运行独立反证（仅使用自有证据，未含搜索结果）"


def _ledger_summary(ledger: object | None) -> dict[str, object]:
    if ledger is None:
        return {"entries": 0, "source_ids": []}
    entries = getattr(ledger, "entries", None)
    if entries is None and isinstance(ledger, Mapping):
        entries = ledger.get("entries")
    try:
        count = len(entries) if entries is not None else 0
    except TypeError:
        count = 0
    source_ids: list[str] = []
    to_source_records = getattr(ledger, "to_source_records", None)
    if callable(to_source_records):
        try:
            records = to_source_records()
        except Exception:  # pragma: no cover - 账本异常不阻断报告
            records = None
        if isinstance(records, Mapping):
            source_ids = [str(key) for key in records]
    return {"entries": count, "source_ids": source_ids}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _source_payload_item(envelope: EvidenceEnvelope) -> dict[str, object]:
    source_ref = envelope.source_ref
    url = (
        source_ref
        if source_ref and source_ref.startswith(("http://", "https://"))
        else None
    )
    return {
        "evidence_id": envelope.evidence_id,
        "kind": envelope.kind,
        "provider": envelope.source,
        "title": envelope.title,
        "url": url,
        "occurred_at": _iso(envelope.occurred_at),
        "published_at": _iso(envelope.published_at),
        "fetched_at": _iso(envelope.fetched_at),
        "admission": envelope.admission,
        "quality": envelope.source_quality,
    }


def _questions_view(
    judgment: JudgmentEnvelope,
    claims: Sequence[ClaimEnvelope],
    pricing_detail: PricingDetail,
) -> list[dict[str, object]]:
    claims_by_id = {claim.claim_id: claim for claim in claims}
    view: list[dict[str, object]] = []
    for key, title in FIVE_QUESTIONS:
        state = judgment.questions[key]
        claim_ids = _question_claim_ids(state)
        claim_entries: list[dict[str, object]] = []
        cited_sources: list[str] = []
        for claim_id in claim_ids:
            claim = claims_by_id.get(claim_id)
            if claim is None:
                continue
            claim_entries.append(
                {
                    "claim_id": claim.claim_id,
                    "statement": claim.statement,
                    "status": claim.status,
                }
            )
            for evidence_id in claim.evidence_ids:
                if evidence_id not in cited_sources:
                    cited_sources.append(evidence_id)
        item: dict[str, object] = {
            "key": key,
            "title": title,
            "status": state.status,
            "claims": claim_entries,
            "missing": _question_missing(state),
            "sources": cited_sources,
        }
        if key == "transmission":
            depth: TransmissionDepth | None = (
                state.transmission_depth if isinstance(state, QuestionState) else None
            )
            item["transmission_depth"] = (
                depth.model_dump(mode="json")
                if depth is not None
                else {"depth": "fact", "self_assessed": False, "chain": []}
            )
        if key == "pricing":
            item["pricing"] = {
                "priced_in": pricing_detail.priced_in,
                "not_priced_in": pricing_detail.not_priced_in,
                "repricing_trigger": pricing_detail.repricing_trigger,
            }
        view.append(item)
    return view


def _attribution_metadata(trace: MarketTraceResult) -> dict[str, object]:
    """顶层 attribution 权威结论元数据（详情/预览直接读取，不猜不编造）。"""
    primary_chain_id = trace.primary_chain_id or None
    alternative_chain_id = trace.alternative_chain_id or None
    primary_verdict = ""
    if primary_chain_id is not None:
        candidate = next(
            (item for item in trace.candidates if item.id == primary_chain_id), None
        )
        if candidate is not None and isinstance(candidate.verdict, str):
            primary_verdict = candidate.verdict
    return {
        "status": trace.attribution_status,
        "confidence": trace.confidence or "",
        "primary_chain_id": primary_chain_id,
        "alternative_chain_id": alternative_chain_id,
        "primary_verdict": primary_verdict,
    }


def build_five_questions_payload(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
    ledger: object | None = None,
    refutation: Mapping[str, object] | None = None,
    parent_judgment_ids: Sequence[str] = (),
    cross_period: Mapping[str, object] | None = None,
    report_date: str | None = None,
    stop_check: Mapping[str, object] | None = None,
    notification: str | None = None,
    shadow_audit: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """确定性生成 ``content.five_questions``（§1 统一数据结构契约）。"""
    projection = _project(
        trace, snapshot, extra_sources=extra_sources, report_date=report_date
    )
    judgment = projection.judgment
    claims = list(projection.claims)
    evidence = sorted(projection.evidence, key=lambda item: item.evidence_id)
    refutation_payload = _mapping_copy(refutation)
    return {
        "schema_version": "five_questions.v1",
        "date": projection.anchor_date.isoformat(),
        "judgment_id": judgment.judgment_id,
        "parent_judgment_ids": [str(item) for item in parent_judgment_ids],
        "judgment": judgment.model_dump(mode="json"),
        "claims": [claim.model_dump(mode="json") for claim in claims],
        "questions_view": _questions_view(judgment, claims, projection.pricing_detail),
        "conflicts": [item.model_dump(mode="json") for item in judgment.conflicts],
        "refutation": refutation_payload,
        "refutation_note": _refutation_note(refutation_payload),
        "sources": [_source_payload_item(item) for item in evidence],
        "evidence_ledger": _ledger_summary(ledger),
        "cross_period": _mapping_copy(cross_period),
        "stop_check": _mapping_copy(stop_check),
        "notification": notification if isinstance(notification, str) else None,
        "shadow_audit": _mapping_copy(shadow_audit),
        # 加性顶层权威结论元数据（旧键与顺序不变）
        "attribution": _attribution_metadata(trace),
    }


__all__ = [
    "FIVE_QUESTIONS",
    "build_five_questions_payload",
    "trace_to_judgment",
]
