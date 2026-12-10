"""V1-M2 市场洞见影子：把现有日链的一天冻结成可回放的 CN 市场世界状态。

一句话：**只读现有事实、只做投影，不新增第二套数据源**。

三条纪律：

1. **事实只来自 `state_daily`**。`market_insight_daily.payload` 是派生结论，
   只用于同截面对照（``compare_with_market_insight``），**绝不进证据集**——
   否则「两套结论一致」只是自证。
2. **可得时间要说实话**。`state_daily.computed_at` 是当日 18:25，晚于收盘与日链惯例
   16:00 截面。P0 的 F3 只看 ``observed_at``（结构化证据派生为收盘 15:00），**拦不住**
   「16:00 就知道 18:25 才算出来的行」这种自欺。因此本模块在进投影之前先做一道
   可得性闸门：``available_at = computed_at``，晚于 cutoff 就整条不投影，并留下缺口。
3. **状态只做规则归类**。试点两个状态（``cn_breadth_expansion`` / ``cn_delever_selloff``）
   的判据全部取自 `state_daily` 自身的档位与阈值（``params.breadth.high``），
   不预测方向；没命中就不产状态 claim，状态集合留空并写明原因，
   但**保留有证据支持的 Q1 行情事实**。

本模块不读库、不看时钟、不调 LLM：同一份冻结输入重复运行必须逐字段相同。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.domain.top_level.evidence_projection import ClaimDraft, DraftSupport
from aistock_agent.domain.top_level.expectation_source import OFFICIAL_PROOF_BLOCKER, unavailable_q3
from aistock_agent.domain.top_level.replay import (
    ReplayInputs,
    ReplayProvenance,
    ReplayResult,
    replay_frozen_case,
)
from aistock_agent.domain.top_level.world_state_view import (
    WORLD_MODEL_METHOD_VERSION,
    WorldStateView,
)
from aistock_agent.schemas.market_trace import SourceRecord
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    ClaimEnvelope,
    InvalidIf,
    PricingDetail,
    PricingQuestionState,
    QuestionKind,
    SlotEnvelope,
)

logger = structlog.get_logger()

_SHANGHAI = ZoneInfo("Asia/Shanghai")
#: 日链惯例的收盘后截面（16:00）。晚于此截面跑出来的版本，属事后重建，必须在溯源里写明。
CANONICAL_DAILY_CHAIN_CUTOFF = time(16, 0)
#: A 股收盘时刻：日频聚合事实的最早可获得时间。
MARKET_CLOSE = time(15, 0)

#: 试点状态 → 覆盖的现有 regime（对照用；不参与判据）。
PILOT_STATE_REGIMES: dict[str, frozenset[str]] = {
    "cn_breadth_expansion": frozenset({"euphoria", "mild_up"}),
    "cn_delever_selloff": frozenset({"selloff_delever"}),
}
PILOT_STATES: tuple[str, ...] = tuple(PILOT_STATE_REGIMES)

#: 缺口码 → 人可读缺口句。与 M1 的做法一致：机器码稳定，句子只在这里生成。
GAP_TEXT: dict[str, str] = {
    "sector_transmission_evidence": "缺少板块/行业传导证据，传导问不可判",
    "verifiable_break_conditions_missing": "缺少可验证的破局条件（需要前一交易日同口径状态行）",
    "pilot_state_not_matched": "有效事实未命中试点状态（cn_breadth_expansion / cn_delever_selloff）",
    "source_row_available_after_cutoff": "状态行的可核验可得时间晚于本次 cutoff，严格 PIT 下不可用",
    "pricing_reaction_source_unavailable": "价格反应所需的状态行在本次 cutoff 前不可读",
    "state_daily_rows_missing": "冻结输入缺 state_daily 行，无法产出任何事实 claim",
    "drivers_not_derived": "本批不推导主导因子（PRD 允许 drivers 为空）",
}


def _gap(code: str) -> str:
    return GAP_TEXT[code]


# ---------------- 事实与可得性 ----------------


def _dt(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _date(value: object) -> date | None:
    parsed = _dt(value)
    if parsed is not None:
        return parsed.date()
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None


def _float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _int(value: object) -> int | None:
    parsed = _float(value)
    return None if parsed is None or not parsed.is_integer() else int(parsed)


@dataclass(frozen=True)
class StateFacts:
    """`state_daily` 一行的最小可判读集合（多出来的字段留在 ``raw`` 里备审计）。"""

    trade_date: date
    spec_version: str
    computed_at: datetime
    traded_count: int | None
    up_ratio: float | None
    limit_up: int | None
    limit_down: int | None
    ew_ret: float | None
    buckets: Mapping[str, int | None]
    breadth_high: float | None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> StateFacts | None:
        """解析失败（缺日期/时间/档位）返回 None，由调用方写缺口而不是猜。"""
        trade_date = _date(payload.get("trade_date"))
        computed_at = _dt(payload.get("computed_at"))
        if trade_date is None or computed_at is None:
            logger.warning(
                "v1_m2_state_row_unparsable",
                trade_date=str(payload.get("trade_date")),
                computed_at=str(payload.get("computed_at")),
            )
            return None
        params = payload.get("params")
        breadth_high = None
        if isinstance(params, Mapping):
            breadth = params.get("breadth")
            if isinstance(breadth, Mapping):
                breadth_high = _float(breadth.get("high"))
        return cls(
            trade_date=trade_date,
            spec_version=str(payload.get("spec_version") or ""),
            computed_at=computed_at.astimezone(_SHANGHAI),
            traded_count=_int(payload.get("traded_count")),
            up_ratio=_float(payload.get("breadth_up_ratio")),
            limit_up=_int(payload.get("limit_up_count")),
            limit_down=_int(payload.get("limit_down_count")),
            ew_ret=_float(payload.get("ew_ret")),
            buckets={
                "breadth": _int(payload.get("bucket_breadth")),
                "margin": _int(payload.get("bucket_margin")),
                "vol": _int(payload.get("bucket_vol")),
                "limit": _int(payload.get("bucket_limit")),
                "momentum": _int(payload.get("bucket_momentum")),
                "dispersion": _int(payload.get("bucket_dispersion")),
            },
            breadth_high=breadth_high,
            raw=dict(payload),
        )


AvailabilityStatus = Literal["available", "after_cutoff"]


@dataclass(frozen=True)
class Availability:
    """三段时间分开记：计算时间、可核验的可得时间、导出时间。"""

    computed_at: datetime
    available_at: datetime
    exported_at: datetime
    cutoff: datetime
    status: AvailabilityStatus
    #: 名义截面晚于日链惯例 16:00 → 这一版属事后重建，必须在溯源里写明
    post_hoc_reconstruction: bool
    note: str

    @property
    def available_before_cutoff(self) -> bool:
        return self.status == "available"


def resolve_availability(
    facts: StateFacts, *, slot: SlotEnvelope, exported_at: datetime
) -> Availability:
    """可得性闸门：能证明的最早可得时间只有 ``computed_at``（没有更早的凭据）。"""
    available_at = facts.computed_at
    available = available_at <= slot.data_cutoff
    canonical = datetime.combine(facts.trade_date, CANONICAL_DAILY_CHAIN_CUTOFF, tzinfo=_SHANGHAI)
    post_hoc = slot.data_cutoff > canonical
    if available:
        note = (
            f"可得：{available_at.isoformat()} ≤ cutoff {slot.data_cutoff.isoformat()}；"
            + ("名义截面晚于日链惯例 16:00，属事后重建" if post_hoc else "与日链截面一致")
        )
    else:
        note = (
            f"不可得：状态行 {available_at.isoformat()} 才算出来，"
            f"晚于 cutoff {slot.data_cutoff.isoformat()}；严格 PIT 下该行不得使用"
        )
    return Availability(
        computed_at=facts.computed_at,
        available_at=available_at,
        exported_at=exported_at.astimezone(_SHANGHAI),
        cutoff=slot.data_cutoff,
        status="available" if available else "after_cutoff",
        post_hoc_reconstruction=post_hoc,
        note=note,
    )


# ---------------- 事实 → 证据 → claim ----------------


def state_evidence_id(trade_date: date) -> str:
    return f"ev_{trade_date:%Y%m%d}_STATE_{trade_date:%Y%m%d}"


def build_state_source(facts: StateFacts) -> SourceRecord:
    """`state_daily` 一行 → 一条 `market_fact` 来源。

    ``captured_at`` 用真实 ``computed_at``（18:25），不往前挪：它是审计时间，
    可得性由 ``Availability`` 单独判，不靠篡改 fetched_at 蒙混过关。
    """
    content = (
        f"trade_date={facts.trade_date.isoformat()}, spec_version={facts.spec_version}, "
        f"traded={facts.traded_count}, up_ratio={facts.up_ratio}, "
        f"limit_up={facts.limit_up}, limit_down={facts.limit_down}, ew_ret={facts.ew_ret}, "
        f"buckets={dict(facts.buckets)}, breadth_high={facts.breadth_high}"
    )
    return SourceRecord(
        source_id=f"STATE_{facts.trade_date:%Y%m%d}",
        kind="market_fact",
        provider="state_daily",
        title=f"{facts.trade_date.isoformat()} CN 市场状态行",
        content=content,
        url=None,
        occurred_at=datetime.combine(facts.trade_date, time(0, 0), tzinfo=_SHANGHAI),
        captured_at=facts.computed_at,
        source_level="market_data",
        origin="domestic",
        quality="high",
    )


@dataclass(frozen=True)
class StateHit:
    state_key: str
    statement: str
    reason: str


def match_pilot_states(facts: StateFacts) -> tuple[StateHit, ...]:
    """按 `state_daily` 自身档位判试点状态；阈值取 ``params.breadth.high``，不新开阈值。

    两个状态的判据都是**纯归类**，不含方向预测：

    - ``cn_breadth_expansion``：广度高位 + 杠杆不在低位 + 上涨占比 ≥ 广度高位阈值
    - ``cn_delever_selloff``：广度低位 + 杠杆低位
    """
    breadth = facts.buckets.get("breadth")
    margin = facts.buckets.get("margin")
    up_ratio = facts.up_ratio
    high = facts.breadth_high

    hits: list[StateHit] = []
    if (
        breadth == 2
        and margin in (1, 2)
        and up_ratio is not None
        and high is not None
        and up_ratio >= high
    ):
        hits.append(
            StateHit(
                state_key="cn_breadth_expansion",
                statement=(
                    f"状态归类：广度扩张（广度档位={breadth}、杠杆档位={margin}、"
                    f"上涨占比 {up_ratio:.4f} ≥ 阈值 {high}）"
                ),
                reason=(
                    f"广度档位 {breadth} 与杠杆档位 {margin} 同时满足 cn_breadth_expansion 判据，"
                    f"且上涨占比 {up_ratio:.4f} 不低于阈值 {high}"
                ),
            )
        )
    if breadth == 0 and margin == 0:
        hits.append(
            StateHit(
                state_key="cn_delever_selloff",
                statement=(
                    f"状态归类：去杠杆杀跌（广度档位={breadth}、杠杆档位={margin}、"
                    f"跌停 {facts.limit_down} 家、等权 {facts.ew_ret}）"
                ),
                reason=(
                    f"广度档位 {breadth} 与杠杆档位 {margin} 同时落在低位，"
                    "满足 cn_delever_selloff 的纯归类判据"
                ),
            )
        )
    return tuple(hits)


def _facts_statement(facts: StateFacts) -> str:
    return (
        f"{facts.trade_date.isoformat()} 全市场 {facts.traded_count} 只有成交，"
        f"上涨占比 {facts.up_ratio}，涨停 {facts.limit_up} 家、跌停 {facts.limit_down} 家，"
        f"等权 {facts.ew_ret}"
    )


def build_claims(facts: StateFacts, *, evidence_id: str) -> list[ClaimDraft]:
    """Q1 行情事实（必给）+ 试点状态（命中才给）+ Q4 价格反应。"""
    drafts: list[ClaimDraft] = [
        ClaimDraft(
            claim_id=f"claim_{facts.trade_date:%Y%m%d}_facts",
            question="world_change",
            statement=_facts_statement(facts),
            supports=(
                DraftSupport(
                    evidence_id=evidence_id,
                    relation="direct",
                    reason=(
                        f"状态行给出 traded={facts.traded_count}、up_ratio={facts.up_ratio}、"
                        f"limit_up={facts.limit_up}、limit_down={facts.limit_down}、ew_ret={facts.ew_ret}"
                    ),
                ),
            ),
            invalid_if=(
                InvalidIf(
                    condition="状态行被上游重算且关键数字与本版不一致",
                    window="1 个交易日",
                    verify_at=facts.trade_date + timedelta(days=1),
                ),
            ),
        )
    ]
    for hit in match_pilot_states(facts):
        drafts.append(
            ClaimDraft(
                claim_id=f"claim_{facts.trade_date:%Y%m%d}_state_{hit.state_key}",
                question="world_change",
                statement=hit.statement,
                supports=(
                    DraftSupport(evidence_id=evidence_id, relation="direct", reason=hit.reason),
                ),
                invalid_if=(
                    InvalidIf(
                        condition=f"{hit.state_key} 的档位判据在下一交易日不再成立",
                        window="1 个交易日",
                        verify_at=facts.trade_date + timedelta(days=1),
                    ),
                ),
            )
        )
    drafts.append(
        ClaimDraft(
            claim_id=f"claim_{facts.trade_date:%Y%m%d}_pricing_reaction",
            question="pricing",
            statement=(
                f"价格反应：等权 {facts.ew_ret}，上涨占比 {facts.up_ratio}，"
                f"涨停 {facts.limit_up} 家、跌停 {facts.limit_down} 家"
            ),
            supports=(
                DraftSupport(
                    evidence_id=evidence_id,
                    relation="direct",
                    reason=(
                        f"当日等权收益 {facts.ew_ret} 与上涨占比 {facts.up_ratio} 直接给出价格反应"
                    ),
                ),
            ),
            pricing_detail=PricingDetail(
                market_reaction=(
                    f"全市场等权 {facts.ew_ret}、上涨占比 {facts.up_ratio}、"
                    f"涨停 {facts.limit_up} / 跌停 {facts.limit_down}"
                ),
                implied_conditions=[],
                assumptions=[],
                unrecognizable_reason="V1 无估值模型与经营假设，定价隐含条件不可识别",
            ),
            invalid_if=(
                InvalidIf(
                    condition="同一交易日的等权收益或上涨占比被更正",
                    window="1 个交易日",
                    verify_at=facts.trade_date + timedelta(days=1),
                ),
            ),
        )
    )
    return drafts


# ---------------- 投影 ----------------


@dataclass(frozen=True)
class ShadowRun:
    """一次影子回放的完整产物（快照 + 世界状态 + 可得性判读）。"""

    replay: ReplayResult
    world_state: WorldStateView | None
    availability: Availability | None
    state_keys: tuple[str, ...]
    claims: tuple[ClaimEnvelope, ...]
    gaps: Mapping[str, tuple[str, ...]]
    provenance_note: str
    trade_date: date | None = None


def _state_claim_ids(trade_date: date, state_keys: Sequence[str]) -> list[str]:
    return [f"claim_{trade_date:%Y%m%d}_state_{key}" for key in state_keys]


def run_shadow(
    state_raw: Mapping[str, Any],
    *,
    case: CaseEnvelope,
    slot: SlotEnvelope,
    exported_at: datetime,
    parent_judgment_id: str | None = None,
    method_version: str = WORLD_MODEL_METHOD_VERSION,
    change_summary: str = "首版",
) -> ShadowRun:
    """跑一次影子回放。缺事实或缺可得性时，Q1 只留缺口、不编 claim。"""
    gaps: dict[QuestionKind, list[str]] = {}

    # Q2 / Q5：本批没有可判读的证据，固定写缺口（不许留空）
    gaps["transmission"] = [_gap("sector_transmission_evidence")]
    gaps["regime_break"] = [_gap("verifiable_break_conditions_missing")]

    # Q3：复用 M1 的零证据路径（本批不调 PIT），并把根因一起说出来
    q3 = unavailable_q3(
        reason="expectation_ledger_not_consulted", extra_blockers=(OFFICIAL_PROOF_BLOCKER,)
    )
    gaps["expectation"] = list(q3.missing)

    facts = StateFacts.from_payload(state_raw)
    if facts is None:
        gaps["world_change"] = [_gap("state_daily_rows_missing")]
        gaps["pricing"] = [_gap("pricing_reaction_source_unavailable")]
        availability = None
        drafts: list[ClaimDraft] = []
        state_keys: tuple[str, ...] = ()
        note = "冻结输入缺 state_daily 行：Q1 只写缺口"
    else:
        availability = resolve_availability(facts, slot=slot, exported_at=exported_at)
        if not availability.available_before_cutoff:
            # 严格 PIT：该行在 cutoff 前不可读，整条不投影
            gaps["world_change"] = [
                f"{_gap('source_row_available_after_cutoff')}"
                f"（状态行 {availability.available_at:%Y-%m-%d %H:%M:%S} 才算出来，"
                f"cutoff {availability.cutoff:%Y-%m-%d %H:%M}）"
            ]
            gaps["pricing"] = [_gap("pricing_reaction_source_unavailable")]
            drafts = []
            state_keys = ()
            note = availability.note
        else:
            drafts = build_claims(facts, evidence_id=state_evidence_id(facts.trade_date))
            state_keys = tuple(hit.state_key for hit in match_pilot_states(facts))
            if not state_keys:
                # 未命中试点状态：状态集合留空并记原因；Q1 行情事实仍在
                gaps["world_change"] = [_gap("pilot_state_not_matched")]
            note = availability.note

    provenance = ReplayProvenance(
        fixture_group=f"v1_m2/{case.anchor_date.isoformat()}",
        fixture_kind="real",
        source_note=note,
    )

    sources = {}
    if facts is not None and availability is not None and availability.available_before_cutoff:
        record = build_state_source(facts)
        sources = {record.source_id: record}

    replay = replay_frozen_case(
        ReplayInputs(
            case=case,
            slot=slot,
            sources=sources,
            drafts=drafts,
            gaps={key: tuple(value) for key, value in gaps.items()},
            thesis=(
                "市场洞见影子：只做投影不做预测；Q2/Q3/Q5 缺证据时写缺口，"
                "Q4 的价格反应与隐含条件分开表达。"
            ),
            provenance=provenance,
            counter_evidence=(),
            parent_judgment_id=parent_judgment_id,
            method_version=method_version,
            implied_conditions_missing=("valuation_model_and_assumptions",),
            change_summary=change_summary,
            # 零 claim 的路径（严格 PIT / 缺状态行）推不出 verify_at，这里显式给
            verify_at=(facts.trade_date if facts is not None else case.anchor_date)
            + timedelta(days=1),
        )
    )

    claims = tuple(replay.snapshot.claims)
    world_state: WorldStateView | None = None
    if replay.world_state_view is not None:
        view = replay.world_state_view
        # state_claim_ids 只装「状态归类」claim：未命中试点状态时必须是空集合，
        # 行情事实 claim 仍留在 judgment 里（可被审计，但不冒充状态）。
        world_state = WorldStateView.model_validate(
            {
                **view.model_dump(),
                "state_claim_ids": (
                    _state_claim_ids(facts.trade_date, state_keys)
                    if facts is not None
                    else []
                ),
            }
        )

    return ShadowRun(
        replay=replay,
        world_state=world_state,
        availability=availability,
        state_keys=state_keys,
        claims=claims,
        gaps={key: tuple(value) for key, value in gaps.items()},
        provenance_note=note,
        trade_date=facts.trade_date if facts is not None else None,
    )


# ---------------- 与现有市场洞见逐问对照 ----------------


@dataclass(frozen=True)
class QuestionComparison:
    question: str
    shadow_status: str
    shadow_claims: tuple[str, ...]
    shadow_missing: tuple[str, ...]
    existing: str
    consistency: Literal["consistent", "partial", "shadow_stricter", "not_comparable"]
    note: str


@dataclass(frozen=True)
class ComparisonReport:
    trade_date: date
    shadow_regime: tuple[str, ...]
    existing_regime: str
    rows: tuple[QuestionComparison, ...]
    missing_fields: tuple[str, ...] = ()

    def to_rows(self) -> list[dict[str, object]]:
        return [
            {
                "question": row.question,
                "shadow_status": row.shadow_status,
                "shadow_claims": list(row.shadow_claims),
                "shadow_missing": list(row.shadow_missing),
                "existing": row.existing,
                "consistency": row.consistency,
                "note": row.note,
            }
            for row in self.rows
        ]


def _payload_regime(payload: Mapping[str, Any]) -> str:
    regime = payload.get("regime")
    if isinstance(regime, Mapping):
        return str(regime.get("id") or "unknown")
    return "unknown"


def _payload_position(payload: Mapping[str, Any]) -> str:
    position = payload.get("position")
    if isinstance(position, Mapping):
        return str(position.get("summary") or "")
    return ""


def _payload_baseline(payload: Mapping[str, Any]) -> str:
    baseline = payload.get("baseline")
    if not isinstance(baseline, list) or not baseline:
        return "现有洞察无可用基线"
    first = baseline[0] if isinstance(baseline[0], Mapping) else {}
    return (
        f"基线 {first.get('cell')}：P(涨)={first.get('prob_up')}，n_eff={first.get('n_eff')}"
    )


def compare_with_market_insight(
    run: ShadowRun, payload: Mapping[str, Any]
) -> ComparisonReport:
    """逐问对照。``payload`` 只读不引用——它不参与上面的任何证据与判定。"""
    snapshot = run.replay.snapshot
    facts_date = run.trade_date or snapshot.verify_at
    existing_regime = _payload_regime(payload)

    def status_of(question: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        state = snapshot.questions[question]
        if isinstance(state, PricingQuestionState):
            missing = [*state.market_reaction.missing, *state.implied_conditions.missing]
            claims = tuple(state.market_reaction.claims)
        else:
            missing = list(state.missing)
            claims = tuple(state.claims)
        return state.status, claims, tuple(missing)

    rows: list[QuestionComparison] = []

    q1_status, q1_claims, q1_missing = status_of("world_change")
    shadow_state = run.state_keys[0] if run.state_keys else ""
    available = run.availability is not None and run.availability.available_before_cutoff
    if not available:
        q1_consistency: str = "shadow_stricter"
        q1_note = "严格 PIT：状态行在 cutoff 前不可读，影子不出 Q1 claim"
    elif shadow_state:
        q1_consistency = (
            "consistent" if existing_regime in PILOT_STATE_REGIMES[shadow_state] else "partial"
        )
        q1_note = (
            f"影子状态 {shadow_state} ↔ 现有 regime {existing_regime}；"
            "判据同源于 state_daily 档位，但影子不含 shift（需前一交易日状态行）"
        )
    else:
        q1_consistency = "consistent"
        q1_note = "影子未命中试点状态，只保留行情事实；现有 regime 不在试点集合内"
    rows.append(
        QuestionComparison(
            question="Q1 世界发生什么",
            shadow_status=q1_status,
            shadow_claims=q1_claims,
            shadow_missing=q1_missing,
            existing=f"regime={existing_regime}（{payload.get('phenomenon') or ''}）",
            consistency=q1_consistency,  # type: ignore[arg-type]
            note=q1_note,
        )
    )

    q2_status, q2_claims, q2_missing = status_of("transmission")
    rows.append(
        QuestionComparison(
            question="Q2 如何传导",
            shadow_status=q2_status,
            shadow_claims=q2_claims,
            shadow_missing=q2_missing,
            existing="现有洞察没有传导段",
            consistency="consistent",
            note="两边都不做板块/行业传导；影子把缺口写成机器可读",
        )
    )

    q3_status, q3_claims, q3_missing = status_of("expectation")
    rows.append(
        QuestionComparison(
            question="Q3 预期差",
            shadow_status=q3_status,
            shadow_claims=q3_claims,
            shadow_missing=q3_missing,
            existing="现有洞察没有预期段",
            consistency="consistent",
            note="复用 M1：零宏观证据 + 官方首发来源未接入",
        )
    )

    q4_status, q4_claims, q4_missing = status_of("pricing")
    rows.append(
        QuestionComparison(
            question="Q4 价格反应 / 隐含条件",
            shadow_status=q4_status,
            shadow_claims=q4_claims,
            shadow_missing=q4_missing,
            existing=f"{_payload_position(payload)}；{_payload_baseline(payload)}",
            consistency="partial",
            note=(
                "反应侧同源一致；现有 baseline 是历史条件分布，影子本批无 pricing basis 映射，"
                "隐含条件按 V1 规则不可识别"
            ),
        )
    )

    q5_status, q5_claims, q5_missing = status_of("regime_break")
    rows.append(
        QuestionComparison(
            question="Q5 局面是否破",
            shadow_status=q5_status,
            shadow_claims=q5_claims,
            shadow_missing=q5_missing,
            existing=str(payload.get("invalidation") or ""),
            consistency="shadow_stricter",
            note=(
                "现有 invalidation 有具体阈值（可事后判命中），但「局面是否已被打破」"
                "需要前一交易日同口径状态行做对照，单日输入判不了"
            ),
        )
    )

    missing_fields = (
        "state_daily.available_at（现只有 computed_at）",
        "板块/行业传导证据（Q2）",
        "前一交易日同口径状态行（Q5）",
        "pricing basis 契约（Q4 的历史条件分布如何成为 assumption）",
        "drivers 推导（本批显式留空）",
    )
    return ComparisonReport(
        trade_date=facts_date,
        shadow_regime=run.state_keys,
        existing_regime=existing_regime,
        rows=tuple(rows),
        missing_fields=missing_fields,
    )
