"""市场溯源 Pydantic 契约 — 事实、证据、候选、因果链和模型输出。

字段名以本文件为准，后续任务不得另起近义字段。
本模块只定义数据结构，不包含任何业务逻辑或 LLM 调用。
"""

from datetime import datetime
from typing import Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aistock_agent.schemas.lineage import JudgmentLineage
from aistock_agent.schemas.prediction import PredictionResult
from aistock_agent.trace.chain import CausalChain, PredictionConfirmation
from aistock_agent.trace.chain import CausalNode as CausalNode

# 市场现象 kind 的 Literal 别名。
MarketPhenomenonKind: TypeAlias = Literal[
    "broad_rally",
    "broad_decline",
    "style_divergence",
    "sector_concentration",
    "sentiment_extreme",
]

# S13/F1：先把「今天这段行情」分成三类，再谈证据归因。
# insufficient_data 不是第四类行情，而是「等权/基准缺失，拒绝硬分类」的状态。
MarketMoveKind: TypeAlias = Literal[
    "broad_same_direction",
    "weight_effect",
    "sector_rotation",
    "insufficient_data",
]


class SourceRecord(BaseModel):
    source_id: str
    kind: Literal["market_fact", "event_evidence"]
    provider: str
    title: str
    content: str
    url: str | None
    occurred_at: datetime | None
    captured_at: datetime
    # S13/F2：事件类来源的**首次公开时间**（业务时间），与 captured_at（抓取时间）
    # 严格分开。加性可选字段：旧缓存/旧 facts 缺省 None 兼容。
    # 无该值时 P0 准入最高只能到 partial（不得支撑 confirmed claim）。
    # market_fact 不填：日频聚合的可获得时间由投影按当日收盘派生。
    published_at: datetime | None = None
    source_level: Literal["primary", "reporting", "market_data"]
    # 溯源证据地域（外围资讯标记，2026-10-15 批次）：domestic/peripheral；
    # 无 extra="forbid"，加性可选字段，旧缓存/旧 facts 缺省 None 兼容。
    origin: Literal["domestic", "peripheral"] | None = None
    # C9：质量（来源权威性 + captured_at 距 as_of 新鲜度确定性推导，零 LLM）。
    # 加性可选字段：旧缓存/旧 facts 缺省 None 兼容；由快照构建与检索证据登记时填充。
    quality: Literal["high", "medium", "low"] | None = None


class DataReadiness(BaseModel):
    market_data: Literal["complete", "incomplete"]
    attribution_inputs: Literal["complete", "partial", "missing"]
    causal_evidence: Literal["ready", "partial", "not_ready"]


class DataAvailability(BaseModel):
    """Availability of a market fact in the frozen snapshot."""

    model_config = ConfigDict(extra="forbid")

    state: Literal["available", "partial", "unavailable"]
    available_fields: list[str] = Field(default_factory=list)
    approximate: bool = False
    reason: str | None = None


class SourceCollectionStatus(BaseModel):
    """Outcome of collecting one auxiliary source family."""

    model_config = ConfigDict(extra="forbid")

    state: Literal["available", "empty", "unavailable", "invalid_for_causality", "degraded"]
    provider: str
    item_count: int = 0
    reason: str | None = None


class RuleDiagnostic(BaseModel):
    rule: str
    matched: bool
    evidence_ids: list[str]
    # 当日幅度在近 3 年（750 自然日，不含当日）的同百分位。None = 无历史判据
    # （sector_concentration 没有可回放的口径，或窗口不足），此时保持旧行为。
    rarity: float | None = None
    # 阈值成立但因幅度不罕见被挡下（rarity < 闸门）。显式记录，
    # 否则"matched=True 却没有 primary"会让人以为代码有 bug。
    gated_by_rarity: bool = False


class DetectedPhenomenon(BaseModel):
    kind: MarketPhenomenonKind
    summary: str
    fact_ids: list[str]
    tags: list[str]
    severity: Literal["low", "medium", "high"]

    @model_validator(mode="after")
    def _require_fact_ids(self) -> "DetectedPhenomenon":
        if not self.fact_ids:
            raise ValueError("detected phenomenon fact_ids must not be empty")
        return self


class PhenomenonDiscoveryResult(BaseModel):
    status: Literal["detected", "no_phenomenon", "insufficient_data"]
    primary: DetectedPhenomenon | None
    concurrent_phenomena: list[DetectedPhenomenon]
    data_readiness: DataReadiness
    diagnostics: list[RuleDiagnostic]

    @model_validator(mode="after")
    def _validate_status_shape(self) -> "PhenomenonDiscoveryResult":
        if self.status == "detected":
            if self.primary is None:
                raise ValueError("detected discovery requires primary")
        elif self.primary is not None or self.concurrent_phenomena:
            raise ValueError("non-detected discovery must not contain phenomena")
        return self


class MarketMoveProfile(BaseModel):
    """S13/F1：当日行情的「现象定义」，先分类再进证据裁决。

    权重贡献是代理值（指数 − 等权），不是个股贡献分解：
    能回答「权重拖累还是普跌」，不能回答「是哪几只权重」。
    """

    model_config = ConfigDict(extra="forbid")

    as_of: str
    kind: MarketMoveKind
    direction: Literal["up", "down", "flat", "unknown"]
    benchmark: str | None = None
    index_change_pct: float | None = None
    equal_weight_change_pct: float | None = None
    median_change_pct: float | None = None
    # 指数 − 等权（pp）。负 = 权重拖累指数；正 = 权重支撑指数。
    weight_gap_pct: float | None = None
    advance_ratio: float | None = None
    advance_count: int | None = None
    decline_count: int | None = None
    limit_up_count: int | None = None
    limit_down_count: int | None = None
    # 板块首尾离散度 = 涨幅前五均值 − 跌幅前五均值（pp）。
    sector_dispersion_pct: float | None = None
    turnover_change_pct: float | None = None
    confidence: Literal["high", "medium", "low"] = "low"
    evidence_ids: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)


class CandidateExplanation(BaseModel):
    id: str
    category: Literal[
        "global_risk_liquidity",
        "domestic_macro_policy",
        "industry_technology_supply",
        "market_positioning_liquidity",
        "custom",
    ]
    status: Literal["supported", "weak", "rejected", "insufficient"]
    verdict: str
    chain: CausalChain | None
    supporting_evidence_ids: list[str]
    counter_evidence_ids: list[str]


# ============================================================================
# 早报预测与预判对照模型（增量改进，全部 Optional 兼容旧缓存）
# ============================================================================


class MorningEvent(BaseModel):
    """早报关注的事件（LLM 从 details 提取 + 推断方向）。"""

    model_config = ConfigDict(extra="forbid")

    title: str
    direction: Literal["bullish", "bearish", "neutral"]
    affected_sectors: list[str] = Field(default_factory=list)


class MorningSectorView(BaseModel):
    """早报对单个板块的方向判断（LLM 从 details 全文推断）。"""

    model_config = ConfigDict(extra="forbid")

    sector: str
    direction: Literal["bullish", "bearish", "neutral"]
    note: str = ""


class MorningForecast(BaseModel):
    """早报预测结构化摘要，作为来源归因的预判线索。"""

    model_config = ConfigDict(extra="forbid")

    report_date: str
    summary: str
    major_events: list[MorningEvent] = Field(default_factory=list)
    sectors: list[MorningSectorView] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    source_report_id: str | None = None


class SectorHit(BaseModel):
    """板块方向命中/偏离。"""

    model_config = ConfigDict(extra="forbid")

    sector: str
    morning_direction: Literal["bullish", "bearish", "neutral"]
    actual_direction: Literal["bullish", "bearish", "neutral"]
    result: Literal["hit", "miss"]
    deviation_note: str = ""


class EventHit(BaseModel):
    """事件影响命中/偏离。"""

    model_config = ConfigDict(extra="forbid")

    event_title: str
    morning_direction: Literal["bullish", "bearish", "neutral"]
    actual_impact: str
    result: Literal["hit", "miss", "unverifiable"]
    note: str = ""


class PredictionValidation(BaseModel):
    """预判对照分析：早报预测 vs 实际行情。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["hit", "partial", "miss", "no_forecast"]
    sector_hits: list[SectorHit] = Field(default_factory=list)
    event_hits: list[EventHit] = Field(default_factory=list)
    overall_note: str = ""


class TransmissionAssessment(BaseModel):
    """任务 7 五问 Q2：模型对传导链的自评（加性可选，旧缓存缺省 None 兼容）。

    ``self_assessed`` 只有在链条真正落到资金层面时才允许为 True；
    review_adapter 会用关键词闸门做确定性降级（只降不升）。
    """

    model_config = ConfigDict(extra="forbid")

    self_assessed: bool = False
    chain: list[str] = Field(default_factory=list)


class PricingStatements(BaseModel):
    """任务 7 五问 Q4：价格三句话（已含 / 未含 / 何时重定价）。"""

    model_config = ConfigDict(extra="forbid")

    priced_in: str = ""
    not_priced_in: str = ""
    repricing_trigger: str = ""


class QuestionConflict(BaseModel):
    """任务 7 五问之间的实质矛盾（parties 只允许五问 key）。"""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1)
    parties: list[str] = Field(min_length=1)
    resolution: str = Field(min_length=1)
    reason: str = ""


class MarketTraceResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.1"]
    attribution_status: Literal["confirmed", "hypothesis", "insufficient", "not_applicable"]
    candidates: list[CandidateExplanation]
    primary_chain_id: str | None
    alternative_chain_id: str | None
    confidence: Literal["high", "medium", "low"]
    unresolved_questions: list[str]
    # 综合主因的一句话结论（30-40 字，供前端早点听页面展示）。
    # 仅 attribution_status 为 confirmed/hypothesis 时生成；其余情况为 None。
    # 与 brief 归因结论（briefing.py 主因链拼接，供双人播报使用）相互独立。
    attribution_summary: str | None = None
    # 预判对照（增量字段，默认 None 兼容旧缓存）
    prediction_validation: PredictionValidation | None = None
    # 渠道B：溯源结论印证的历史预判场景（增量字段，默认空兼容旧缓存）
    confirmed_prediction: list[PredictionConfirmation] = Field(default_factory=list)
    # 投影层显式化（P2，加性可选字段，默认空兼容旧缓存；总纲 2.3 / north-star 2.3）：
    # - scenarios：情景（基准/乐观/悲观）
    # - invalidation_conditions：失效条件（什么情况下判断失效）
    # - observation_items：观察项（后续需持续跟踪的变量）
    scenarios: list[str] = Field(default_factory=list)
    invalidation_conditions: list[str] = Field(default_factory=list)
    observation_items: list[str] = Field(default_factory=list)
    # 判断血缘：加性可选字段，旧缓存缺省 None 兼容。
    lineage: JudgmentLineage | None = None
    # 任务 7 五问加性字段：旧缓存/旧 fixture 缺省 None/[] 兼容。
    transmission_assessment: TransmissionAssessment | None = None
    pricing_statements: PricingStatements | None = None
    question_conflicts: list[QuestionConflict] = Field(default_factory=list)


class MarketTraceSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    snapshot_id: str
    trade_date: str
    captured_at: datetime
    a_share: dict[str, object]
    # S13/F1：行情现象定义。加性可选字段，旧缓存缺省 None 兼容；
    # 计算只读 a_share + sources，与快照一起冻结，回放不依赖实时库。
    market_move: MarketMoveProfile | None = None
    sources: dict[str, SourceRecord]
    missing_fields: list[str]
    # S12/M5 事件证据时点两对齐：不进证据池的 source_id 与人类可读原因。
    # 与 missing_fields 分开：后者是「缺哪些字段」的枚举（discovery / review /
    # case_sourcers 都按字段名消费），自由文本塞进去会被误当字段名单。
    # 加性默认空，旧缓存/旧 facts 缺省兼容。
    time_excluded_sources: list[str] = Field(default_factory=list)
    time_exclusion_notes: list[str] = Field(default_factory=list)
    phenomenon_discovery: PhenomenonDiscoveryResult
    # 每规则一个罕见度分位（rule -> 0~1）。**冻结在快照里**，不在发现时查库 ——
    # review 会重算 discovery 并与快照比对，输入若来自实时查询就无法复现。
    phenomenon_rarity: dict[str, float] = Field(default_factory=dict)
    # 这组分位对应的交易日。与 snapshot.trade_date 不等 = 用的是旧分位，已退回绝对阈值。
    phenomenon_rarity_as_of: str | None = None
    # 未采用罕见度的原因：missing / window_short / missing_as_of /
    # stale_same_day_missing / no_rule_parsed。为空 = 同日常分位生效。
    phenomenon_rarity_skipped: str | None = None
    data_availability: dict[str, DataAvailability] = Field(default_factory=dict)

    def research_view(self, *, content_chars: int = 120) -> dict[str, object]:
        """研究阶段用的快照视图：事实全量 + 来源索引（只压正文，不减条目）。

        为什么要压：研究循环每一轮都要重发整份快照，来源正文是大头（实测 14 条源
        约 5k 字符 / 每轮）。压正文不动 id，配合 ``read_source`` 按需取全文，
        保证「可达性不降」——这是北极星 §3.8 第 5 条的要求。
        """
        data = self.model_dump(mode="json")
        sources = data.get("sources")
        if isinstance(sources, dict):
            for entry in sources.values():
                if isinstance(entry, dict):
                    entry["content"] = str(entry.get("content") or "")[:content_chars]
        return data
    collection_status: dict[str, SourceCollectionStatus] = Field(default_factory=dict)
    # 早报预测（增量字段，默认 None 兼容旧缓存）
    morning_forecast: MorningForecast | None = None


class ReviewArtifact(BaseModel):
    schema_version: Literal["1.1"]
    snapshot: MarketTraceSnapshot
    trace: MarketTraceResult
    markdown: str
    trace_summary: str
    sectors: list[str]
    # 影响持续性预判（增量字段，默认 None 兼容旧缓存；大盘溯源内联生成）
    prediction: PredictionResult | None = None
    # 本次 run 的检索证据登记表（A2 按需搜索）：source_id → SourceRecord。
    # 与 snapshot.sources 分开存，冻结快照不被改写；回放/审计按这份登记表
    # 还原「trace 里引用的 SEARCH_* 到底是什么」。旧缓存缺省 None 兼容。
    search_sources: dict[str, SourceRecord] | None = None
    # A1 局部回改留痕：每项含 event（RevisionEvent）+ decision（改口前后/振荡/影响）。
    # 加性可选字段，旧缓存缺省 None 兼容；回放时据此还原「何时因何证据改口」。
    local_revisions: list[dict[str, object]] | None = None
    # §5.6 契约外层必填 artifact id；加性默认 None，旧缓存兼容。
    artifact_id: str | None = None
    # 任务 7 加性字段：独立反证结果与五问 payload（旧缓存缺省 None 兼容）。
    refutation: dict[str, object] | None = None
    five_questions: dict[str, object] | None = None
