"""V1-M2 市场洞见影子：把现有日链的一天冻结成可回放的 CN 市场世界状态。

一句话：**只读现有事实、只做投影，不新增第二套数据源**。

四条纪律：

1. **事实只来自 `state_daily`**。`market_insight_daily.payload` 是派生结论，
   只用于同截面对照（``compare_with_market_insight``），**绝不进证据集**——
   否则「两套结论一致」只是自证。
2. **严格准入 ≠ 事后重建**。`computed_at` 只能做**否定证据**（比 cutoff 晚 → 明确不可用）；
   要判「严格可用」必须拿出「该行这个版本在 cutoff 前可读」的证据（``readability_proof``）。
   拿不出就只能按事后重建跑，并在缺口里说明。F3 的时间闸门只看 ``observed_at``
   （结构化证据派生为收盘 15:00），**拦不住**「16:00 就知道 18:25 才算出来的行」，
   所以这一层必须在影子自己做。
3. **状态只做规则归类**。试点两个状态的判据全部取自 `state_daily` 自身档位与阈值
   （``params.breadth.high``），不预测方向；没命中就不产状态 claim，状态集合留空并写明原因，
   但**保留有证据支持的 Q1 行情事实**。
4. **产物身份要能区分截面与模式**。同一交易日、不同 cutoff 或不同准入模式必须得到不同
   ``artifact_id``，且可重复生成；``admitted`` 只有严格准入才为真，供下游（节奏）筛。

本模块不读库、不看时钟、不调 LLM：同一份冻结输入重复运行必须逐字段相同。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any, Literal
from zoneinfo import ZoneInfo

import structlog

from aistock_agent.domain.top_level.evidence_projection import ClaimDraft, DraftSupport
from aistock_agent.domain.top_level.expectation_source import OFFICIAL_PROOF_BLOCKER, unavailable_q3
from aistock_agent.domain.top_level.judgment_projection import build_judgment_id
from aistock_agent.domain.top_level.replay import (
    ReplayInputs,
    ReplayKind,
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
#: 日链惯例的收盘后截面（16:00）。晚于此截面跑出来的版本，属事后重建。
CANONICAL_DAILY_CHAIN_CUTOFF = time(16, 0)

#: 试点状态 → 覆盖的现有 regime（对照用；不参与判据）。
PILOT_STATE_REGIMES: dict[str, frozenset[str]] = {
    "cn_breadth_expansion": frozenset({"euphoria", "mild_up"}),
    "cn_delever_selloff": frozenset({"selloff_delever"}),
}
PILOT_STATES: tuple[str, ...] = tuple(PILOT_STATE_REGIMES)

PitMode = Literal["strict", "reconstructed_post_hoc", "blocked"]

#: 缺口码 → 人可读缺口句。机器码稳定，句子只在这里生成（与 M1 同一做法）。
GAP_TEXT: dict[str, str] = {
    "sector_transmission_evidence": "缺少板块/行业传导证据，传导问不可判",
    "verifiable_break_conditions_missing": "缺少可验证的破局条件（需要前一交易日同口径状态行）",
    "pilot_state_not_matched": "有效事实未命中试点状态（cn_breadth_expansion / cn_delever_selloff）",
    "source_row_computed_after_cutoff": "状态行的算出时间晚于本次 cutoff，严格 PIT 下不可用",
    "readability_proof_missing": "缺少「该行版本在 cutoff 前可读」的证据，本次回放按事后重建处理",
    "pricing_reaction_source_unavailable": "价格反应所需的状态行在本次 cutoff 前不可读",
    "state_daily_rows_missing": "冻结输入缺 state_daily 行，无法产出任何事实 claim",
    "state_metrics_missing": "状态行的关键行情指标全部缺失，无法产出行情事实 claim",
    "pricing_metrics_missing": "状态行的价格反应指标全部缺失，无法产出价格反应 claim",
    "drivers_not_derived": "本批不推导主导因子（PRD 允许 drivers 为空）",
}


def _gap(code: str) -> str:
    return GAP_TEXT[code]


def row_version(facts: StateFacts) -> str:
    """**行版本**：具体到「这一行是哪次算出来的」，与「日期 + 规则版本」分开。

    `state_daily:D@spec_version` 只说明「哪天的哪套规则」，重算一次同一个 key 会指到
    不同数值；可读证明必须绑在行版本上，否则旧证明能「背书」新算出来的行。
    """
    return (
        f"state_daily_row:{facts.trade_date.isoformat()}@{facts.spec_version}"
        f"#{facts.computed_at.isoformat()}"
    )


def artifact_id_for(
    trade_date: date,
    *,
    mode: PitMode,
    cutoff: datetime,
    method_version: str,
    row_version_id: str | None = None,
) -> str:
    """可区分、可重复生成的产物身份。

    精度要求（2026-12-10 裁决）：**拿到微秒**。

    - 精确 cutoff：``%Y%m%dT%H%M%S.%f%z``，同一分钟内的两个截面不撞；
    - 完整行版本：``row_version = state_daily_row:D@spec#computed_at``，
      其 date 在 id 前缀、spec 在尾部、computed_at 在 ``_rv`` 段——
      三者合起来等于完整 row_version，且同一秒内不同微秒的行版本也能区分。

    只取「秒级」会让同一天重算两次（如 15:55:00.1 与 15:55:00.9）撞成同一身份，
    冻结产物就再也分不清是哪一版了。
    """
    local = cutoff.astimezone(_SHANGHAI)
    parts = [f"m2_{trade_date:%Y%m%d}_{method_version}_{mode}", f"cut{local:%Y%m%dT%H%M%S.%f%z}"]
    if row_version_id:
        parsed = _dt(row_version_id.rsplit("#", 1)[-1])
        spec = row_version_id.rsplit("@", 1)[-1].split("#", 1)[0] if "@" in row_version_id else ""
        if parsed is not None:
            parts.append(f"rv{parsed.astimezone(_SHANGHAI):%Y%m%dT%H%M%S.%f%z}")
            if spec:
                parts.append(spec)
        else:  # pragma: no cover - 兜底：行版本字符串不可解析时至少保留一个可辨识段
            parts.append("rv-")
    return "_".join(parts)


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
        """解析失败（缺日期/时间）返回 None，由调用方写缺口而不是猜。"""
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


@dataclass(frozen=True)
class ReadabilityProof:
    """「某个**具体行版本**在何时可读」的证据。

    只给时间戳不够：重算后数值会变，旧时间戳会变成对新行的假背书。
    因此证明必须带 ``row_version``，且要求 ``computed_at ≤ readable_at ≤ cutoff``。
    """

    row_version_id: str
    readable_at: datetime
    source: str = ""


@dataclass(frozen=True)
class Availability:
    """准入判读：三段时间分开记，模式决定能不能被下游消费。"""

    computed_at: datetime
    #: 「该行版本在 cutoff 前可读」的证据；没有就是 None（不拿 computed_at 充数）
    readability_proof: ReadabilityProof | None
    exported_at: datetime
    cutoff: datetime
    mode: PitMode
    artifact_id: str
    note: str

    @property
    def admitted(self) -> bool:
        """只有严格准入可以给下游（节奏）用。"""
        return self.mode == "strict"

    @property
    def has_evidence(self) -> bool:
        """事后重建仍要出证据与 claim（供对照）；只有 blocked 才整条不投影。"""
        return self.mode != "blocked"


def resolve_availability(
    facts: StateFacts,
    *,
    slot: SlotEnvelope,
    exported_at: datetime,
    readability_proof: ReadabilityProof | None = None,
    method_version: str = WORLD_MODEL_METHOD_VERSION,
) -> Availability:
    """准入三态。

    - ``blocked``：``computed_at`` 已晚于 cutoff —— 算都还没算出来，明确不可用；
    - ``strict``：另有「**该行版本**在 ``[computed_at, cutoff]`` 之间可读」的证明；
    - ``reconstructed_post_hoc``：算得早但拿不出可用证明 —— 按事后重建跑，缺口保留。

    注意 ``computed_at ≤ cutoff`` **不等于**可用：它只排除「还没算出来」，不证明「当时读得到」。
    证明还必须绑定到当前行版本：重算前的旧证明不能给重算后的行背书。
    """
    computed_after = facts.computed_at > slot.data_cutoff
    proof = readability_proof
    proof_at = proof.readable_at.astimezone(_SHANGHAI) if proof is not None else None

    if computed_after:
        mode: PitMode = "blocked"
        note = (
            f"不可用：状态行 {facts.computed_at.isoformat()} 才算出来，"
            f"晚于 cutoff {slot.data_cutoff.isoformat()}"
        )
    elif (
        proof is not None
        and proof_at is not None
        and proof.row_version_id == row_version(facts)
        and facts.computed_at <= proof_at <= slot.data_cutoff
    ):
        mode = "strict"
        note = (
            f"严格准入：行版本在 {proof_at.isoformat()} 可读"
            f"（computed_at {facts.computed_at.isoformat()} ≤ 可读时刻 ≤ cutoff "
            f"{slot.data_cutoff.isoformat()}）"
        )
    else:
        mode = "reconstructed_post_hoc"
        if proof is None:
            proof_hint = "未提供可读证据"
        elif proof.row_version_id != row_version(facts):
            proof_hint = (
                f"可读证明绑定的是另一行版本（{proof.row_version_id}），"
                "不能给当前行版本背书"
            )
        elif proof_at is not None and proof_at < facts.computed_at:
            proof_hint = f"可读时刻 {proof_at.isoformat()} 早于算出时刻，证明不成立"
        elif proof_at is not None:
            proof_hint = f"可读证据 {proof_at.isoformat()} 晚于 cutoff"
        else:  # pragma: no cover - proof 非空时 readable_at 必存在
            proof_hint = "可读证据不可用"
        note = (
            f"事后重建：{proof_hint}；状态行 {facts.computed_at.isoformat()} 早于 cutoff "
            f"{slot.data_cutoff.isoformat()} 只说明当时算得出来，不说明当时读得到"
        )
    return Availability(
        computed_at=facts.computed_at,
        readability_proof=proof,
        exported_at=exported_at.astimezone(_SHANGHAI),
        cutoff=slot.data_cutoff,
        mode=mode,
        artifact_id=artifact_id_for(
            facts.trade_date,
            mode=mode,
            cutoff=slot.data_cutoff,
            method_version=method_version,
            row_version_id=row_version(facts),
        ),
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


def _market_clauses(facts: StateFacts) -> list[str]:
    """只拼实际存在的指标——缺哪个就不说哪个，不打印 None。"""
    clauses: list[str] = []
    if facts.traded_count is not None:
        clauses.append(f"{facts.traded_count} 只有成交")
    if facts.up_ratio is not None:
        clauses.append(f"上涨占比 {facts.up_ratio}")
    if facts.limit_up is not None:
        clauses.append(f"涨停 {facts.limit_up} 家")
    if facts.limit_down is not None:
        clauses.append(f"跌停 {facts.limit_down} 家")
    if facts.ew_ret is not None:
        clauses.append(f"等权 {facts.ew_ret}")
    return clauses


def _reaction_clauses(facts: StateFacts) -> list[str]:
    clauses: list[str] = []
    if facts.ew_ret is not None:
        clauses.append(f"等权 {facts.ew_ret}")
    if facts.up_ratio is not None:
        clauses.append(f"上涨占比 {facts.up_ratio}")
    if facts.limit_up is not None or facts.limit_down is not None:
        up = "—" if facts.limit_up is None else facts.limit_up
        down = "—" if facts.limit_down is None else facts.limit_down
        clauses.append(f"涨停 {up} / 跌停 {down}")
    return clauses


def build_claim_drafts(
    facts: StateFacts, *, evidence_id: str, verify_at: date
) -> tuple[list[ClaimDraft], list[str]]:
    """Q1 行情事实（指标齐时必给）+ 试点状态（命中才给）+ Q4 价格反应。

    ``verify_at`` 是**冻结的下一交易日**（来自 slot.target_date），不用
    ``anchor + 1 天`` 手算——周五 +1 会算成周六，承诺的验证日就落空。

    返回 ``(drafts, gap_codes)``：指标全缺时不硬造 claim，把原因交给上层写缺口。
    """
    drafts: list[ClaimDraft] = []
    gap_codes: list[str] = []
    invalid_if = (
        InvalidIf(
            condition="状态行被上游重算且关键数字与本版不一致",
            window="1 个交易日",
            verify_at=verify_at,
        ),
    )

    market = _market_clauses(facts)
    if market:
        statement = f"{facts.trade_date.isoformat()} 全市场" + "，".join(market)
        drafts.append(
            ClaimDraft(
                claim_id=f"claim_{facts.trade_date:%Y%m%d}_facts",
                question="world_change",
                statement=statement,
                supports=(
                    DraftSupport(
                        evidence_id=evidence_id,
                        relation="direct",
                        reason="状态行逐项给出：" + "、".join(market),
                    ),
                ),
                invalid_if=invalid_if,
            )
        )
    else:
        gap_codes.append("state_metrics_missing")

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
                        verify_at=verify_at,
                    ),
                ),
            )
        )

    reaction = _reaction_clauses(facts)
    if reaction:
        drafts.append(
            ClaimDraft(
                claim_id=f"claim_{facts.trade_date:%Y%m%d}_pricing_reaction",
                question="pricing",
                statement="价格反应：" + "，".join(reaction),
                supports=(
                    DraftSupport(
                        evidence_id=evidence_id,
                        relation="direct",
                        reason="状态行直接给出价格反应：" + "、".join(reaction),
                    ),
                ),
                pricing_detail=PricingDetail(
                    priced_in="，".join(reaction),
                    not_priced_in="缺少估值模型与经营假设，无法识别尚未计入价格的预期",
                    repricing_trigger="缺少可验证的重新定价触发条件",
                ),
                invalid_if=(
                    InvalidIf(
                        condition="同一交易日的价格反应指标被更正",
                        window="1 个交易日",
                        verify_at=verify_at,
                    ),
                ),
            )
        )
    else:
        gap_codes.append("pricing_metrics_missing")

    return drafts, gap_codes


def state_claim_ids(facts: StateFacts, drafts: Sequence[ClaimDraft]) -> list[str]:
    """状态 claim 引用**一处确定**：只取试点状态的 claim，行情事实不算状态。"""
    state_codes = {hit.state_key for hit in match_pilot_states(facts)}
    return [
        draft.claim_id
        for draft in drafts
        if draft.question == "world_change"
        and any(draft.claim_id.endswith(f"_state_{key}") for key in state_codes)
    ]


# ---------------- 投影 ----------------


@dataclass(frozen=True)
class ShadowRun:
    """一次影子回放的完整产物（快照 + 世界状态 + 准入判读）。"""

    replay: ReplayResult
    world_state: WorldStateView | None
    availability: Availability | None
    mode: PitMode
    admitted: bool
    artifact_id: str
    source_revision_id: str | None
    state_keys: tuple[str, ...]
    claims: tuple[ClaimEnvelope, ...]
    gaps: Mapping[str, tuple[str, ...]]
    provenance_note: str
    trade_date: date | None = None


def _validate_calendar(facts: StateFacts, *, case: CaseEnvelope, slot: SlotEnvelope) -> None:
    """把「交易日 / 截面 / 下一交易日」三处口径对齐，错就直接报错而不是悄悄跑。"""
    if facts.trade_date != case.anchor_date:
        raise ValueError(
            f"M2：状态行 trade_date={facts.trade_date} 与 case.anchor_date={case.anchor_date} 不一致"
        )
    if slot.run_date != case.anchor_date:
        raise ValueError(
            f"M2：slot.run_date={slot.run_date} 与 case.anchor_date={case.anchor_date} 不一致"
        )
    if slot.target_date <= slot.run_date:
        raise ValueError(
            f"M2：slot.target_date={slot.target_date} 必须晚于 run_date={slot.run_date}（下一交易日）"
        )


def run_shadow(
    state_raw: Mapping[str, Any],
    *,
    case: CaseEnvelope,
    slot: SlotEnvelope,
    exported_at: datetime,
    readability_proof: ReadabilityProof | None = None,
    parent_judgment_id: str | None = None,
    method_version: str = WORLD_MODEL_METHOD_VERSION,
    change_summary: str = "首版",
    fixture_kind: ReplayKind = "real",
) -> ShadowRun:
    """跑一次影子回放。缺事实/缺准入时只留缺口，不编 claim。"""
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
    drafts: list[ClaimDraft] = []
    state_keys: tuple[str, ...] = ()
    availability: Availability | None = None
    source_revision_id: str | None = None
    drafted_state_ids: list[str] = []

    if facts is None:
        gaps["world_change"] = [_gap("state_daily_rows_missing")]
        gaps["pricing"] = [_gap("pricing_reaction_source_unavailable")]
        mode: PitMode = "blocked"
        note = "冻结输入缺 state_daily 行：Q1 只写缺口"
    else:
        _validate_calendar(facts, case=case, slot=slot)
        availability = resolve_availability(
            facts,
            slot=slot,
            exported_at=exported_at,
            readability_proof=readability_proof,
            method_version=method_version,
        )
        mode = availability.mode
        note = availability.note
        source_revision_id = f"state_daily:{facts.trade_date.isoformat()}@{facts.spec_version}"

        if mode == "blocked":
            # 算都还没算出来：整条不投影
            gaps["world_change"] = [
                f"{_gap('source_row_computed_after_cutoff')}"
                f"（状态行 {facts.computed_at:%Y-%m-%d %H:%M:%S} 才算出来，"
                f"cutoff {availability.cutoff:%Y-%m-%d %H:%M}）"
            ]
            gaps["pricing"] = [_gap("pricing_reaction_source_unavailable")]
        else:
            drafts, gap_codes = build_claim_drafts(
                facts,
                evidence_id=state_evidence_id(facts.trade_date),
                verify_at=slot.target_date,
            )
            world_gaps: list[str] = []
            if "state_metrics_missing" in gap_codes:
                world_gaps.append(_gap("state_metrics_missing"))
            if "pricing_metrics_missing" in gap_codes:
                gaps["pricing"] = [_gap("pricing_metrics_missing")]
            state_keys = tuple(hit.state_key for hit in match_pilot_states(facts))
            if not state_keys:
                # 未命中试点状态：状态集合留空并记原因；Q1 行情事实仍在
                world_gaps.append(_gap("pilot_state_not_matched"))
            if mode == "reconstructed_post_hoc":
                # 事后重建必须留下「缺可读证据」的缺口
                world_gaps.append(_gap("readability_proof_missing"))
            if world_gaps:
                gaps["world_change"] = world_gaps
            drafted_state_ids = state_claim_ids(facts, drafts)

    provenance = ReplayProvenance(
        fixture_group=f"v1_m2/{case.anchor_date.isoformat()}",
        fixture_kind=fixture_kind,
        source_note=note,
        replay_mode=mode,
        artifact_id=(availability.artifact_id if availability is not None else None),
        row_version=(row_version(facts) if facts is not None else None),
        admitted=(availability.admitted if availability is not None else False),
        computed_at=(availability.computed_at if availability is not None else None),
        available_at=(
            availability.readability_proof.readable_at
            if availability is not None and availability.readability_proof is not None
            else None
        ),
        exported_at=(availability.exported_at if availability is not None else None),
    )

    sources = {}
    if facts is not None and (availability is None or availability.has_evidence):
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
            # 下一交易日由 slot 承诺，不用「anchor + 1 天」猜（周五+1 会是周六）
            verify_at=slot.target_date,
            state_claim_ids=drafted_state_ids,
            source_revision_id=source_revision_id,
            judgment_id=(
                f"{build_judgment_id(case)}@{availability.artifact_id}"
                if availability is not None
                else None
            ),
        )
    )

    return ShadowRun(
        replay=replay,
        world_state=replay.world_state_view,
        availability=availability,
        mode=mode,
        admitted=availability.admitted if availability is not None else False,
        artifact_id=(availability.artifact_id if availability is not None else ""),
        source_revision_id=source_revision_id,
        state_keys=state_keys,
        claims=tuple(replay.snapshot.claims),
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
    payload_aligned: bool = True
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
    return f"基线 {first.get('cell')}：P(涨)={first.get('prob_up')}，n_eff={first.get('n_eff')}"


def compare_with_market_insight(run: ShadowRun, payload: Mapping[str, Any]) -> ComparisonReport:
    """逐问对照。``payload`` 只读不引用——它不参与上面的任何证据与判定。"""
    snapshot = run.replay.snapshot
    facts_date = run.trade_date or snapshot.verify_at
    existing_regime = _payload_regime(payload)

    # 对照数据截面必须与影子输入是同一份状态行
    payload_snapshot_id = payload.get("snapshot_id")
    payload_aligned = payload_snapshot_id == run.source_revision_id

    def status_of(question: str) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        state = snapshot.questions[question]
        if isinstance(state, PricingQuestionState):
            missing = [
                *state.priced_in.missing,
                *state.not_priced_in.missing,
                *state.repricing_trigger.missing,
            ]
            claims = tuple(state.priced_in.claims)
        else:
            missing = list(state.missing)
            claims = tuple(state.claims)
        return state.status, claims, tuple(missing)

    rows: list[QuestionComparison] = []

    q1_status, q1_claims, q1_missing = status_of("world_change")
    shadow_state = run.state_keys[0] if run.state_keys else ""
    if not payload_aligned:
        q1_consistency: str = "not_comparable"
        q1_note = (
            f"对照数据截面不一致：payload.snapshot_id={payload_snapshot_id}，"
            f"期望 {run.source_revision_id}"
        )
    elif run.mode == "blocked":
        q1_consistency = "shadow_stricter"
        q1_note = "严格 PIT：状态行算得比 cutoff 还晚，影子不出 Q1 claim"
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
        payload_aligned=payload_aligned,
        missing_fields=missing_fields,
    )
