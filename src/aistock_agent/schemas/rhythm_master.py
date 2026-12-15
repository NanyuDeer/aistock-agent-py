# src/aistock_agent/schemas/rhythm_master.py
from __future__ import annotations

import re
from datetime import date  # noqa: F401  # 契约字段类型（expected_at）
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Stage = Literal["ice", "launch", "rally", "overheat", "ebb"]
Certainty = Literal["high", "medium", "low"]
Direction = Literal["bullish", "bearish", "neutral"]
PositionAction = Literal["add", "hold", "reduce"]

# 市场四态（任务 5 · 节奏大师改造）
MarketState = Literal["trend_up", "range", "trend_down", "transition"]
MarketStateStatus = Literal["ok", "pending"]


class BreakSignal(BaseModel):
    """破局条件（range/transition 必填块）：方向、观察对象、可核验阈值、来源与证据日。"""

    direction: Literal["up", "down"]
    watch: str
    threshold: str
    source: Literal["calendar", "indicator", "event"]
    expected_at: date | None = None
    evidence_date: str

    @field_validator("watch", "threshold")
    @classmethod
    def _validate_copy(cls, value: str, info: Any) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("破局条件文案不能为空")
        banned = ("关注", "留意", "注意", "密切跟踪", "政策变化")
        if any(word in text for word in banned):
            raise ValueError("破局条件必须是可验证信号，不能写空话/关注类表述")
        if info.field_name == "watch" and len(text) < 4:
            raise ValueError("破局条件观察对象过短")
        if info.field_name == "threshold" and not re.search(r"\d", text):
            raise ValueError("破局条件阈值必须包含可核验数字")
        return text

    @field_validator("evidence_date")
    @classmethod
    def _validate_evidence_date(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("破局条件必须带证据日")
        return text


class MarketStateEvidence(BaseModel):
    """四态判定证据：三特征 + 阈值版本 + 缺失说明（证据不足 → pending，不冒充任一状态）。"""

    status: MarketStateStatus = "pending"
    state: MarketState | None = None
    threshold_version: str = "ms-v1-20261215"
    trend_anchor: float | None = None
    ma_alignment: float | None = None
    realized_volatility: float | None = None
    volatility_percentile: float | None = None
    evidence_date: str | None = None
    missing: list[str] = Field(default_factory=list)

# 阶段判定路径（2026-11-03）：区分「有独立证据算出」与「沿用别处结论」，
# 避免把中性兜底的沿用当成强判定展示（问题 1）。
# - computed：本地 detect_stage 依当日证据判出方向
# - inherited_prev_day：本地证据中性 → 沿用前一交易日 after_close 卡的市场阶段
# - inherited_basis：盘前/午间 → 沿用同日 after_close 收盘卡的市场阶段
StageSource = Literal["computed", "inherited_prev_day", "inherited_basis"]

# F3 裁决（2026-09-05）：score 由 level 派生同源（score=LEVEL_IDX×20，0-100 语义），
# 确定性映射，禁止在 LLM/提示词层做。None（证据不足/数据缺）→ None（前端灰格）。
#
# DEPRECATED（2026-11-04，职责重定义 T4）：level / score 已不是产品概念。
#   - 节奏的核心产出是仓位档位（position_index 0-4），上色/短码一律走它
#   - 本表仅为未升级客户端兼容而保留产出，**不得删除、不得置 None**
#     （uni-app 三端，App 不升级即长期跑旧版，置 null 会让其日历变灰）
#   - 新代码禁止消费；前端已零引用，靠「零引用」完成语义废弃
STAGE_TO_LEVEL: dict[str | None, dict[str, Any] | None] = {
    "ice": {"level": "ice", "score": 0},
    "ebb": {"level": "low", "score": 20},
    "launch": {"level": "normal", "score": 40},
    "rally": {"level": "active", "score": 60},
    "overheat": {"level": "euphoria", "score": 80},
    None: None,
}


class PositionBand(BaseModel):
    text: str
    action: PositionAction
    direction: Direction
    # 仓位档位序号（0-4，因果输出 spec §4.1）；None = 未经 derive_position_index 产出
    index: int | None = None


class ReversalFacts(BaseModel):
    """反转确认判定结果（2026-11-30 spec §4.3）。纯观测，不含档位结论。"""

    confirmed: bool
    close: float | None = None
    ma20: float | None = None
    ma20_gap_pct: float | None = None
    day_pct: float | None = None
    amount_ratio: float | None = None
    breadth_ratio: float | None = None
    reclaimed_days_ago: int | None = None
    conditions: dict[str, bool] = Field(
        default_factory=lambda: {"price": False, "volume": False, "breadth": False}
    )
    missing: list[str] = Field(default_factory=list)
    threshold_version: str = "rv1-20261130"


class PolicyCatalyst(BaseModel):
    """政策催化判定结果（2026-11-30 spec §4.4）。

    只回答「今天有没有资本市场级别的政策事件」，不打分、不判断持续性。
    """

    active: bool = False
    hit_date: str | None = None
    matched_subject: list[str] = Field(default_factory=list)
    matched_theme: list[str] = Field(default_factory=list)
    headline: str | None = None
    threshold_version: str = "rv1-20261130"


class ProbeState(BaseModel):
    """反转试探仓跨日状态（2026-11-30 spec §5.3）。

    - ``none``：未建仓（含从未触发与退出后待重新确认）
    - ``active``：试探仓持有中，档位维持 1~2 档
    - ``exited``：已退出，需重新满足 R1+R2+R3 才能再建仓
    """

    state: Literal["none", "active", "exited"] = "none"
    entered_date: str | None = None
    break_days: int = 0
    last_check_date: str | None = None


class LedgerItem(BaseModel):
    """仓位账本单行（因果输出 spec §4.1）：原生数值 + 判定 + 对档位的作用。

    status 语义：blocking=正在压低档位 / neutral=有数据但无影响 /
    supporting=在抬高档位 / missing=数据不可用（**不得**当作 neutral）。
    """

    key: Literal[
        "trend", "mainline", "event", "breadth", "retreat", "reversal", "market_state"
    ]
    value_text: str
    judgement: str
    effect: str
    status: Literal["blocking", "neutral", "supporting", "missing"]


class CandidateOutlook(BaseModel):
    name: str
    excess: float


class GapValue(BaseModel):
    """观察点距离的结构化数值（spec §5.1）：供跨日 delta 做差，避免解析中文串。

    `gap` 恒为正（>=0）：等于 0 表示该约束的数值部分已达标，卡点在别处
    （例如主线超额间距够了、但候选板块数不够）——与 `current_text` 的分工就在这里。
    """

    key: Literal["mainline", "gate", "event"]
    current: float
    target: float
    gap: float
    unit: Literal["点", "pct", "交易日"]
    # 需向哪个方向才满足：up = 当前值要涨到 target；down = 当前值要降到 target
    direction: Literal["up", "down"]


class WatchPoint(BaseModel):
    """变奏观察点（因果输出 spec §4.2）：当前未满足项 + 当前距离。"""

    key: Literal["mainline", "gate", "event"]
    condition: str
    current_text: str
    sufficient_alone: bool
    candidates: list[CandidateOutlook] | None = None
    # 结构化距离（spec §5.1）：单条件不可量化时为 None，前端继续用 current_text
    gap: GapValue | None = None


class PositionLedger(BaseModel):
    """仓位推导账本（因果输出 spec §4.1）：position_index 的唯一真相源。

    items 固定含 trend / mainline / event / breadth 四项；可选追加 retreat（退潮闸门）
    与 reversal（反转试探）。缺失项 status=missing 显式标注，不省略键。
    """

    items: list[LedgerItem]
    base_index: int | None = None
    adjust: int = 0
    final_index: int | None = None
    # 仅指数硬闸门（close<ma20 且 ma5<ma10<ma20）；语义不含主线破位/数据不足
    gate_hit: bool = False
    # 主线板块破位；None = 状态未知（无主线输入）
    mainline_breakdown: bool | None = None
    # K 线不足 20 根（趋势不可判，H5 禁止 +1）
    insufficient: bool = False
    # 真实「禁止 +1」标志 = gate_hit or mainline_breakdown or insufficient
    gate_blocked: bool = False
    mainline_state: str | None = None
    # 事件调整**生效前**的档位 = clamp(base + 主线调整)，即 step2 结束、step3 之前的值
    # （职责重定义 spec §4.1）。盘前撤销「临近事件 +1」以它为基线：`沿用序号 − 1` 在
    # 4 档上界把 +1 吃掉时会多撤一档，只有事件前档位能无歧义还原。
    event_off_index: int | None = None
    # 事件调整的**已计入类型**（幂等闸门，职责重定义 spec §4.1/§4.2）：
    # - "approaching"：d∈{1,2} 的临近事件 +1 已计入（结果未知 → 盘前拿到结果后须先撤销）；
    # - "result"：已按事件结果定档（含结果「符合」导致 delta==0 的情形，不得重复计）；
    # - None：未计入事件调整（含 d==0 未落档的封顶——那是「结果未知」的安全约束）。
    event_applied_kind: Literal["approaching", "result"] | None = None
    watch_points: list[WatchPoint] = Field(default_factory=list)
    # 反转试探仓跨日状态（2026-11-30 spec §5.3）。
    # morning / midday / tail 原样继承上游值，不重算（避免同日多次翻转）。
    probe: ProbeState = Field(default_factory=ProbeState)
    # 市场四态上限（任务 5）：raw_index = 本槽走完现行规则后的 0–4 档位；
    # final_index = min(raw_index, state_cap_index)，旧报告缺省 None/False。
    raw_index: int | None = None
    state_cap_index: int | None = None
    market_state: MarketState | None = None
    capped_by_state: bool = False
    ledger_version: str = "1.0"


class CausalityText(BaseModel):
    """溯源主区文案（因果输出 spec §5.1）：首句 + 逐条阻塞明细。

    文案全部在 Python 侧确定性产出，前端只按序拼接，不拼字符串、不判阈值（G19）。
    """

    lead: str
    lines: list[str] = Field(default_factory=list)


class EventAnchor(BaseModel):
    event_date: str
    title: str
    confirm_condition: str
    direction_hint: Direction | None = None
    confidence: str | None = None


class RhythmEvidence(BaseModel):
    stage: Stage | None = None
    stage_reason: str = ""
    # 判定路径（问题 1）：None = 无阶段；computed = 本地独立判定；其余为沿用。
    stage_source: StageSource | None = None
    certainty: Certainty | None = None
    certainty_reason: str = ""
    position: PositionBand | None = None
    # 仓位推导账本（因果输出 spec §4.3）：与 position.index 同源同值，
    # position_index / 溯源 / 观察点全部从这一份账本派生；None = 仓位不可用（旧卡）。
    position_ledger: PositionLedger | None = None
    event_anchors: list[EventAnchor] = Field(default_factory=list)
    data_missing: list[str] = Field(default_factory=list)
    # 市场四态（任务 5）：缺省 None 保证旧报告/旧测试兼容
    market_state: MarketState | None = None
    market_state_evidence: MarketStateEvidence | None = None
    break_signals: list[BreakSignal] = Field(default_factory=list)
    break_signals_gap: str | None = None
    raw_position_index: int | None = None
    final_position_index: int | None = None
    state_cap_index: int | None = None
    capped_by_state: bool = False
    cap_note: str | None = None

    @model_validator(mode="after")
    def _validate_market_state_contract(self) -> RhythmEvidence:
        if len(self.break_signals) > 3:
            raise ValueError("break_signals 最多 3 条")
        if self.market_state in ("range", "transition"):
            if not self.break_signals and not (self.break_signals_gap or "").strip():
                raise ValueError("横盘/转换态必须给出 1–3 条破局条件或显式缺口说明")
        if (
            self.raw_position_index is not None
            and self.final_position_index is not None
            and self.state_cap_index is not None
            and self.final_position_index > self.state_cap_index
        ):
            raise ValueError("final_position_index 不得超过状态上限")
        if (
            self.raw_position_index is not None
            and self.final_position_index is not None
            and self.state_cap_index is not None
            and self.final_position_index > self.raw_position_index
        ):
            raise ValueError("final_position_index 不得超过 raw_position_index")
        return self


class LaunchOutlook(BaseModel):
    anchor_date: str
    title: str
    if_confirmed_direction: Direction
    confidence: str


class RhythmSynthesis(BaseModel):
    """研研判层输出（2026-11 收缩）：仅保留事件情景预判。

    `narrative` 已删（复述确定性结论且会抄错仓位）；`mainline` 已删（抄写确定性事实）。
    `launch_outlook` 本批恒为空数组（缺 consensus 数据源），字段保留不破契约。
    """

    launch_outlook: list[LaunchOutlook] = Field(default_factory=list)


class MasterRhythmCard(BaseModel):
    basis_date: str
    target_date: str
    refresh_slot: str
    evidence: RhythmEvidence
    synthesis: RhythmSynthesis | None = None
    synthesis_available: bool = False
    # 确定性主线事实（judge_mainline 输出 + 胜出候选 nav，worker 内部接线用；
    # 不直接序列化进 content，供 _build_rhythm_card 派生仓位文案/技术佐证）
    mainline_facts: dict[str, Any] | None = None
    # 盘前/午间沿用收盘卡时，一并沿用上游卡的仓位文案（2026-11-03）：
    # 档位来自 after_close 卡，仓位却用前一交易日 K 线重算会造成同日三时点口径打架，
    # 故继承时把上游卡 position_band.text 一并带过来，保证档位与仓位同源。
    inherited_position_text: str | None = None


LedgerKey = Literal["trend", "mainline", "event"]


class DeltaRef(BaseModel):
    """上一张卡的定位信息。"""

    target_date: str
    slot: str
    created_at: str | None = None
    # 两张卡的证据日相隔交易日数；>1 = 中间卡缺失
    lag_days: int = 0
    # 严格上一条缺失，已回落取更早的 slot
    slot_fallback: bool = False


class DeltaPosition(BaseModel):
    from_index: int | None = None
    to_index: int | None = None
    changed: bool = False


class DeltaBlocking(BaseModel):
    resolved: list[LedgerKey] = Field(default_factory=list)
    added: list[LedgerKey] = Field(default_factory=list)
    persisting: list[LedgerKey] = Field(default_factory=list)


class DeltaGap(BaseModel):
    key: Literal["mainline", "gate", "event"]
    from_gap: float | None = None
    to_gap: float | None = None
    unit: str = ""


class DeltaMainline(BaseModel):
    from_name: str | None = None
    to_name: str | None = None
    from_excess: float | None = None
    to_excess: float | None = None
    strength_changed: bool = False


class DeltaReview(BaseModel):
    """昨日判断 vs 昨日盘面，只陈述事实，不判对错（spec §6.2）。"""

    prev_target_date: str
    prev_position_text: str
    index_pct_chg: float
    up_ratio: float | None = None


class RhythmDelta(BaseModel):
    prev: DeltaRef
    position: DeltaPosition
    stage: dict[str, str | None] = Field(default_factory=dict)
    blocking: DeltaBlocking = Field(default_factory=DeltaBlocking)
    gaps: list[DeltaGap] = Field(default_factory=list)
    mainline: DeltaMainline | None = None
    review: DeltaReview | None = None
    default_key: Literal["position", "gate", "mainline", "event", "none"] = "none"
    version: str = "1.0"
