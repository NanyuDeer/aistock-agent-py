"""顶层研判契约 P0 — case / slot / claim / judgment / decision 与证据信封。

字段名以本文件为准，后续任务不得另起近义字段。
本模块只定义数据结构，不包含业务逻辑或 LLM 调用。

跨字段校验 V1–V16 落在对应 model 的 ``model_validator(mode="after")``；
V16 需要同时拿到 claim 与证据，故落成模块级函数 ``validate_claim_evidence``。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, model_validator

# ---- 枚举（全用 Literal 别名，不用 Enum 类；与 market_trace.py 同风格） ----

Profile: TypeAlias = Literal["market_insight", "rhythm_master"]
SlotName: TypeAlias = Literal["after_close", "morning", "midday", "tail", "daily_chain"]
QuestionKind: TypeAlias = Literal[
    "world_change", "transmission", "expectation", "pricing", "regime_break"
]
NodeStatus: TypeAlias = Literal["confirmed", "hypothesis", "insufficient", "not_applicable"]
SlotPurpose: TypeAlias = Literal["position_timing", "explain_market_window"]
SupportRelation: TypeAlias = Literal["direct", "indirect", "context"]
BasisSource: TypeAlias = Literal[
    "after_close_calculation", "inherited_decision", "recomputed_without_basis"
]
InheritanceStatus: TypeAlias = Literal["not_applicable", "direct", "fallback", "unavailable"]
JudgmentReadStatus: TypeAlias = Literal[
    "available", "not_yet_produced", "no_judgment_for_target", "stale"
]
EvidenceAdmission: TypeAlias = Literal["ok", "partial", "failed"]
# 注意：与 JudgmentReadStatus 的 "available" 不同物。这里只表示「是否存在可用的失效条件」，
# 前者表示「研判读取是否成功」，两套词表各自独立，不可互相赋值。
InvalidationStatus: TypeAlias = Literal["available", "no_valid_invalidator"]
EvidenceKind: TypeAlias = Literal["news", "structured"]
# 现有 SourceRecord.quality 的语义（来源权威性），与 EvidenceAdmission 同名不同物。
SourceQuality: TypeAlias = Literal["high", "medium", "low"]

_PROFILES: tuple[str, ...] = ("market_insight", "rhythm_master")
_CASE_ID_RE = re.compile(r"^case_(\d{8})_(.+)$")

# V7 的具体性检查：只拦空泛词，不拦业务术语（plan §9-2）。
_REASON_MIN_LEN = 12
_VAGUE_REASON_WORDS: tuple[str, ...] = ("相关", "影响", "因为", "存在", "有关", "有影响")

# V13：相邻上一 slot。midday 回退 after_close 属于 fallback，不是 direct。
_PREV_SLOT: dict[str, str] = {
    "morning": "after_close",
    "midday": "morning",
    "tail": "midday",
}

# V14：仓位阶梯文案（与 rhythm_engine 的五档阶梯一致，见 rhythm_engine.py:34）。
# 用阶梯做「有档位」的判据，而不是另造一套降级白名单：
# 生产没有降级文案常量，白名单会在真实数据上误判。
POSITION_LADDER_TEXTS: dict[int, str] = {
    0: "空仓观望",
    1: "轻仓~三成",
    2: "五成~六成",
    3: "七成~八成",
    4: "八成~满仓",
}
POSITION_TEXT_PREFIX = "建议仓位："

# 任务 7：传导深度 flow 级的关键词闸门（配合模型自评，冲突时只降级不升级）。
# 2026-12-19 用户拍板扩词：保留原 11 词，补齐真实复盘链常用的资金流/成交表述
# （如 2026-12-10 链中的「资金净流入」「主力资金净流入234亿元、成交额放量17.29%」），
# 避免真实资金层传导因词表过窄被误降级为 mechanism。扩词只放宽关键词命中，
# 不改变「自评 true + 命中关键词 + 链 >= 3 环才判 flow、冲突只降不升」的规则。
FLOW_KEYWORDS: tuple[str, ...] = (
    "利率路径",
    "资金面",
    "流动性",
    "北向",
    "融资余额",
    "成交量",
    "止盈止损",
    "赎回",
    "仓位",
    "汇率",
    "期限利差",
    # ---- 2026-12-19 扩词 ----
    "净流入",
    "资金流入",
    "成交额",
    "换手率",
    "主力资金",
    "增量资金",
    "融资融券",
    "北向资金",
    "两融",
)

#: Q4 禁止精确百分比表述（"已反映 70%" / "已计入 65%" / "包含 65%" /
#: "已含 65%" / "定价 65%" / "price in 40%"）；故意不匹配"降息25bp"这类基点表达，
#: 也不匹配不含定价关键词的纯行情事实（如"成交额放大 39.69%"）。
_PRICING_PERCENT_RE = re.compile(
    r"(已计入|计入|包含|已含|已反映|反映了?|已定价|定价|price(?:d)?\s*in)"
    r"[^。；;\n]{0,8}\d+(?:\.\d+)?\s*%",
    re.IGNORECASE,
)

#: 旧缓存兼容：旧版 PricingDetail / PricingQuestionState 缺的新字段填明确缺口句。
_LEGACY_PRICING_NOT_PRICED_IN = "旧版数据未提供，无法判断未含内容"
_LEGACY_PRICING_REPRICING_TRIGGER = "旧版数据未提供，无法判断重定价触发条件"
_LEGACY_PRICING_SUBSTATE_MISSING = "旧版数据未提供重定价触发条件"


def has_flow_keyword(text: str) -> bool:
    """文本是否命中资金层关键词（纯函数，无副作用）。"""
    return any(keyword in text for keyword in FLOW_KEYWORDS)


def contains_precise_pricing_percentage(text: str) -> bool:
    """V19：文本是否含「定价类关键词 + 精确百分比」表述。"""
    return _PRICING_PERCENT_RE.search(text) is not None


def _effective_chain_length(chain: Sequence[str]) -> int:
    """有效环数：去掉首尾空白后非空的环才算一环。"""
    return sum(1 for item in chain if str(item).strip())


def _expected_transmission_depth(
    *,
    chain: Sequence[str],
    self_assessed: bool,
) -> Literal["fact", "mechanism", "flow"]:
    """四级规则的唯一实现：有效环数 < 3 最高 fact；flow 要关键词 + 自评同时成立。

    判定文本唯一来源是 ``" ".join(chain)``——与 ``TransmissionDepth`` validator 同口径，
    不存在额外 text 覆盖入口（避免 resolve 返回值无法通过自身校验的 API 陷阱）。
    """
    if _effective_chain_length(chain) < 3:
        return "fact"
    keyword_text = " ".join(str(item) for item in chain)
    if has_flow_keyword(keyword_text) and self_assessed:
        return "flow"
    return "mechanism"


# ---- 纯工具函数 ----


def _normalize_code(code: str) -> str:
    """subject.code 归一化：去空白 + 大写，不做交易所后缀处理。"""
    return code.strip().upper()


def build_case_id(profile: Profile, subject: SubjectRef, anchor_date: date, horizon: str) -> str:
    """构造 case_id：case_{YYYYMMDD}_{profile}_{subject.type}_{CODE}_{horizon}。"""
    return (
        f"case_{anchor_date:%Y%m%d}_{profile}_{subject.type}_"
        f"{_normalize_code(subject.code)}_{horizon}"
    )


def parse_case_id(case_id: str) -> dict[str, object]:
    """V1 的反向解析；与 build_case_id 互逆，解析失败抛 ValueError。"""
    matched = _CASE_ID_RE.match(case_id)
    if matched is None:
        raise ValueError(
            f"case_id 格式不合法：{case_id!r}，"
            "应形如 case_YYYYMMDD_<profile>_<subject_type>_<code>_<horizon>"
        )
    try:
        anchor_date = datetime.strptime(matched.group(1), "%Y%m%d").date()
    except ValueError as exc:
        raise ValueError(f"case_id 日期段不合法：{case_id!r}") from exc

    rest = matched.group(2)
    profile = next((p for p in _PROFILES if rest.startswith(p + "_")), None)
    if profile is None:
        raise ValueError(f"case_id 未包含已知 profile（{' / '.join(_PROFILES)}）：{case_id!r}")
    parts = rest[len(profile) + 1 :].split("_")
    if len(parts) < 3:
        raise ValueError(f"case_id 缺少 subject_type / code / horizon 段：{case_id!r}")
    subject_type, code, horizon = parts[0], "_".join(parts[1:-1]), parts[-1]
    if not subject_type or not code or not horizon:
        raise ValueError(f"case_id 含空段：{case_id!r}")
    return {
        "profile": profile,
        "subject_type": subject_type,
        "code": code,
        "anchor_date": anchor_date,
        "horizon": horizon,
    }


def reason_is_specific(reason: str) -> bool:
    """V7 的具体性检查：去空白后长度 ≥ 12 且不含空泛词。"""
    text = reason.strip()
    if len(text) < _REASON_MIN_LEN:
        return False
    return not any(word in text for word in _VAGUE_REASON_WORDS)


def _require_tz_aware(value: datetime | None, field: str) -> None:
    """时间截面必须带时区；只拒绝 naive，不做时区换算。"""
    if value is not None and value.tzinfo is None:
        raise ValueError(f"{field} 必须带时区（tzinfo），不能是 naive datetime")


def aggregate_children_status(children: list[NodeStatus]) -> NodeStatus:
    """spec §4.1 聚合规则的唯一实现（attribution 与 pricing 共用）。

    放在横切层供 ``domain.top_level.derive`` 复用：schemas 不能反向依赖 domain，
    所以聚合规则必须落在 schemas，derive 只做委托，避免两份规则漂移。
    """
    if not children:
        raise ValueError("聚合至少需要一个子状态")
    if all(c == "not_applicable" for c in children):
        return "not_applicable"
    if all(c in ("confirmed", "not_applicable") for c in children) and any(
        c == "confirmed" for c in children
    ):
        return "confirmed"
    if all(c in ("insufficient", "not_applicable") for c in children):
        return "insufficient"
    return "hypothesis"


# ---- 辅助模型 ----


class SubjectRef(BaseModel):
    """标的引用；type 为 market / sector / stock 等自由词，code 参与 case_id。

    type 不得含下划线（case_id 以 ``_`` 分段）；code 允许下划线，如 SW_801010。
    """

    model_config = ConfigDict(extra="forbid")

    type: str = Field(min_length=1)
    code: str = Field(min_length=1)
    name: str = ""


class ValidFor(BaseModel):
    """研判的时间有效性：面向哪个目标日、覆盖多长窗口。"""

    model_config = ConfigDict(extra="forbid")

    target_date: date
    horizon: str = Field(min_length=1)


class JudgmentRef(BaseModel):
    """slot 预期检查的研判引用。"""

    model_config = ConfigDict(extra="forbid")

    ref_id: str = Field(min_length=1)
    profile: Profile
    subject: SubjectRef
    anchor_date: date
    horizon: str = Field(min_length=1)
    valid_for: ValidFor


class JudgmentRead(BaseModel):
    """slot 实际读取结果；与 JudgmentRef 五元组逐字段一致。"""

    model_config = ConfigDict(extra="forbid")

    ref_id: str = Field(min_length=1)
    profile: Profile
    subject: SubjectRef
    anchor_date: date
    horizon: str = Field(min_length=1)
    valid_for: ValidFor
    status: JudgmentReadStatus
    judgment_id: str | None = None
    reason: str = ""

    @model_validator(mode="after")
    def _v5_status_fields(self) -> JudgmentRead:
        # V5：available ⇔ judgment_id 非空；其余三态 ⇔ judgment_id 为空且 reason 非空。
        if self.status == "available":
            if not self.judgment_id:
                raise ValueError("V5：status=available 时 judgment_id 必填")
        else:
            if self.judgment_id is not None:
                raise ValueError(f"V5：status={self.status} 时 judgment_id 必须为空")
            if not self.reason.strip():
                raise ValueError(f"V5：status={self.status} 时必须写明 reason")
        return self


class EvidenceSupport(BaseModel):
    """claim 与证据的支持关系说明。"""

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=1)
    relation: SupportRelation
    reason: str = ""


class PricingDetail(BaseModel):
    """Q4 定价三句话：已含什么 / 还没含什么 / 何时重新定价。

    旧缓存里的 ``market_reaction`` 等字段在 before 校验里迁移；
    新格式下三句都必填且非空，且禁止精确百分比（V19）。
    """

    model_config = ConfigDict(extra="forbid")

    priced_in: str = Field(min_length=1)
    not_priced_in: str = Field(min_length=1)
    repricing_trigger: str = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_pricing_detail(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            return data
        payload = dict(data)
        legacy_keys = ("market_reaction", "implied_conditions", "assumptions", "unrecognizable_reason")
        new_keys = ("priced_in", "not_priced_in", "repricing_trigger")
        # 只有「旧键存在且新键不齐」才走兼容迁移；新格式里显式空串仍要被 min_length=1 拒绝。
        is_legacy = any(key in payload for key in legacy_keys) and not all(
            key in payload for key in new_keys
        )
        if not is_legacy:
            return payload
        if "priced_in" not in payload and "market_reaction" in payload:
            payload["priced_in"] = payload.pop("market_reaction")
        for key in legacy_keys:
            payload.pop(key, None)
        if "not_priced_in" not in payload or not str(payload.get("not_priced_in") or "").strip():
            payload["not_priced_in"] = _LEGACY_PRICING_NOT_PRICED_IN
        if "repricing_trigger" not in payload or not str(
            payload.get("repricing_trigger") or ""
        ).strip():
            payload["repricing_trigger"] = _LEGACY_PRICING_REPRICING_TRIGGER
        return payload

    @model_validator(mode="after")
    def _v19_no_precise_percentage(self) -> PricingDetail:
        for field_name in ("priced_in", "not_priced_in", "repricing_trigger"):
            text = getattr(self, field_name)
            if not text.strip():
                raise ValueError(f"V17：PricingDetail.{field_name} 不能为空白")
            if contains_precise_pricing_percentage(text):
                raise ValueError(
                    f"V19：Q4 禁止精确百分比表述（{field_name} 命中）：{text!r}"
                )
        return self


class TransmissionDepth(BaseModel):
    """传导深度四级判定的契约对象（TB-3/TB-4/V17）。"""

    model_config = ConfigDict(extra="forbid")

    depth: Literal["fact", "mechanism", "flow"]
    self_assessed: bool
    chain: list[str]

    @model_validator(mode="after")
    def _v17_depth_matches_four_level_rule(self) -> TransmissionDepth:
        expected = _expected_transmission_depth(
            chain=self.chain, self_assessed=self.self_assessed
        )
        if self.depth != expected:
            raise ValueError(
                f"V17：transmission_depth.depth={self.depth} 与四级规则期望 {expected} 不一致"
                "（有效环数 < 3 最高 fact；flow 必须关键词 + 自评同时成立）"
            )
        return self


def resolve_transmission_depth(
    *,
    chain: Sequence[str],
    self_assessed: bool,
) -> tuple[TransmissionDepth, list[str]]:
    """按四级规则算最终 depth，并返回冲突降级 warning 文案列表。

    关键词检测文本固定为 ``" ".join(chain)``（与 ``TransmissionDepth`` validator
    同一口径；不再接受额外 text 参数，避免返回对象过不了自身校验）。
    最终 chain 保留原样（可含空白，有效环数按去空白后非空计算）。
    本函数不打印日志：调用方负责把 warnings 写进日志。
    """
    chain_list = [str(item) for item in chain]
    keyword_text = " ".join(chain_list)
    effective = _effective_chain_length(chain_list)
    keyword_hit = has_flow_keyword(keyword_text)
    warnings: list[str] = []
    if effective < 3:
        expected: Literal["fact", "mechanism", "flow"] = "fact"
        if self_assessed:
            warnings.append(
                "模型自评走到资金层，但传导链有效环节不足 3 环，按规则降级为 fact"
            )
        elif keyword_hit:
            warnings.append("命中资金面关键词，但传导链有效环节不足 3 环，按规则保持 fact")
    elif keyword_hit and self_assessed:
        expected = "flow"
    else:
        expected = "mechanism"
        if keyword_hit and not self_assessed:
            warnings.append("命中资金面关键词但模型未自评到资金层，按规则降级为 mechanism")
        elif self_assessed and not keyword_hit:
            warnings.append("模型自评为资金层但未命中资金面关键词，按规则降级为 mechanism")
    depth = TransmissionDepth(depth=expected, self_assessed=self_assessed, chain=chain_list)
    return depth, warnings


class InvalidIf(BaseModel):
    """结构化失效条件；必须带观察窗口与验证日。"""

    model_config = ConfigDict(extra="forbid")

    condition: str = Field(min_length=1)
    window: str = Field(min_length=1)
    verify_at: date


class QuestionState(BaseModel):
    """单个五问状态；transmission 可携带传导深度（V17 限定）。"""

    model_config = ConfigDict(extra="forbid")

    status: NodeStatus
    claims: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    transmission_depth: TransmissionDepth | None = None


def _child_status(value: object) -> object:
    if isinstance(value, Mapping):
        return value.get("status")
    return getattr(value, "status", None)


class PricingQuestionState(BaseModel):
    """pricing 复合问题：已含 / 未含 / 何时重定价 三个子状态。"""

    model_config = ConfigDict(extra="forbid")

    status: NodeStatus
    priced_in: QuestionState
    not_priced_in: QuestionState
    repricing_trigger: QuestionState

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_pricing_state(cls, data: object) -> object:
        if not isinstance(data, Mapping):
            return data
        payload = dict(data)
        legacy_keys = ("market_reaction", "implied_conditions")
        new_keys = ("priced_in", "not_priced_in", "repricing_trigger")
        is_legacy = any(key in payload for key in legacy_keys) and not all(
            key in payload for key in new_keys
        )
        if not is_legacy:
            return payload
        if "priced_in" not in payload and "market_reaction" in payload:
            payload["priced_in"] = payload.pop("market_reaction")
        if "not_priced_in" not in payload and "implied_conditions" in payload:
            payload["not_priced_in"] = payload.pop("implied_conditions")
        for key in legacy_keys:
            payload.pop(key, None)
        if "repricing_trigger" not in payload:
            payload["repricing_trigger"] = {
                "status": "insufficient",
                "claims": [],
                "missing": [_LEGACY_PRICING_SUBSTATE_MISSING],
            }
        # 旧版外层只聚合两个子状态；补齐第三个子状态后需要按新规则重算，
        # 否则旧缓存反序列化会撞 V10。
        statuses = [_child_status(payload.get(key)) for key in new_keys]
        if all(isinstance(item, str) for item in statuses):
            payload["status"] = aggregate_children_status(statuses)  # type: ignore[arg-type]
        return payload

    @model_validator(mode="after")
    def _v10_aggregate_status(self) -> PricingQuestionState:
        # V10：外层 status 必须等于三个子状态的聚合结果。
        expected = aggregate_children_status(
            [
                self.priced_in.status,
                self.not_priced_in.status,
                self.repricing_trigger.status,
            ]
        )
        if self.status != expected:
            raise ValueError(
                f"V10：pricing.status={self.status} 与子状态聚合结果 {expected} 不一致"
            )
        return self

    @model_validator(mode="after")
    def _v17_substates_non_empty(self) -> PricingQuestionState:
        # V17（TB-5）：三维度每个都必须给出 claims 或 missing；非 insufficient 必须有 claims。
        for name in ("priced_in", "not_priced_in", "repricing_trigger"):
            state = getattr(self, name)
            if not state.claims and not [item for item in state.missing if item.strip()]:
                raise ValueError(f"V17：pricing.{name} 必须至少给出 claims 或 missing，不能是空壳")
            if state.status != "insufficient" and not state.claims:
                raise ValueError(
                    f"V17：pricing.{name} 的 status={state.status} 时 claims 必须非空"
                )
        return self


class SectionState(BaseModel):
    """四块页面投影之一。"""

    model_config = ConfigDict(extra="forbid")

    status: NodeStatus
    questions: list[QuestionKind]
    claims: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)


class ConflictEntry(BaseModel):
    """研判内部的分歧记录。"""

    model_config = ConfigDict(extra="forbid")

    kind: str = Field(min_length=1)
    parties: list[str] = Field(min_length=1)
    resolution: str = Field(min_length=1)
    reason: str = ""


class BranchEntry(BaseModel):
    """节奏 decision 的条件分支；verify_at 只验证分支本身。"""

    model_config = ConfigDict(extra="forbid")

    branch_id: str = Field(min_length=1)
    condition: str = Field(min_length=1)
    window: str = Field(min_length=1)
    verify_at: date


# ---- 六个信封 ----


class CaseEnvelope(BaseModel):
    """case：能力 profile + 基准对象/日期 + 期限；不带 as_of。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    profile: Profile
    subject: SubjectRef
    anchor_date: date
    horizon: str = Field(min_length=1)
    baseline: str
    trigger: str
    created_at: datetime

    @model_validator(mode="after")
    def _v1_case_id_roundtrip(self) -> CaseEnvelope:
        _require_tz_aware(self.created_at, "created_at")
        expected = build_case_id(self.profile, self.subject, self.anchor_date, self.horizon)
        if self.case_id != expected:
            raise ValueError(
                f"V1：case_id 与 (profile, subject, anchor_date, horizon) 不一致，"
                f"期望 {expected}，实际 {self.case_id}"
            )
        parsed = parse_case_id(self.case_id)
        if (
            parsed["profile"] != self.profile
            or parsed["subject_type"] != self.subject.type
            or parsed["code"] != _normalize_code(self.subject.code)
            or parsed["anchor_date"] != self.anchor_date
            or parsed["horizon"] != self.horizon
        ):
            raise ValueError(f"V1：case_id 无法反向解析为当前字段，实际 {self.case_id}")
        return self


class SlotEnvelope(BaseModel):
    """slot：一次运行 = 一个时间截面（run_date / as_of / data_cutoff / 读到了什么）。"""

    model_config = ConfigDict(extra="forbid")

    case_id: str = Field(min_length=1)
    slot: SlotName
    run_date: date
    target_date: date
    as_of: datetime
    started_at: datetime
    backfilled: bool = False
    data_cutoff: datetime
    purpose: SlotPurpose
    market_window_end: datetime | None = None
    expected_judgment_refs: list[JudgmentRef] = Field(default_factory=list)
    # 本次运行实际读到的 judgment 版本（judgment_id）；时间约束由 P1 存储投影校验。
    available_judgments: list[str] = Field(default_factory=list)
    judgment_reads: list[JudgmentRead] = Field(default_factory=list)
    rerun_count: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def _v2_market_window(self) -> SlotEnvelope:
        # V2：position_timing 不得带行情窗口；explain_market_window 必须带。
        _require_tz_aware(self.as_of, "as_of")
        _require_tz_aware(self.started_at, "started_at")
        _require_tz_aware(self.data_cutoff, "data_cutoff")
        _require_tz_aware(self.market_window_end, "market_window_end")
        if self.purpose == "position_timing" and self.market_window_end is not None:
            raise ValueError("V2：purpose=position_timing 时 market_window_end 必须为 None")
        if self.purpose == "explain_market_window" and self.market_window_end is None:
            raise ValueError("V2：purpose=explain_market_window 时 market_window_end 必填")
        return self

    @model_validator(mode="after")
    def _v3_ref_ids_unique(self) -> SlotEnvelope:
        # V3：同一 slot 内 ref_id 唯一。
        ref_ids = [ref.ref_id for ref in self.expected_judgment_refs]
        if len(ref_ids) != len(set(ref_ids)):
            raise ValueError("V3：expected_judgment_refs 的 ref_id 必须唯一")
        return self

    @model_validator(mode="after")
    def _v4_reads_match_refs(self) -> SlotEnvelope:
        # V4：每条 expected ref 恰好一条 read，且五元组逐字段一致。
        refs = self.expected_judgment_refs
        reads = self.judgment_reads
        if len(reads) != len(refs):
            raise ValueError(
                f"V4：judgment_reads 数量（{len(reads)}）必须等于 "
                f"expected_judgment_refs 数量（{len(refs)}）"
            )
        ref_by_id = {ref.ref_id: ref for ref in refs}
        read_by_id = {read.ref_id: read for read in reads}
        if set(ref_by_id) != set(read_by_id):
            raise ValueError("V4：judgment_reads 的 ref_id 集合必须与 expected_judgment_refs 相等")
        for ref_id, ref in ref_by_id.items():
            read = read_by_id[ref_id]
            if (
                read.profile != ref.profile
                or read.subject != ref.subject
                or read.anchor_date != ref.anchor_date
                or read.horizon != ref.horizon
                or read.valid_for != ref.valid_for
            ):
                raise ValueError(
                    f"V4：judgment_reads[{ref_id}] 的 "
                    "profile/subject/anchor_date/horizon/valid_for 必须与引用一致"
                )
        return self

    @model_validator(mode="after")
    def _v15_after_close_consumes_no_judgment(self) -> SlotEnvelope:
        # V15：P0 的 after_close 仓位时点明确不消费研判，空集是断言不是「未生成」。
        if self.slot == "after_close" and self.purpose == "position_timing":
            if self.expected_judgment_refs or self.judgment_reads:
                raise ValueError(
                    "V15：slot=after_close 且 purpose=position_timing 时 "
                    "expected_judgment_refs 与 judgment_reads 必须都为空"
                )
        return self


class ClaimEnvelope(BaseModel):
    """claim：一条可核验的判断，挂在五问之一。"""

    model_config = ConfigDict(extra="forbid")

    claim_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    slot: SlotName
    question: QuestionKind
    statement: str = Field(min_length=1)
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_support: list[EvidenceSupport] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    alternative_explanations: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    pricing_detail: PricingDetail | None = None
    invalid_if: list[InvalidIf] = Field(default_factory=list)
    invalidation_status: InvalidationStatus
    status: NodeStatus
    produced_by: str = Field(min_length=1)

    @model_validator(mode="after")
    def _v6_evidence_support_bijection(self) -> ClaimEnvelope:
        # V6：每个 evidence_id 有且仅有一条支持说明。
        support_ids = [support.evidence_id for support in self.evidence_support]
        if len(support_ids) != len(set(support_ids)):
            raise ValueError("V6：evidence_support 中同一 evidence_id 只能出现一次")
        if set(support_ids) != set(self.evidence_ids):
            raise ValueError("V6：evidence_ids 与 evidence_support.evidence_id 集合必须相等")
        return self

    @model_validator(mode="after")
    def _v7_confirmed_requires_direct_specific_support(self) -> ClaimEnvelope:
        # V7：confirmed 至少一条 direct 且 reason 具体。
        if self.status == "confirmed":
            has_direct = any(
                support.relation == "direct" and reason_is_specific(support.reason)
                for support in self.evidence_support
            )
            if not has_direct:
                raise ValueError(
                    "V7：status=confirmed 时至少需要一条 relation=direct 且 reason "
                    "具体说明支持关系的证据"
                )
        return self

    @model_validator(mode="after")
    def _v18_pricing_claim_requires_detail(self) -> ClaimEnvelope:
        # V18：pricing claim 必须带三句 PricingDetail（内部再校验非空与 V19）。
        if self.question == "pricing" and self.pricing_detail is None:
            raise ValueError("V18：question=pricing 时 pricing_detail 必填（已含/未含/何时重定价）")
        return self


class JudgmentEnvelope(BaseModel):
    """judgment：研判账本（结论 + 五问/四块投影 + 分歧 + 失效条件）。"""

    model_config = ConfigDict(extra="forbid")

    judgment_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    slot: SlotName
    as_of: datetime
    data_cutoff: datetime
    valid_for: ValidFor
    thesis: str = Field(min_length=1)
    claims: list[str] = Field(default_factory=list)
    counter_evidence: list[str] = Field(default_factory=list)
    conflicts: list[ConflictEntry] = Field(default_factory=list)
    # 行情上下文（F1）：随研判携带但不参与五问断言，内容不做语义校验（plan §3.1）。
    market_move: dict[str, Any] | None = None
    questions: dict[str, QuestionState | PricingQuestionState]
    sections: dict[str, SectionState]
    attribution_status: NodeStatus
    invalidation_conditions: list[InvalidIf] = Field(default_factory=list)
    invalidation_status: InvalidationStatus
    verify_at: date

    @model_validator(mode="after")
    def _v8_questions_sections_keys(self) -> JudgmentEnvelope:
        # V8：五问 key 与四块 section key 齐全；attribution 必须投影前两问。
        _require_tz_aware(self.as_of, "as_of")
        _require_tz_aware(self.data_cutoff, "data_cutoff")
        required_questions = {
            "world_change",
            "transmission",
            "expectation",
            "pricing",
            "regime_break",
        }
        if set(self.questions) != required_questions:
            raise ValueError(
                "V8：questions 必须且只能包含 world_change / transmission / "
                f"expectation / pricing / regime_break，实际 {sorted(self.questions)}"
            )
        required_sections = {"attribution", "expectation", "pricing", "regime_break"}
        if set(self.sections) != required_sections:
            raise ValueError(
                "V8：sections 必须且只能包含 attribution / expectation / pricing / "
                f"regime_break，实际 {sorted(self.sections)}"
            )
        if self.sections["attribution"].questions != ["world_change", "transmission"]:
            raise ValueError(
                'V8：sections.attribution.questions 必须是 ["world_change", "transmission"]'
            )
        return self

    @model_validator(mode="after")
    def _v9_attribution_status_aligned(self) -> JudgmentEnvelope:
        # V9：双字段不得静默漂移。
        if self.sections["attribution"].status != self.attribution_status:
            raise ValueError(
                "V9：attribution_status 必须等于 sections.attribution.status，"
                f"实际 {self.attribution_status} != "
                f"{self.sections['attribution'].status}"
            )
        return self

    @model_validator(mode="after")
    def _v10_pricing_is_composite(self) -> JudgmentEnvelope:
        # V10（结构部分）：pricing 必须带三句复合状态。
        if not isinstance(self.questions["pricing"], PricingQuestionState):
            raise ValueError(
                "V10：questions.pricing 必须是复合状态，包含 priced_in / not_priced_in / "
                "repricing_trigger 三个子状态"
            )
        return self

    @model_validator(mode="after")
    def _v11_expectation_missing(self) -> JudgmentEnvelope:
        # V11（TB-1）：不可判时必须说明缺什么；不适用时必须说明理由。
        expectation = self.questions["expectation"]
        if not isinstance(expectation, QuestionState):
            raise ValueError("V11：questions.expectation 必须是普通 QuestionState")
        if expectation.status == "insufficient" and not expectation.missing:
            raise ValueError("V11：expectation.status=insufficient 时 missing 必须非空")
        if expectation.status == "not_applicable" and not expectation.missing:
            raise ValueError("V11：expectation.status=not_applicable 时 missing 必须说明适用性理由")
        for key, state in self.questions.items():
            if key in ("expectation", "pricing"):
                continue
            if not isinstance(state, QuestionState):
                continue
            if state.status == "insufficient" and not state.missing:
                raise ValueError(f"V11：{key}.status=insufficient 时 missing 必须非空")
        # V11 对 Q4 三个子状态同样成立（TB-1 闭环）：不可判/不适用必须说明缺口/理由。
        pricing = self.questions["pricing"]
        if isinstance(pricing, PricingQuestionState):
            for name in ("priced_in", "not_priced_in", "repricing_trigger"):
                substate = getattr(pricing, name)
                has_reason = any(str(item).strip() for item in substate.missing)
                if substate.status == "insufficient" and not has_reason:
                    raise ValueError(
                        f"V11：pricing.{name}.status=insufficient 时 missing 必须非空"
                    )
                if substate.status == "not_applicable" and not has_reason:
                    raise ValueError(
                        f"V11：pricing.{name}.status=not_applicable 时 missing 必须说明适用性理由"
                    )
        return self

    @model_validator(mode="after")
    def _v17_transmission_depth_scope(self) -> JudgmentEnvelope:
        # V17：transmission_depth 只允许挂在 questions.transmission。
        for key, state in self.questions.items():
            if isinstance(state, QuestionState) and state.transmission_depth is not None:
                if key != "transmission":
                    raise ValueError(
                        f"V17：只有 questions.transmission 可以携带 transmission_depth，"
                        f"实际出现在 {key}"
                    )
        return self


class DecisionEnvelope(BaseModel):
    """decision：节奏决策账本；position_index 是唯一档位来源。"""

    model_config = ConfigDict(extra="forbid")

    decision_id: str = Field(min_length=1)
    case_id: str = Field(min_length=1)
    slot: SlotName
    run_date: date
    target_date: date
    kind: Literal["position"] = "position"
    position_index: int | None = Field(default=None, ge=0, le=4)
    position_text: str = Field(min_length=1)
    basis_decision_id: str | None = None
    basis_slot: SlotName | None = None
    basis_source: BasisSource
    inheritance_status: InheritanceStatus
    chain: dict[str, Any] = Field(default_factory=dict)
    ledger: dict[str, Any] = Field(default_factory=dict)
    branches: list[BranchEntry] = Field(default_factory=list)
    referenced_judgments: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _v12_basis_source(self) -> DecisionEnvelope:
        # V12：after_close_calculation 只属于 after_close 且不继承。
        if self.basis_source == "after_close_calculation":
            if self.slot != "after_close" or self.inheritance_status != "not_applicable":
                raise ValueError(
                    "V12：basis_source=after_close_calculation 仅适用于 "
                    "slot=after_close 且 inheritance_status=not_applicable"
                )
        elif self.slot == "after_close" and self.inheritance_status == "not_applicable":
            raise ValueError(
                "V12：slot=after_close 且 inheritance_status=not_applicable 时 "
                "basis_source 必须是 after_close_calculation"
            )
        return self

    @model_validator(mode="after")
    def _v13_inheritance(self) -> DecisionEnvelope:
        # V13：direct ⇔ 相邻上一 slot；fallback ⇔ 非相邻来源；unavailable ⇔ 无 basis。
        prev_slot = _PREV_SLOT.get(self.slot)
        has_basis = self.basis_decision_id is not None
        if self.inheritance_status == "not_applicable":
            if has_basis or self.basis_slot is not None:
                raise ValueError(
                    "V13：inheritance_status=not_applicable 时 "
                    "basis_decision_id 与 basis_slot 必须都为空"
                )
        elif self.inheritance_status == "direct":
            if not has_basis:
                raise ValueError("V13：inheritance_status=direct 时 basis_decision_id 必填")
            if prev_slot is None:
                raise ValueError(f"V13：slot={self.slot} 没有相邻上一 slot，不能标记 direct")
            if self.basis_slot != prev_slot:
                raise ValueError(
                    f"V13：inheritance_status=direct 时 basis_slot 必须是相邻的 {prev_slot}"
                )
        elif self.inheritance_status == "fallback":
            if not has_basis:
                raise ValueError("V13：inheritance_status=fallback 时 basis_decision_id 必填")
            if self.basis_slot is None:
                raise ValueError("V13：inheritance_status=fallback 时 basis_slot 必填")
            if prev_slot is None:
                raise ValueError(f"V13：slot={self.slot} 没有更早的 slot，不能标记 fallback")
            if self.basis_slot == self.slot:
                raise ValueError("V13：fallback 的 basis_slot 不能是当前 slot")
            if self.basis_slot == prev_slot:
                raise ValueError("V13：basis_slot 是相邻上一 slot，应标记 direct 而不是 fallback")
        else:  # unavailable
            if has_basis or self.basis_slot is not None:
                raise ValueError(
                    "V13：inheritance_status=unavailable 时 "
                    "basis_decision_id 与 basis_slot 必须都为空"
                )
        return self

    @model_validator(mode="after")
    def _v14_position_text(self) -> DecisionEnvelope:
        # V14：有档位 ⇔ 文案等于该档阶梯（允许带「建议仓位：」前缀）；
        # 无档位 ⇔ 文案不得是任一阶梯，避免拿降级文案冒充有效档位。
        ladder_text = (
            POSITION_LADDER_TEXTS.get(self.position_index)
            if self.position_index is not None
            else None
        )
        is_ladder = self.position_text == ladder_text or (
            ladder_text is not None and self.position_text == f"{POSITION_TEXT_PREFIX}{ladder_text}"
        )
        if self.position_index is not None and not is_ladder:
            raise ValueError(
                f"V14：position_index={self.position_index} 时 position_text 必须为"
                f"「{ladder_text}」或带前缀形式，实际为「{self.position_text}」"
            )
        if self.position_index is None and (
            self.position_text in POSITION_LADDER_TEXTS.values()
            or any(
                self.position_text == f"{POSITION_TEXT_PREFIX}{t}"
                for t in POSITION_LADDER_TEXTS.values()
            )
        ):
            raise ValueError("V14：position_index 为空时 position_text 不得使用仓位阶梯文案")
        return self


class EvidenceEnvelope(BaseModel):
    """证据信封：承载 spec §5 的来源、时间口径与准入状态。

    ``admission`` 是准入状态（ok/partial/failed）；
    ``source_quality`` 承载现有 ``SourceRecord.quality`` 的来源权威性（high/medium/low）。
    两者同名不同物，不可混用。
    """

    model_config = ConfigDict(extra="forbid")

    evidence_id: str = Field(min_length=1)
    kind: EvidenceKind
    source: str = Field(min_length=1)
    source_ref: str | None = None
    # 正文与标题只做留痕，不参与任何校验；缺省空串兼容仅有来源标识的证据。
    title: str = ""
    content: str = ""
    occurred_at: datetime | None = None
    published_at: datetime | None = None
    observed_at: datetime | None = None
    fetched_at: datetime
    admission: EvidenceAdmission
    source_quality: SourceQuality | None = None

    @model_validator(mode="after")
    def _require_tz(self) -> EvidenceEnvelope:
        _require_tz_aware(self.occurred_at, "occurred_at")
        _require_tz_aware(self.published_at, "published_at")
        _require_tz_aware(self.observed_at, "observed_at")
        _require_tz_aware(self.fetched_at, "fetched_at")
        return self


def validate_claim_evidence(
    claim: ClaimEnvelope, evidence_by_id: Mapping[str, EvidenceEnvelope]
) -> None:
    """V16（跨信封）：claim 引用的证据必须满足准入与时间口径。

    - 任何证据 ``admission=failed`` 都不得出现在 ``evidence_support``；
    - ``status=confirmed`` 时，消息类证据必须有 ``published_at``、
      结构化类证据必须有 ``observed_at``。
    """
    cited = [support.evidence_id for support in claim.evidence_support]
    missing = [eid for eid in cited if eid not in evidence_by_id]
    if missing:
        raise ValueError(f"V16：evidence_support 引用了未知 evidence_id：{missing}")
    failed = [eid for eid in cited if evidence_by_id[eid].admission == "failed"]
    if failed:
        raise ValueError(f"V16：admission=failed 的证据不得进入 evidence_support：{failed}")
    if claim.status != "confirmed":
        return
    # spec §5：admission=partial 限制状态上限，不得支撑 confirmed。
    not_ok = [eid for eid in cited if evidence_by_id[eid].admission != "ok"]
    if not_ok:
        raise ValueError(f"V16：confirmed claim 不得引用 admission 非 ok 的证据：{not_ok}")
    for evidence_id in cited:
        evidence = evidence_by_id[evidence_id]
        if evidence.kind == "news" and evidence.published_at is None:
            raise ValueError(f"V16：confirmed claim 的消息类证据 {evidence_id} 缺 published_at")
        if evidence.kind == "structured" and evidence.observed_at is None:
            raise ValueError(f"V16：confirmed claim 的结构化证据 {evidence_id} 缺 observed_at")
