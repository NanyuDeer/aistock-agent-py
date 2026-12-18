"""S13/F2：把冻结行情来源与候选证据投影成 P0 的 Evidence / Claim 信封。

三条纪律（来自 S13 F2 验收与 PRD §4.4、§6.3）：

1. **只投影，不发明**。证据的业务时间原样搬运（``occurred_at`` / ``published_at`` /
   ``captured_at``），缺失就是缺失；抓取时间绝不冒充首次公开时间。
2. **准入只有一份实现**。逐条证据的准入调用 ``derive.check_evidence_admission``，
   本模块只补两条投影上限（``_projection_cap``），不复制时间比较逻辑。
3. **状态由证据推**。claim 状态调用 ``derive.derive_claim_status``；本模块只保证
   喂给它的是「通过准入的支持」——``partial`` 证据一律进不了 confirmed，
   ``confirmed`` 的全部支持证据都是 ``ok``（V16）。

本模块不读库、不看时钟、不调 LLM：同一份冻结来源重复投影必须逐字段相同。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from aistock_agent.domain.top_level.derive import (
    check_evidence_admission,
    derive_claim_status,
)
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.schemas.top_level_contract import (
    ClaimEnvelope,
    EvidenceAdmission,
    EvidenceEnvelope,
    EvidenceSupport,
    InvalidIf,
    NodeStatus,
    PricingDetail,
    QuestionKind,
    SlotEnvelope,
    SlotPurpose,
    SupportRelation,
)

_SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
# A 股收盘时刻：日频聚合事实的最早可获得时间下界。
_A_SHARE_CLOSE = time(15, 0)

# 投影来源的默认署名（写进 ClaimEnvelope.produced_by）。
DEFAULT_PRODUCER = "market_insight@s13_f2"

# 准入强弱序：用于取「自身准入」与「投影上限」中更严的一个。
_ADMISSION_RANK: dict[str, int] = {"ok": 0, "partial": 1, "failed": 2}


def market_close_at(trade_date: date) -> datetime:
    """交易日收盘时刻（Asia/Shanghai 15:00）。"""
    return datetime.combine(trade_date, _A_SHARE_CLOSE, tzinfo=_SHANGHAI_TZ)


def _local_date(value: datetime) -> date:
    """转成上海时区的日历日（A 股按本地日切分）。"""
    return value.astimezone(_SHANGHAI_TZ).date()


def _weaken(left: EvidenceAdmission, right: EvidenceAdmission) -> EvidenceAdmission:
    """取更严的准入状态。"""
    return left if _ADMISSION_RANK[left] >= _ADMISSION_RANK[right] else right


@dataclass(frozen=True)
class EvidenceExclusion:
    """被投影排除的证据：id 与人类可读原因（原因同时进审计与测试断言）。"""

    evidence_id: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class EvidenceProjection:
    """一次投影的产物：可用证据 + 被排除证据。"""

    by_id: dict[str, EvidenceEnvelope] = field(default_factory=dict)
    exclusions: tuple[EvidenceExclusion, ...] = ()

    def admission_of(self, evidence_id: str) -> EvidenceAdmission | None:
        envelope = self.by_id.get(evidence_id)
        return None if envelope is None else envelope.admission


def project_evidence_id(trade_date: date, source_id: str) -> str:
    """证据 id = 交易日 + 快照 source_id。

    快照 source_id（``BREADTH_ALL`` / ``INDEX_000300_SH`` / ``EVENT_*``）在同一天内
    唯一，但跨日复用，故必须带交易日才是不重复的 evidence_id。
    """
    return f"ev_{trade_date:%Y%m%d}_{source_id}"


def _source_evidence(
    source_id: str,
    record: SourceRecord,
    trade_date: date,
) -> EvidenceEnvelope:
    """SourceRecord → EvidenceEnvelope（时间字段原样搬运，不改语义）。

    时间口径：
    - ``fetched_at`` = 来源的 ``captured_at``（系统抓取时刻，只作审计）；
    - ``published_at`` = 来源的 ``published_at``，事件类当前普遍为空；
    - ``observed_at`` = 日频事实所属交易日的收盘时刻。**不能用** ``occurred_at``：
      market_fact 的 ``occurred_at`` 是交易日 UTC 零点（= 上海 08:00），拿它当
      观察时刻会把盘后聚合数据说成开盘前已知。
    """
    observed_at: datetime | None = None
    if record.kind == "market_fact":
        anchor = record.occurred_at if record.occurred_at is not None else None
        observed_at = market_close_at(_local_date(anchor) if anchor else trade_date)
    return EvidenceEnvelope(
        evidence_id=project_evidence_id(trade_date, source_id),
        kind="structured" if record.kind == "market_fact" else "news",
        source=record.provider,
        source_ref=record.url or f"{record.provider}:{source_id}",
        title=record.title,
        content=record.content,
        occurred_at=record.occurred_at,
        published_at=record.published_at,
        observed_at=observed_at,
        fetched_at=record.captured_at,
        # SourceRecord 没有准入字段，投影从 ok 起算，再由时间闸门与投影上限逐级收严。
        admission="ok",
        source_quality=record.quality,
    )


def _projection_cap(
    source_id: str,
    record: SourceRecord,
    trade_date: date,
) -> tuple[EvidenceAdmission, list[str]]:
    """投影层的两条准入上限（时间闸门之外的「证明不了」情形）。

    1. 跨日事实：``occurred_at`` 不在本交易日 → 无法证明本市场在窗口内已知其完整
       口径（境外指数、隔夜数据、T-1 资金流都属此类）→ 上限 ``partial``；
    2. 事件证据缺业务时间：既无 ``published_at`` 也无 ``occurred_at`` → 上限
       ``partial``（``check_evidence_admission`` 已给 partial，这里只补原因）。
    """
    reasons: list[str] = []
    cap: EvidenceAdmission = "ok"
    if record.kind == "market_fact" and record.occurred_at is not None:
        if _local_date(record.occurred_at) != trade_date:
            cap = "partial"
            reasons.append(
                f"{source_id} 所属交易日 {_local_date(record.occurred_at)} 与本次交易日 "
                f"{trade_date} 不同，跨日事实只能作上下文"
            )
    if record.kind == "event_evidence" and record.published_at is None:
        if record.occurred_at is None:
            reasons.append(f"{source_id} 既无发布时间也无发生时间")
        else:
            reasons.append(f"{source_id} 缺首次公开时间（published_at），业务时间只有 {record.occurred_at.isoformat()}")
    return cap, reasons


def project_evidence(
    sources: Mapping[str, SourceRecord],
    *,
    trade_date: date,
    slot: SlotEnvelope,
) -> EvidenceProjection:
    """冻结来源 → 可用证据投影。

    ``admission=failed`` 的证据**不进** ``by_id``，只留在 ``exclusions``：准入失败的
    证据不得进入任何 claim 的 ``evidence_support``（V16），留在投影里只会诱导引用。
    """
    by_id: dict[str, EvidenceEnvelope] = {}
    exclusions: list[EvidenceExclusion] = []
    for source_id in sorted(sources):
        record = sources[source_id]
        envelope = _source_evidence(source_id, record, trade_date)
        gate, gate_reasons = check_evidence_admission(envelope, slot)
        cap, cap_reasons = _projection_cap(source_id, record, trade_date)
        admission = _weaken(gate, cap)
        reasons = [*gate_reasons, *cap_reasons]
        if admission == "failed":
            exclusions.append(EvidenceExclusion(envelope.evidence_id, tuple(reasons)))
            continue
        by_id[envelope.evidence_id] = envelope.model_copy(update={"admission": admission})
    return EvidenceProjection(by_id=by_id, exclusions=tuple(exclusions))


# ---- claim 投影 ----


@dataclass(frozen=True)
class DraftSupport:
    """候选支持关系（研究层的产物）；状态与准入由投影计算，不由草稿声明。"""

    evidence_id: str
    relation: SupportRelation
    reason: str = ""


@dataclass(frozen=True)
class ClaimDraft:
    """一条候选判断：只说「断言什么、靠哪些证据」，不说状态。"""

    claim_id: str
    question: QuestionKind
    statement: str
    supports: tuple[DraftSupport, ...] = ()
    assumptions: tuple[str, ...] = ()
    alternative_explanations: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()
    pricing_detail: PricingDetail | None = None
    invalid_if: tuple[InvalidIf, ...] = ()


@dataclass(frozen=True)
class ClaimProjection:
    """claim + 本次投影中被丢掉的引用（不静默）。"""

    claim: ClaimEnvelope
    dropped: tuple[EvidenceExclusion, ...] = ()


def assert_drafts_consistent(drafts: Sequence[ClaimDraft]) -> None:
    """A4 的两条去重：同一 claim id 不得重复、同一问不得出现同义重复断言。"""
    seen_ids: set[str] = set()
    seen_statements: set[tuple[str, str]] = set()
    for draft in drafts:
        if draft.claim_id in seen_ids:
            raise ValueError(f"A4：claim_id 重复：{draft.claim_id}")
        seen_ids.add(draft.claim_id)
        key = (draft.question, "".join(draft.statement.split()))
        if key in seen_statements:
            raise ValueError(f"A4：同一问下出现重复断言：{draft.statement}")
        seen_statements.add(key)


def project_claim(
    draft: ClaimDraft,
    *,
    case_id: str,
    slot: SlotEnvelope,
    evidence: Mapping[str, EvidenceEnvelope],
    produced_by: str = DEFAULT_PRODUCER,
) -> ClaimProjection:
    """候选判断 → ClaimEnvelope。

    状态规则（唯一实现仍是 ``derive_claim_status``）：

    - 没有任何可引用证据 → ``insufficient``；
    - 只用 ``admission=ok`` 的支持推状态；推成 ``confirmed`` 但仍有非 ok 支持被引用时
      降为 ``hypothesis``（V16：confirmed 的全部证据必须 ok）；
    - 有支持但推不到 confirmed → ``hypothesis``。

    pricing 必须带 ``pricing_detail``：价格反应与隐含条件分开表达是 F3 的硬要求，
    缺了就不该产出 pricing claim。
    """
    kept: list[EvidenceSupport] = []
    dropped: list[EvidenceExclusion] = []
    for support in draft.supports:
        envelope = evidence.get(support.evidence_id)
        if envelope is None:
            dropped.append(
                EvidenceExclusion(support.evidence_id, ("未在本次投影的可用证据中（准入失败或不存在）",))
            )
            continue
        kept.append(
            EvidenceSupport(
                evidence_id=support.evidence_id,
                relation=support.relation,
                reason=support.reason,
            )
        )

    ok_ids = {
        support.evidence_id
        for support in kept
        if evidence[support.evidence_id].admission == "ok"
    }
    ok_supports = [support for support in kept if support.evidence_id in ok_ids]
    status: NodeStatus = derive_claim_status(
        supports=ok_supports,
        admitted_ids=ok_ids,
        unknowns=list(draft.unknowns),
        alternatives=list(draft.alternative_explanations),
    )
    if status == "confirmed" and len(ok_supports) != len(kept):
        status = "hypothesis"
    elif status == "insufficient" and kept:
        status = "hypothesis"

    if draft.question == "pricing":
        detail = draft.pricing_detail
        if detail is None or not (
            detail.priced_in.strip()
            and detail.not_priced_in.strip()
            and detail.repricing_trigger.strip()
        ):
            raise ValueError(
                f"F3：pricing claim {draft.claim_id} 必须带 pricing_detail 的三句"
                "（priced_in / not_priced_in / repricing_trigger），三者均不得为空"
            )

    claim = ClaimEnvelope(
        claim_id=draft.claim_id,
        case_id=case_id,
        slot=slot.slot,
        question=draft.question,
        statement=draft.statement,
        evidence_ids=[support.evidence_id for support in kept],
        evidence_support=kept,
        assumptions=list(draft.assumptions),
        alternative_explanations=list(draft.alternative_explanations),
        unknowns=list(draft.unknowns),
        pricing_detail=draft.pricing_detail,
        invalid_if=list(draft.invalid_if),
        invalidation_status="available" if draft.invalid_if else "no_valid_invalidator",
        status=status,
        produced_by=produced_by,
    )
    return ClaimProjection(claim=claim, dropped=tuple(dropped))


def project_claims(
    drafts: Sequence[ClaimDraft],
    *,
    case_id: str,
    slot: SlotEnvelope,
    evidence: Mapping[str, EvidenceEnvelope],
    produced_by: str = DEFAULT_PRODUCER,
) -> tuple[list[ClaimEnvelope], tuple[EvidenceExclusion, ...]]:
    """批量投影；返回 (claims, 全部被丢掉的引用)。"""
    assert_drafts_consistent(drafts)
    claims: list[ClaimEnvelope] = []
    dropped: list[EvidenceExclusion] = []
    for draft in drafts:
        projection = project_claim(
            draft,
            case_id=case_id,
            slot=slot,
            evidence=evidence,
            produced_by=produced_by,
        )
        claims.append(projection.claim)
        dropped.extend(projection.dropped)
    return claims, tuple(dropped)


def slots_with_purpose(slot: SlotEnvelope, purpose: SlotPurpose) -> SlotEnvelope:
    """复制 slot 并改 purpose（仅用于对照「同一批证据在另一种用途下的准入」）。

    只改 ``purpose`` / ``market_window_end`` 两个字段，其余时间截面不动；
    走 ``model_validate`` 而不是 ``model_copy``，好让 V2（窗口与用途的绑定）继续生效。
    """
    payload = slot.model_dump()
    payload["purpose"] = purpose
    payload["market_window_end"] = None if purpose == "position_timing" else slot.market_window_end
    return SlotEnvelope.model_validate(payload)
