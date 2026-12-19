"""预测能力执行服务 — 影响持续性推演。

独立可复用推理包：输入溯源结果 + 事实快照，输出 PredictionResult（含到期日）。
大盘溯源（review）内联调用；个股溯源/事件传导后续接入同一入口。
PR-A/T3：run_predict 返回状态化契约（ok/gate_skipped/llm_failed/parse_failed），
失败原因可区分，不再静默返回 None；另提供 predict_from_trace 独立执行入口
（缓存直读 → DB 重建 → trade_date 校验 → run_predict → 落库）。

P2 越年裁决（2026-08-14）：到期日不再因 chinese_calendar 覆盖（2004-2026）越年而整条
失败——改为逐档容错，越年档按「周末+已发布节假日(HOLIDAYS_EXTRA)」近似计算并显式标记
approximate（wire 键 due_dates_approximate），其余档精确。理由：验证器对照扫描日单日
符号（低信噪比），精确日历无统计增益；越年显式标注优于整条 skipped（预判功能停产）。
"""

import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Literal, cast

import chinese_calendar  # type: ignore[import-untyped]  # 覆盖 2004-2026，与 utils/date.py 同源
import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI

from aistock_agent.config import settings
from aistock_agent.domain.prediction.prediction_targets import (
    resolve_index_or_stock_code,
    resolve_sector_target,
)
from aistock_agent.domain.sector.sector_target import sector_target_from_resolved
from aistock_agent.domain.target_profile import make_target
from aistock_agent.memory.cache.cache import get_cached_review
from aistock_agent.model.llm import (
    get_deep_think,
    get_quick_think,
    with_chat_structured_output,
)
from aistock_agent.prompts.workers.prediction import (
    PREDICTION_CHAT_PROMPT,
    PREDICTION_FORESIGHT_PROMPT,
    PREDICTION_PROMPT,
)
from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.lineage import extract_judgment_id
from aistock_agent.research.relation_selector import JudgmentSnapshot, select_relation
from aistock_agent.schemas.lineage import (
    ConfidenceLevel,
    JudgmentLineage,
    JudgmentRelation,
    make_judgment_id,
)
from aistock_agent.schemas.market_trace import (
    DataReadiness,
    MarketTraceResult,
    MarketTraceSnapshot,
    PhenomenonDiscoveryResult,
    ReviewArtifact,
)
from aistock_agent.schemas.prediction import OmittedHorizon, PredictionHorizon, PredictionResult
from aistock_agent.schemas.target import Target
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.utils.date import add_trading_days

logger = structlog.get_logger()

# horizon → 到期交易日偏移（确定性计算，LLM 不输出日期）
HORIZON_TRADING_DAY_OFFSETS: dict[str, int] = {
    "short": 5,
    "mid": 20,
    "long": 120,
}

# 预测结构化输出 max_tokens（2026-09-03：quick 默认 2000 下 deepseek thinking
# 占满 reasoning 后输出被截断 → 对齐 review 事故处理：加大 + 禁用 thinking）
_PREDICTION_MAX_TOKENS = 4000

# skipped 落库默认文案（gate_skipped 的 reason 为空时兜底）
_DEFAULT_SKIP_REASON = "prediction skipped"

# 代码围栏剥离 — 防御 LLM 可能包裹的 ```json ... ```
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)

# LLM 常见多余键（PredictionResult extra="forbid" 下会导致校验失败）
_EXTRA_KEYS_TO_DROP = (
    "thinking",
    "analysis",
    "reasoning",
    "thoughts",
    "thought",
    "explanation",
)


class TraceUnavailableError(Exception):
    """溯源数据不可用（缓存与 DB 均无法重建 trace，或 snapshot trade_date 不匹配）。"""


@dataclass(frozen=True)
class PredictionRunResult:
    """预测执行结果：状态 + 预测工件 + 各档位到期交易日 + 原因 + 近似档标记。

    状态语义（S2 契约）：
    - ok：prediction + due_dates 完整产出（越年档降级为近似并记入 approximate_horizons）；
    - gate_skipped：attribution_status 门禁未过（prediction/due_dates 为空）；
    - llm_failed：LLM 调用异常（瞬时失败，可重试）；
    - parse_failed：载荷解析/校验失败（不可重试，属 LLM 输出质量问题）。
    """

    status: Literal["ok", "gate_skipped", "llm_failed", "parse_failed"]
    prediction: PredictionResult | None = None
    due_dates: dict[str, str] = field(default_factory=dict)  # {horizon: YYYY-MM-DD}
    approximate_horizons: list[str] = field(default_factory=list)  # 越年近似档位名列表
    reason: str = ""


def _strip_code_fences(text: str) -> str:
    m = _CODE_FENCE_RE.match(text.strip())
    if m:
        return m.group(1).strip()
    return text.strip()


def _extract_first_json_object(text: str) -> dict[str, object] | None:
    """扫描文本提取第一个平衡的 JSON 对象；失败返回 None（兜底，主路径不依赖）。"""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[start : i + 1])
                    return parsed if isinstance(parsed, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


def _coerce_prediction_payload(raw_text: str) -> dict[str, object]:
    """LLM 原始输出 → 可校验 dict：剥离围栏、提取 JSON、剔除多余键、兜底 schema_version。"""
    text = _strip_code_fences(raw_text).strip()
    data: object | None = None
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
    if data is None:
        data = _extract_first_json_object(text)
    if not isinstance(data, dict):
        raise ValueError("prediction output is not a JSON object")
    for key in _EXTRA_KEYS_TO_DROP:
        data.pop(key, None)
    # 双保险：防御 LLM 漏 schema_version（834ddf9 之外再兜底）；升 3.0 同步（Spec A §3.3）
    data.setdefault("schema_version", "3.0")
    return data


def _repair_llm_target_internal_id(payload: dict[str, object]) -> dict[str, object]:
    """LLM 结构化 target 兜底：补 internal_id/code（Target 顶层必填，2026-09-02 实盘验证）。

    大盘/统一预判入口 LLM 常输出 {kind, code, name} 而缺 internal_id（Target 画像 key），
    schema 收紧后 model_validate 直接 parse_failed（服务器 8.27 复现：index target
    缺 internal_id）。用 make_target(name) 归一补 internal_id/code（index/sector/stock）；
    归一失败不改动 → 交给 model_validate 的 parse_failed 兜底（不编造）。
    """
    raw = payload.get("target")
    if not isinstance(raw, dict):
        return payload
    if raw.get("internal_id"):
        return payload
    name = str(raw.get("name") or "")
    resolved = make_target(name) if name else None
    if resolved is not None:
        target = {**raw, "internal_id": resolved.internal_id}
        raw_code = raw.get("code")
        # code 缺失或为 6 位裸码时统一为带后缀 ts_code（数据卫生：内部 code 不带裸码）
        if (not raw_code or (isinstance(raw_code, str) and "." not in raw_code)) and resolved.code:
            target["code"] = resolved.code
        return {**payload, "target": target}
    return payload


# ---- 预见输出形状确定性归一化（2026-12-19 生产 parse_failed 事故双保险）----
# 与 schemas/prediction.py 的 PredictionAnchor/PredictionMetric/PredictionDirection/
# PredictionAnchorOp 白名单同步；LLM 自由发挥（anchor 写成字符串、window 写成
# "5个交易日"）时在这里确定性兜底，避免单条坏字段让整份预测 parse_failed。
_ANCHOR_HORIZONS: frozenset[str] = frozenset({"short", "mid", "long"})
_ANCHOR_METRICS: frozenset[str] = frozenset(
    {
        "close",
        "high",
        "low",
        "volume",
        "index_close",
        "amount",
        "ma20",
        "ma60",
        "prior_low",
        "prior_high",
        "today_open",
        "today_high",
        "today_low",
    }
)
_ANCHOR_DIRECTIONS: frozenset[str] = frozenset({"bullish", "bearish", "neutral"})
_ANCHOR_OPS: frozenset[str] = frozenset(
    {"gte", "lte", "above", "below", "cross_above", "cross_below"}
)
_CONDITION_KEYS: frozenset[str] = frozenset(
    {"condition", "label", "scenario", "anchor", "keywords", "scenario_keywords"}
)
_INT_PATTERN = re.compile(r"\d+")


def _coerce_risk_window(value: object) -> int | None:
    """risks[].window 归一：数字字符串提取第一个整数，已有 int 保留，其余 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        matched = _INT_PATTERN.search(value)
        return int(matched.group(0)) if matched else None
    return None


def _coerce_risk_snapshot_value(value: object) -> float | None:
    """risks[].snapshot_value 安全归一：数值/数字字符串转 float，其余 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            return None
    return None


def _normalize_condition_anchor(raw: Mapping[str, object]) -> dict[str, object] | None:
    """把 LLM anchor 映射清洗为 PredictionAnchor 合法形状；缺可量化阈值返回 None。

    - 只保留 PredictionAnchor 允许的字段，剔除多余键（extra=forbid）；
    - threshold 数值转字符串，缺失/空白/非法类型 → None（不编造，交由调用方丢弃该条）；
    - horizon/metric/direction 非法值按保守默认兜底。
    """
    raw_threshold = raw.get("threshold")
    if isinstance(raw_threshold, bool):
        return None
    if isinstance(raw_threshold, int | float):
        threshold = str(raw_threshold)
    elif isinstance(raw_threshold, str):
        threshold = raw_threshold.strip()
    else:
        return None
    if not threshold:
        return None

    raw_horizon = raw.get("horizon")
    horizon = (
        raw_horizon
        if isinstance(raw_horizon, str) and raw_horizon in _ANCHOR_HORIZONS
        else "short"
    )
    raw_metric = raw.get("metric")
    metric = (
        raw_metric
        if isinstance(raw_metric, str) and raw_metric in _ANCHOR_METRICS
        else "index_close"
    )
    raw_direction = raw.get("direction")
    direction = (
        raw_direction
        if isinstance(raw_direction, str) and raw_direction in _ANCHOR_DIRECTIONS
        else "neutral"
    )
    anchor: dict[str, object] = {
        "horizon": horizon,
        "threshold": threshold,
        "metric": metric,
        "direction": direction,
    }
    raw_event_ref = raw.get("event_ref")
    if isinstance(raw_event_ref, str) and raw_event_ref.strip():
        anchor["event_ref"] = raw_event_ref.strip()
    raw_op = raw.get("op")
    if isinstance(raw_op, str) and raw_op in _ANCHOR_OPS:
        anchor["op"] = raw_op
    raw_level = raw.get("level")
    if isinstance(raw_level, int | float) and not isinstance(raw_level, bool):
        anchor["level"] = float(raw_level)
    elif isinstance(raw_level, str):
        try:
            anchor["level"] = float(raw_level.strip())
        except ValueError:
            pass
    return anchor


def _normalize_prediction_condition(
    raw_item: object, *, index: int
) -> dict[str, object] | None:
    """清洗单条 condition；坏条目记 ``prediction_condition_dropped`` 并返回 None。"""
    if not isinstance(raw_item, Mapping):
        logger.warning(
            "prediction_condition_dropped", index=index, reason="not_object"
        )
        return None
    condition = raw_item.get("condition")
    if not isinstance(condition, str) or not condition.strip():
        logger.warning(
            "prediction_condition_dropped", index=index, reason="missing_condition"
        )
        return None
    scenario = raw_item.get("scenario")
    if not isinstance(scenario, str) or not scenario.strip():
        logger.warning(
            "prediction_condition_dropped", index=index, reason="missing_scenario"
        )
        return None
    raw_anchor = raw_item.get("anchor")
    if not isinstance(raw_anchor, Mapping):
        # 真实失败样例：anchor 是描述字符串；不编造阈值，整条丢弃。
        logger.warning(
            "prediction_condition_dropped", index=index, reason="anchor_not_object"
        )
        return None
    anchor = _normalize_condition_anchor(raw_anchor)
    if anchor is None:
        logger.warning(
            "prediction_condition_dropped",
            index=index,
            reason="anchor_missing_threshold",
        )
        return None
    normalized: dict[str, object] = {
        "condition": condition,
        "scenario": scenario,
        "anchor": anchor,
    }
    raw_label = raw_item.get("label")
    if isinstance(raw_label, str):
        normalized["label"] = raw_label
    for key in ("keywords", "scenario_keywords"):
        if key not in raw_item:
            continue
        raw_list = raw_item.get(key)
        if isinstance(raw_list, list):
            normalized[key] = [item for item in raw_list if isinstance(item, str)]
    # 只保留 PredictionCondition 允许的键，避免 extra=forbid 因多余键整份失败
    return {key: value for key, value in normalized.items() if key in _CONDITION_KEYS}


def _normalize_prediction_payload_shapes(
    payload: dict[str, object],
) -> dict[str, object]:
    """预见/预测 LLM 载荷形状归一化（纯函数，返回新 dict，不改原对象）。

    - ``risks[].window``：数字字符串（"5个交易日"/"5日"/"3"）提取首个整数；
      已有 int 保留；无法提取/其他类型 → None；``snapshot_value`` 同步安全转 float。
    - ``conditions``：anchor 必须是 dict 且带非空 threshold，否则丢弃该条并记
      ``prediction_condition_dropped``；合法 anchor 剔除多余键并做枚举兜底；
      非 list 的 conditions → 空列表。
    不改变合法 payload 的语义；其它预测入口不受影响（只在 run_predict 调用）。
    """
    result = dict(payload)

    raw_risks = payload.get("risks")
    if isinstance(raw_risks, list):
        normalized_risks: list[object] = []
        for risk in raw_risks:
            if isinstance(risk, Mapping):
                new_risk = dict(risk)
                if "window" in risk:
                    new_risk["window"] = _coerce_risk_window(risk.get("window"))
                if "snapshot_value" in risk:
                    new_risk["snapshot_value"] = _coerce_risk_snapshot_value(
                        risk.get("snapshot_value")
                    )
                normalized_risks.append(new_risk)
            else:
                normalized_risks.append(risk)
        result["risks"] = normalized_risks

    if "conditions" in payload:
        raw_conditions = payload.get("conditions")
        if isinstance(raw_conditions, list):
            normalized_conditions: list[object] = []
            for index, item in enumerate(raw_conditions):
                normalized_item = _normalize_prediction_condition(item, index=index)
                if normalized_item is not None:
                    normalized_conditions.append(normalized_item)
            result["conditions"] = normalized_conditions
        else:
            result["conditions"] = []

    return result


def _collect_allowed_evidence_ids(
    trace: MarketTraceResult, snapshot: MarketTraceSnapshot
) -> set[str]:
    """溯源结果中实际引用过的全部证据 ID + 快照已确认现象的 fact_ids（预测只能引用这些）。"""
    ids: set[str] = set()
    for candidate in trace.candidates:
        ids.update(candidate.supporting_evidence_ids)
        ids.update(candidate.counter_evidence_ids)
        if candidate.chain is not None:
            for node in candidate.chain.nodes:
                ids.update(node.evidence_ids)
    discovery = snapshot.phenomenon_discovery
    if discovery.primary is not None:
        ids.update(discovery.primary.fact_ids)
    for item in discovery.concurrent_phenomena:
        ids.update(item.fact_ids)
    return ids


def _build_prediction_input(
    trace: MarketTraceResult, snapshot: MarketTraceSnapshot
) -> dict[str, object]:
    """压缩溯源结果与快照关键字段为 LLM 输入包。"""
    chains: list[dict[str, object]] = []
    for candidate in trace.candidates:
        if candidate.chain is None:
            continue
        chains.append({
            "id": candidate.id,
            "category": candidate.category,
            "status": candidate.status,
            "verdict": candidate.verdict,
            "stages": [
                {"stage": node.stage, "claim": node.claim, "evidence_ids": node.evidence_ids}
                for node in candidate.chain.nodes
            ],
        })
    return {
        "attribution_status": trace.attribution_status,
        "primary_chain_id": trace.primary_chain_id,
        "alternative_chain_id": trace.alternative_chain_id,
        "confidence": trace.confidence,
        "unresolved_questions": trace.unresolved_questions,
        "chains": chains,
        "phenomenon_discovery": snapshot.phenomenon_discovery.model_dump(mode="json"),
        "a_share": {
            # 生产快照指数键为 indexes（normalize_a_share 产出）；indices 为历史兼容键。
            # 输出侧 key 保持 indices（prompt 未约定该块键名，见 prompts/workers/prediction.py）。
            "indices": snapshot.a_share.get("indexes")
            or snapshot.a_share.get("indices")
            or [],
            "sectors": snapshot.a_share.get("sectors"),
        },
        "trade_date": snapshot.trade_date,
    }


def _compute_due_dates(
    trade_date: str, horizons: list[PredictionHorizon]
) -> tuple[dict[str, str], list[str]]:
    """确定性计算各档位到期交易日（逐档容错，P2 裁决）。

    对每档：add_trading_days 推进 N 个交易日（内部 is_trading_day 对越年走
    「周末+已发布节假日 HOLIDAYS_EXTRA」兜底，不抛）；随后用 chinese_calendar 覆盖探测
    该 due date：超出覆盖范围（2004-2026，如 2027 年，节假日数据 2026 年底才发布）
    → 该档到期日依赖未确认的节假日，显式标记为近似（approximate_horizons），不整条失败。

    Returns:
        (due_dates, approximate_horizons)：due_dates 每档 YYYY-MM-DD；
        approximate_horizons 为越年降级为近似的档位名列表（其余档精确）。
    """
    base = date.fromisoformat(trade_date)
    due_dates: dict[str, str] = {}
    approximate_horizons: list[str] = []
    for h in horizons:
        due = add_trading_days(base, HORIZON_TRADING_DAY_OFFSETS[h.horizon])
        due_str = due.isoformat()
        due_dates[h.horizon] = due_str
        # 覆盖探测：静默给出近似日期会误导到期验证对照，故显式标近似（G7 语义保留，
        # 由「整条失败」改为「标注降级」——P2 裁决：越年标注优于预测停产）
        try:
            chinese_calendar.is_workday(due)
        except (NotImplementedError, ValueError):
            approximate_horizons.append(h.horizon)
    return due_dates, approximate_horizons


# A3 确定性钳制：LLM 不产数值，confidence 由历史命中率后处理覆盖
_CONF_ORDER = {"high": 2, "medium": 1, "low": 0}


def _apply_confidence_cap(
    horizon: str,
    llm_conf: str,
    stats: dict[str, tuple[dict[str, object], dict[str, object]]] | None,
    *,
    mid_enabled: bool,
) -> tuple[str, str]:
    """确定性钳制 confidence（LLM 不产数值，此处为后处理覆盖）。

    - long 桶不启用；mid 桶仅 mid_enabled=True 时启用；short 桶恒启用。
    - stats 为 None 或 horizon 不在其中 → 不钳制（保 LLM 原值）。
    """
    if horizon == "long":
        return llm_conf, "llm"
    if horizon == "mid" and not mid_enabled:
        return llm_conf, "llm"
    if not stats or horizon not in stats:
        return llm_conf, "llm"
    from aistock_agent.verification.prediction_stats import clamp_confidence_by_bucket

    hit_summary, baseline_summary = stats[horizon]
    cap, _ = clamp_confidence_by_bucket(horizon, hit_summary, baseline_summary)
    if cap and _CONF_ORDER.get(llm_conf, 0) > _CONF_ORDER.get(cap, 0):
        return cap, "deterministic"
    return llm_conf, "llm"


def _load_horizon_stats(
    records: list[dict[str, object]],
) -> dict[str, tuple[dict[str, object], dict[str, object]]]:
    """从 verified 记录按 horizon 聚合命中/基线统计。

    只取 entry.result ∈ {hit, miss}（剔除 insufficient 与 early_exit-only entry），
    逐档喂给 hit_rate_summary / baseline_neutral_summary（内部再按 methodology_version
    2.0 / 非 approximate 过滤，LLM 不产数值，统计为确定性计算）。
    """
    from aistock_agent.verification.prediction_stats import (
        baseline_neutral_summary,
        hit_rate_summary,
    )

    by_horizon: dict[str, list[dict[str, object]]] = {}
    for rec in records:
        verification = rec.get("verification")
        if not isinstance(verification, dict):
            continue
        for horizon, entry in verification.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("result") not in {"hit", "miss"}:
                continue
            by_horizon.setdefault(horizon, []).append(entry)

    stats: dict[str, tuple[dict[str, object], dict[str, object]]] = {}
    for horizon, entries in by_horizon.items():
        hit = hit_rate_summary(entries)
        baseline = baseline_neutral_summary(entries)
        stats[horizon] = (hit, baseline)
    return stats


# A2 独立源冲突检测：独立源=数据获取通道不同；claim/LLM 文本不计入
def _news_majority(news_dirs: list[int]) -> int | None:
    if not news_dirs:
        return None
    pos = sum(1 for d in news_dirs if d > 0)
    neg = sum(1 for d in news_dirs if d < 0)
    if pos == neg:
        return None
    return 1 if pos > neg else -1


def corroborate_evidence(
    *,
    quote_dir: int | None,
    flow_dir: int | None,
    news_dirs: list[int],
    calendar_dir: int | None = None,
    global_dir: int | None = None,
    direction: str,
) -> dict[str, object]:
    """独立源冲突检测（A2）。独立源=数据获取通道不同；claim/LLM 文本不计入。

    v1 仅 quote/flow/news 三通道有确定性取数；calendar/global 恒 None（保留签名供扩展）。
    """
    sources: list[tuple[str, int]] = []
    if quote_dir is not None:
        sources.append(("quote", quote_dir))
    if flow_dir is not None:
        sources.append(("flow", flow_dir))
    news_dir = _news_majority(news_dirs)
    if news_dir is not None:
        sources.append(("news", news_dir))
    if calendar_dir is not None:
        sources.append(("calendar", calendar_dir))
    if global_dir is not None:
        sources.append(("global", global_dir))

    n_price = sum(1 for k, _ in sources if k != "quote")
    if not sources:
        return {"independent_sources": 0, "non_price_sources": 0,
                "conflict": False, "verdict": "insufficient"}

    target = 1 if direction == "bullish" else -1 if direction == "bearish" else 0
    conflict = target != 0 and any(
        (v > 0) != (target > 0) for _, v in sources if v != 0
    )

    if conflict:
        return {"independent_sources": len(sources), "non_price_sources": n_price,
                "conflict": True, "verdict": "conflicted"}
    if len(sources) >= 2 and n_price >= 1:
        return {"independent_sources": len(sources), "non_price_sources": n_price,
                "conflict": False, "verdict": "corroborated"}
    return {"independent_sources": len(sources), "non_price_sources": n_price,
            "conflict": False, "verdict": "insufficient"}


def _direction_sign(value: float | None) -> int | None:
    """确定性方向提取（LLM 不产数值）：正→1，负→-1，零→0，缺失→None。"""
    if value is None:
        return None
    return 1 if value > 0 else -1 if value < 0 else 0


# Spec A §3.1/§4.1：anchor.direction 归一化兜底的关键词映射
_BULLISH_RE = re.compile(r"涨|升|站上|突破|看多|反弹|创新高|放量上攻")
_BEARISH_RE = re.compile(r"跌|破|回踩|回落|看空|走弱|破位|下探|缩量退守")


def infer_prediction_direction(condition: str, scenario: str) -> str:
    """anchor.direction 兜底：从 condition/scenario 文本确定性提取方向。

    复现 Spec A §4.1 与 A2 _direction_sign 同构思路：LLM 产结构，判定确定性算。
    命中看多词 → bullish；命中看空词 → bearish；两词皆命中或皆无 → neutral
    （text extraction 兜底，避免 model_validate 直接 parse_failed）。
    """
    text = f"{condition} {scenario}"
    bull = _BULLISH_RE.search(text) is not None
    bear = _BEARISH_RE.search(text) is not None
    if bull == bear:
        return "neutral"
    return "bullish" if bull else "bearish"


def _normalize_conditions_anchor_direction(
    result: PredictionResult,
) -> PredictionResult:
    """条件化 schema 后处理：LLM 缺失 anchor.direction 时按文本确定性兜底。

    PredidctorAnchor.direction 为 schema 必填；Pydantic 对缺失字段直接 raise → LLM
    单条 condition 未自挂 direction 会导致整份 parse_failed。此处先按缺失值（direction
    缺省成 neutral 重放）后逐条补强——前提是 schema 层 direction 允许先由缺省值进入，
    这里对已是默认 neutral 且文本明显看多/看空的条目重判。返回新对象，不改原对象。
    """
    if not result.conditions:
        return result
    new_conds: list[object] = []
    for c in result.conditions:
        cur = c.anchor.direction
        # 仅对"未明确表态"（仍带默认/neutral）的锚点做文本兜底，显式 bullish/bearish 不覆盖
        if cur == "neutral":
            inferred = infer_prediction_direction(c.condition, c.scenario)
            if inferred != "neutral":
                new_conds.append(c.model_copy(
                    deep=True,
                    update={"anchor": c.anchor.model_copy(update={"direction": inferred})},
                ))
                continue
        new_conds.append(c)
    if all(n is o for n, o in zip(new_conds, result.conditions)):
        return result
    return result.model_copy(update={"conditions": new_conds})


def _corroboration_inputs(
    snapshot: dict[str, object],
    news: list[dict[str, object]],
) -> tuple[int | None, int | None, list[int]]:
    """从 run_chat_prediction 输入提取确定性方向（对齐 raw 结构键）。缺失 → None（通道不参与计数）。

    独立源=数据获取通道不同：quote/flow/news 各取确定性符号，LLM 文本/claim 不计入。
    """
    quote = snapshot.get("quote") if isinstance(snapshot, dict) else None
    flow = snapshot.get("flow") if isinstance(snapshot, dict) else None
    quote_dir = _direction_sign(
        (quote or {}).get("change_pct") if isinstance(quote, dict) else None
    )
    flow_dir = _direction_sign(
        (flow or {}).get("net_amount") if isinstance(flow, dict) else None
    )
    news_dirs: list[int] = []
    for n in news:
        d = n.get("direction") if isinstance(n, dict) else None
        s = _direction_sign(d if isinstance(d, int | float) else None)
        if s is not None:
            news_dirs.append(s)
    return quote_dir, flow_dir, news_dirs


# ============================================================================
# Task 4（2026-09-03 动态档位 spec §5.4）：归一化强制层
# model_validate 后、due_dates 计算前确定性调用（越界裁剪/short 恒产/required degraded）
# ============================================================================


def _build_prediction_llm(*, deep: bool = False) -> ChatOpenAI:
    """构建预测结构化输出 LLM（大盘溯源内联/个股/板块 chat 全链路统一）。

    返回类型即 llm.py 的 get_deep_think / get_quick_think 真实返回（ChatOpenAI）。

    2026-09-03：deepseek thinking 的 reasoning 会占满默认 max_tokens 使
    PredictionResult JSON 被截断（9-3 板块批量 7/13 因此失败）→ 显式禁用
    thinking + 加大 max_tokens（_PREDICTION_MAX_TOKENS，对齐 review 事故先例）。
    """
    deep = deep or False
    if deep:
        model = settings.deep_think_model
        base_url = settings.deep_think_base_url or settings.openai_base_url
    else:
        model = settings.quick_think_model
        base_url = settings.openai_base_url
    # deepseek 系（含本地代理转发 deepseek-v4-flash 等 reasoning 模型）在部分
    # base_url 无 deepseek 字样（如 127.0.0.1 代理）——按模型名兜底判定，
    # 命中即禁用 thinking，防止 reasoning 占满 max_tokens 截断 JSON。
    haystack = f"{model} {base_url}".lower()
    extra_body = (
        {"thinking": {"type": "disabled"}} if "deepseek" in haystack else None
    )
    if deep:
        return get_deep_think(
            max_tokens=_PREDICTION_MAX_TOKENS,
            extra_body=extra_body,
        )
    return get_quick_think(
        max_tokens=_PREDICTION_MAX_TOKENS,
        extra_body=extra_body,
    )


def _inject_horizon_policy(prompt: str, driver_type: str, target_kind: str) -> str:
    """把 prompt 中白名单占位段替换为实例化说明（spec §5.2 系统注入）。

    不用 .format（prompt 内存在其它花括号如 {horizon: ...} 语义占位），
    用精确子串替换 "{driver_type}" 与 "required=[...] / optional=[...]"。
    """
    from aistock_agent.domain.prediction.prediction_horizon_policy import infer_horizon_policy

    policy = infer_horizon_policy(driver_type, target_kind)
    req = ", ".join(policy.required)
    opt = ", ".join(policy.optional)
    prompt = prompt.replace("{driver_type}", driver_type)
    prompt = prompt.replace(
        "required=[...] / optional=[...]",
        f"required=[{req}] / optional=[{opt}]",
    )
    return prompt


def apply_horizon_policy(
    prediction: PredictionResult,
    driver_type: str,
    target_kind: str,
) -> PredictionResult:
    """spec §5.4：确定性强制层（model_validate 后、due_dates 计算前调用）。

    1) 越白名单档位裁剪（防 LLM 漂移）；
    2) short 恒产：白名单恒含 short，裁剪后 short 缺失说明 LLM 结构性漏产 → 抛 ValueError，
       由调用方既有异常兜底（run_predict → parse_failed 不落库；chat/sector → None 降级，
       均不留脏 pending）；
    3) required 档缺失 → 不硬补凑数：写 omitted_horizons + prediction_status="hypothesis"
       （spec §9 决策③ degraded，宁缺毋滥、可审计）；LLM 已自判 "insufficient"
       （证据不足、仅 short、confidence low）属更保守的宁缺毋滥态，保持不升；
    4) omitted_horizons 归一：只保留「本轮确实未产出」的档——含白名单内未产（依据不足）
       与被越界裁剪档（LLM 产出了但不在白名单），与 horizons 不重叠（Task2 validator 兜底）。
    """
    from aistock_agent.domain.prediction.prediction_horizon_policy import infer_horizon_policy

    policy = infer_horizon_policy(driver_type, target_kind)
    allowed = set(policy.required) | set(policy.optional)
    kept = [h for h in prediction.horizons if h.horizon in allowed]
    if not kept or "short" not in {h.horizon for h in kept}:
        # short 是白名单恒有档；缺失 = LLM 结构性漏产（或全被越界裁剪），拒绝半残落库
        raise ValueError("no horizon left after policy (short missing)")

    produced = {h.horizon for h in kept}
    llm_produced = {h.horizon for h in prediction.horizons}
    omitted_horizons = list(prediction.omitted_horizons)  # LLM 原留痕，下面归一

    degraded = False
    for hor in ("mid", "long"):
        if hor in produced:
            continue
        if hor in policy.required:
            degraded = True  # required 缺档：宁缺毋滥，标 degraded 可审计
        if hor in policy.required or hor in policy.optional or hor in llm_produced:
            # 未产出档统一补留痕（供产品解释与画像诊断）；已有 LLM 留痕则保留其 reason：
            # - 白名单允许/要求但未产出 → 依据不足（系统归一）；
            # - LLM 越界产出被系统裁剪 → 标注越界原因（区别于 LLM 主动省略）。
            if any(o.horizon == hor for o in omitted_horizons):
                continue
            reason = (
                "越出档位白名单，系统裁剪（影响时长无依据）"
                if hor in llm_produced
                else "依据不足未产出（系统归一）"
            )
            omitted_horizons.append(OmittedHorizon(horizon=hor, reason=reason))

    update: dict[str, object] = {"horizons": kept, "omitted_horizons": omitted_horizons}
    if degraded:
        # degraded 只对 confirmed/hypothesis 语境生效：原 insufficient（LLM 自判证据不足、
        # 仅 short）是更保守的宁缺毋滥态，提级 hypothesis 会违背 LLM 明确判断（大盘入口
        # LLM 自判 insufficient + 仅 short 时保持 insufficient，不升 hypothesis）。
        if prediction.prediction_status != "insufficient":
            update["prediction_status"] = "hypothesis"
    return prediction.model_copy(update=update)


# 大盘溯源候选类别（review 固定 4 类，CandidateExplanation.category，英文枚举）→ driver_type。
# 与 classify_driver 的中文关键词表解耦：这里做枚举级精确映射（英文枚举无法被中文关键词命中），
# 未知名回落走 classify_driver 保守档。
_TRACE_CATEGORY_TO_DRIVER: dict[str, str] = {
    # 国内宏观与政策 → 政策/宏观驱动（required short/mid/long）
    "domestic_macro_policy": "policy_macro",
    # 产业与技术供给侧 → 产业趋势/基本面驱动（required short/mid + optional long）
    "industry_technology_supply": "trend_fundamental",
    # 市场定位与资金面 → 资金主线/风格轮动（required short + optional mid）
    "market_positioning_liquidity": "sector_rotation",
    # "global_risk_liquidity"（全球风险与流动性）：review 规则不得 supported（至多 weak，
    # 见 agents/workers/review.py L174），不可能是主因；若数据异常出现 → 回落保守档。
}


def _extract_driver_for_trace(trace: object) -> str:
    """从溯源主因候选类别提取 driver_type（大盘入口）。

    真实结构（schemas/market_trace.py）：candidates 为 CandidateExplanation 对象列表
    （无 is_primary 字段）；主因判定 = candidate.id == trace.primary_chain_id
    （review worker 保证其指向 supported 候选）。primary_chain_id 为空
    （attribution_status=hypothesis 被 review 服务层清空）→ 回落首个 supported 候选；
    仍未知名/提取失败 → classify_driver 保守回落 transient_market（只 short，宁缺毋滥）。
    """
    from aistock_agent.domain.prediction.prediction_horizon_policy import classify_driver

    def _candidate_fields(c: object) -> tuple[object, object, object]:
        """兼容 Pydantic 对象与 dict 两种候选表示（dict 兼容缓存直读历史形态）。"""
        if isinstance(c, dict):
            return c.get("id"), c.get("category"), c.get("status")
        return (
            getattr(c, "id", None),
            getattr(c, "category", None),
            getattr(c, "status", None),
        )

    cat: object = None
    try:
        candidates = getattr(trace, "candidates", None) or []
        primary_id = getattr(trace, "primary_chain_id", None)
        if isinstance(candidates, list):
            for c in candidates:
                cid, ccat, _ = _candidate_fields(c)
                if primary_id and cid == primary_id and isinstance(ccat, str):
                    cat = ccat
                    break
            if cat is None:
                # primary_chain_id 为空 → 首个 supported 候选作主因类别
                for c in candidates:
                    _, ccat, cstatus = _candidate_fields(c)
                    if cstatus == "supported" and isinstance(ccat, str):
                        cat = ccat
                        break
    except Exception:  # noqa: BLE001 —— 提取失败不影响主链，回落保守档
        cat = None
    if isinstance(cat, str) and cat in _TRACE_CATEGORY_TO_DRIVER:
        return _TRACE_CATEGORY_TO_DRIVER[cat]
    return classify_driver(cat if isinstance(cat, str) else None, "index")


def _extract_driver_for_sector(ctx: dict[str, object]) -> str:
    """板块入口 driver 提取：大盘溯源结论类别 → 轮动/趋势；无结论回落 sector_rotation。

    真实映射（2026-09-03 接入时点）：predict_sector/_sector_prediction_core 的输入上下文
    （sector_snapshot + market_trace_brief）尚无结构化 driver_category 字段——
    market_trace_brief 为 review display_report.summary 一句话结论（如"今日市场主因是
    政策利好…"）。故：① 预留 ctx["driver_category"]（未来板块自身类别结构化直通，
    classify_driver 结果不作上限截断——板块自因可精确）；② 无则按 market_trace_brief
    文本关键词归类（classify_driver 命中 policy/趋势/资金/业绩任一组即采用；未知名不采用，
    避免自由文本误判）——文本归类是近似口径（brief 只说明大盘主因，非板块自身因果），
    controller 裁决：命中 policy_macro（宏观/政策强词）时**上限只到 trend_fundamental**
    （long 由 required 降 optional），不得因"大盘政策主因"强制板块硬产 long；
    ③ 仍无 → sector_rotation（板块轮动/主题扩散默认，白名单 short+mid，无长期逻辑）。
    """
    from aistock_agent.domain.prediction.prediction_horizon_policy import classify_driver

    cat = ctx.get("driver_category")
    if isinstance(cat, str):
        return classify_driver(cat, "sector")
    brief = ctx.get("market_trace_brief") or ctx.get("market_brief")
    if isinstance(brief, str) and brief.strip():
        drv = classify_driver(brief.strip(), "sector")
        if drv != "transient_market":
            # 文本 fallback 近似口径上限（controller 裁决，见 docstring）：大盘政策/宏观
            # 主因不构成板块长期逻辑依据 → 收敛到 trend_fundamental（long 降 optional）。
            if drv == "policy_macro":
                return "trend_fundamental"
            return drv
    return "sector_rotation"


# 预见 agent（P2 改动 6）工具组：复用既有"advisor"类工具集（搜索 + 新闻 + 行情 + 板块 +
# 个股资金），让大模型自由按需搜索历史溯源/政策/新闻/产业数据。不新增工具、不改 registry。
_FORESIGHT_TOOL_GROUP = "advisor"

# D15：现象严重度量级（low < medium < high），用于判定「重大事件」是否值得走 ReAct 搜索。
_PHENOMENON_SEVERITY_RANK: dict[str, int] = {"low": 0, "medium": 1, "high": 2}


def _is_major_phenomenon(snapshot: MarketTraceSnapshot) -> bool:
    """D15 量级判定：primary.severity ≥ 配置阈值才算重大事件（才走 ReAct 搜索）。"""
    threshold = _PHENOMENON_SEVERITY_RANK[settings.foresight_search_gate_min_severity]
    primary = snapshot.phenomenon_discovery.primary
    severity = primary.severity if primary is not None else None
    rank = _PHENOMENON_SEVERITY_RANK.get(severity, -1) if severity is not None else -1
    return rank >= threshold


async def _run_foresight_agent(system_prompt: str, human_content: str) -> str:
    """预见 agent 执行器：多轮 ReAct + 自由选工具（P2 改动 6）。

    把单次 LLM 推理换成 create_react_agent 多轮 ReAct，让大模型按需搜索后再产出
    PredictionResult JSON（最终 AIMessage 内容）。失败由调用方捕获归类为 llm_failed。
    """
    from langgraph.prebuilt import create_react_agent

    from aistock_agent.tools.registry import get_tools

    llm = _build_prediction_llm(deep=True)
    tools = get_tools(_FORESIGHT_TOOL_GROUP)
    agent = create_react_agent(llm, tools)
    # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
    with tool_policy_scope("prediction_foresight"):
        result = await agent.ainvoke(
            {
                "messages": [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=human_content),
                ]
            }
        )
    messages = result.get("messages", []) if isinstance(result, dict) else []
    for msg in reversed(messages):
        if isinstance(msg, AIMessage) and isinstance(msg.content, str) and msg.content.strip():
            return msg.content
    logger.warning("foresight_agent_no_ai_message")
    return ""


async def run_predict(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    replay_context: dict[str, object] | None = None,
) -> PredictionRunResult:
    """对已溯源的因果链推演影响持续性（状态化契约，S2）。

    门禁：attribution_status ∈ {confirmed, hypothesis} 才预测；
    其余返回 gate_skipped。失败不再静默返回 None，而是按原因分类返回状态：
    - LLM 调用异常 → llm_failed（瞬时失败，可重试）；
    - 载荷解析/校验失败 → parse_failed（LLM 输出质量问题）；
    - 到期日越年 → ok + approximate_horizons（逐档容错：越年档降级近似并标注，P2 裁决）；
    - 未预期异常（非上述已分类状态）→ logger.error + 重新抛出（不吞 bug，
      上层消费者/端点负责兜底）。

    replay_context（P4 迭代回放，仅回放态传）：{recorded_prediction, verification_feedback,
    target, replay}——并入 LLM 输入作「历史验证结果反馈」，供变体逻辑重出预判后
    与同一 verification entries 对比；target 用于按标的读取验证画像（替代默认上证指数）。
    """
    if trace.attribution_status not in {"confirmed", "hypothesis"}:
        logger.info("prediction_skip_by_attribution_status", status=trace.attribution_status)
        return PredictionRunResult(
            status="gate_skipped",
            reason=f"attribution_status={trace.attribution_status}",
        )
    try:
        # 依据增强留痕（spec §4.2）：本次输入实际注入的事件 id/ref（无注入保持空数组）
        input_event_refs: list[str] = []
        # LLM 调用（含输入构造、ainvoke、raw 文本提取）— 瞬时失败分类
        try:
            prompt_input = _build_prediction_input(trace, snapshot)
            # P4 回放：历史验证结果作为反馈注入输入（recorded prediction +
            # verification entries），LLM 据此按变体逻辑重出预判。
            if replay_context:
                prompt_input = {**prompt_input, **replay_context}
            # Spec B §4.3：run_predict 绑定——大盘溯源（review）target 恒为市场指数
            # （prediction.horizons[].target 归一化到"上证指数"），画像并入输入做参考；
            # 解析/读取失败 → 原样返回不阻断产出（对齐 chat 绑定红线）。
            # 回放态（P4）：target 由 case.meta 锚定（可能为板块/个股），按标的读画像。
            replay_symbol: str | None = None
            if replay_context and isinstance(replay_context.get("target"), str):
                replay_symbol = str(replay_context["target"])
            prompt_input = await _enrich_predict_input_for_symbol(
                prompt_input, replay_symbol or _MARKET_PROFILE_SYMBOL
            )
            # P2' 依据增强（spec §4.2）：注入当日链上事件（大盘侧=全部 children）+
            # 中台匹配事件 + 大盘归因结论（链根摘要，无链回退溯源结论），供 LLM 判断
            # "是否受事件驱动"；同批留痕注入的事件 id/ref。
            # 回放态（P4）不注入：回放隔离要求零 DB/网络访问（链/事件库读均为外部读）。
            if replay_context is None:
                event_block, input_event_refs = await _build_event_input(
                    snapshot.trade_date,
                    [],
                    # 大盘路径注入 attribution_summary：链根摘要优先，无链回退溯源结论
                    # （传 "" 而非 None——None 语义为"该路径不注入"，见 _build_event_input）
                    market_summary=trace.attribution_summary or "",
                )
                prompt_input = {**prompt_input, **event_block}
            # Task4b 动态档位：driver 先于 prompt 组装提取，注入与后续 apply 复用
            # 同一值（大盘入口 target_kind=index，driver 依溯源主因候选类别）。
            driver_type = _extract_driver_for_trace(trace)
            foresight_enabled = settings.prediction_foresight_enabled
            system_content = _inject_horizon_policy(
                PREDICTION_FORESIGHT_PROMPT if foresight_enabled else PREDICTION_PROMPT,
                driver_type,
                "index",
            )
            human_content = json.dumps(prompt_input, ensure_ascii=False, indent=2)
            # D15：量级门槛——gate 关闭时保持现状（foresight 开启即无条件搜索，
            # 零回归）；gate 开启时仅重大事件（severity ≥ 阈值）才走 ReAct。
            search_enabled = foresight_enabled and (
                not settings.foresight_search_gate_enabled
                or _is_major_phenomenon(snapshot)
            )
            if foresight_enabled:
                primary = snapshot.phenomenon_discovery.primary
                logger.info(
                    "prediction.foresight_search_decision",
                    searched=search_enabled,
                    gate_enabled=settings.foresight_search_gate_enabled,
                    severity=primary.severity if primary is not None else None,
                )
            if search_enabled:
                # 预见 agent：多轮 ReAct + 自由选工具（长远眼光分析）
                raw_text = await _run_foresight_agent(system_content, human_content)
            else:
                # 旧链路 / D15 非重大事件：单次 LLM 推理（不注入工具，省 token；
                # 非重大事件仍复用预见 prompt，判断语义不变）
                llm = _build_prediction_llm(deep=True)
                ai_message = await llm.ainvoke(
                    [
                        SystemMessage(content=system_content),
                        HumanMessage(content=human_content),
                    ]
                )
                raw_text = (
                    ai_message.content
                    if isinstance(ai_message.content, str)
                    else str(ai_message.content)
                )
        except Exception as exc:
            logger.warning("prediction.llm_failed", error=str(exc), exc_info=True)
            return PredictionRunResult(status="llm_failed", reason=str(exc))
        # 载荷解析/校验 — LLM 输出质量问题分类
        try:
            payload = _coerce_prediction_payload(raw_text)
            # 大盘/统一入口 LLM target 缺 internal_id 兜底（Target 必填，实盘验证）
            payload = _repair_llm_target_internal_id(payload)
            # 预见输出形状归一化（anchor 字符串丢弃 / risks.window 字符串转 int），
            # 防止单条坏条件让整份预测 parse_failed（2026-12-18 生产事故）。
            payload = _normalize_prediction_payload_shapes(payload)
            prediction = PredictionResult.model_validate(payload)
            # Task4 动态档位：确定性强制层（spec §5.4）——越界裁剪/short 恒产/
            # required degraded+留痕。driver 与 prompt 注入同一值（上面提取）。
            # 抛 ValueError（LLM 结构性漏 short / 全越界）→ 落入本 try 的 parse_failed
            # 兜底（不落库，不留脏 pending）。
            prediction = apply_horizon_policy(prediction, driver_type, "index")
        except Exception as exc:
            logger.warning("prediction.parse_failed", error=str(exc), exc_info=True)
            return PredictionRunResult(status="parse_failed", reason=str(exc))
        # Spec A §4.1：anchor.direction 归一化兜底（load 后、使用前）——
        # LLM 未产 direction 时按 condition/scenario 文本确定性提取，避免 parse_failed。
        prediction = _normalize_conditions_anchor_direction(prediction)
        allowed = _collect_allowed_evidence_ids(trace, snapshot)
        # P1-1：证据 ID 过滤而非一票否决（对齐 run_chat_prediction）——单一幻觉不丢整体
        filtered = [sid for sid in prediction.evidence_ids if sid in allowed]
        if len(filtered) != len(prediction.evidence_ids):
            logger.warning(
                "prediction.evidence_filtered",
                dropped=len(prediction.evidence_ids) - len(filtered),
            )
        prediction = prediction.model_copy(update={"evidence_ids": filtered})
        # A3 确定性钳制：confidence 后处理覆盖（LLM 不产数值；拉取失败不钳制）
        try:
            records = await node_api.list_verified_predictions(limit=500)
        except Exception:
            records = None
        stats = _load_horizon_stats(records or [])
        for h in prediction.horizons:
            conf, source = _apply_confidence_cap(
                h.horizon,
                h.confidence,
                stats,
                mid_enabled=settings.prediction_conf_cap_mid != "high",
            )
            h.confidence = cast("Literal['high', 'medium', 'low']", conf)
            h.confidence_source = cast("Literal['llm', 'deterministic'] | None", source)
        # 到期日计算（逐档容错，P2）：越年档标近似（approximate_horizons），不整条失败
        due_dates, approximate_horizons = _compute_due_dates(
            snapshot.trade_date, prediction.horizons
        )
        # 依据增强留痕（spec §4.2）：注入事件 id/ref 写入产物（系统填充，非 LLM 产出）
        prediction = prediction.model_copy(update={"input_event_refs": input_event_refs})
        return PredictionRunResult(
            status="ok",
            prediction=prediction,
            due_dates=due_dates,
            approximate_horizons=approximate_horizons,
        )
    except Exception as exc:
        # 未预期异常：不静默，重新抛出交由上层消费者/端点兜底
        logger.error("prediction.run_unexpected_failure", error=str(exc), exc_info=True)
        raise


# ============================================================================
# 依据增强（spec §4.2/§4.4，P2'）：链上事件 + 中台匹配事件 + 大盘归因注入预判输入
# ============================================================================

# 注入上限（spec §4.4）：链上事件优先（有链必用），中台匹配补充（无链亦有事件视角）
_MAX_INPUT_CHAIN_EVENTS = 5
_MAX_INPUT_WAREHOUSE_EVENTS = 3


def _chain_children(chain: object) -> list[dict[str, object]]:
    """链树 children（形状防御：非 dict / children 非 list → 空列表）。"""
    children = chain.get("children") if isinstance(chain, dict) else None
    if not isinstance(children, list):
        return []
    return [child for child in children if isinstance(child, dict)]


def _normalize_sector_name(value: object) -> str:
    """板块名归一化（仅字母数字汉字），对齐链事件层的匹配/去重口径。"""
    if not isinstance(value, str):
        return ""
    return "".join(ch for ch in value.lower() if ch.isalnum())


def _sector_matches(child_sector: object, sector_names: list[str]) -> bool:
    """链板块名与目标板块名匹配（归一化相等，或长度 ≥2 时互相包含）。"""
    child = _normalize_sector_name(child_sector)
    if not child:
        return False
    for name in sector_names:
        target = _normalize_sector_name(name)
        if not target:
            continue
        if child == target:
            return True
        shorter, longer = sorted((child, target), key=len)
        if len(shorter) >= 2 and shorter in longer:
            return True
    return False


def _chain_event_items(
    chain: object, sector_names: list[str]
) -> tuple[list[dict[str, object]], list[str]]:
    """当日链上事件（≤5 条）+ 留痕 refs。

    `sector_names` 非空 → 只取匹配板块（板块路径）；空 → 取全部 children（大盘路径）。
    注入形状与链事件契约一致（event_id/ref/headline/source）；留痕优先中台权威 id，
    检索来源无 id 用 ref。无链/无命中 → ([], [])，调用方据此省略该键（不注入空数组）。
    """
    items: list[dict[str, object]] = []
    refs: list[str] = []
    seen: set[str] = set()
    for child in _chain_children(chain):
        if sector_names and not _sector_matches(child.get("sector"), sector_names):
            continue
        events = child.get("events")
        if not isinstance(events, list):
            continue
        for event in events:
            if not isinstance(event, dict):
                continue
            event_id = str(event.get("event_id") or "").strip()
            ref = str(event.get("ref") or "").strip()
            headline = str(event.get("headline") or "").strip()
            key = event_id or ref
            if not key or key in seen:
                continue
            seen.add(key)
            items.append(
                {
                    "event_id": event_id or None,
                    "ref": ref,
                    "headline": headline,
                    "source": str(event.get("source") or ""),
                }
            )
            refs.append(key)
            if len(items) >= _MAX_INPUT_CHAIN_EVENTS:
                return items, refs
    return items, refs


async def _warehouse_event_items(
    report_date: str, sector_names: list[str]
) -> tuple[list[dict[str, object]], list[str]]:
    """当日中台存量事件按板块关键词匹配（≤3 条）+ 留痕 refs。

    复用链事件层同源的中台读取（`load_chain_warehouse_events` → `event_store.
    load_event_scrape`，**仅一次报告读，无新增检索/LLM 成本**）与同一匹配权重函数
    （实体 > 关键词 > 标题 > 摘要），保证与 children[].events 的中台口径一致。
    无板块词/读库失败/无命中 → ([], [])。

    `include_peripheral=True`：预判输入**不属于链 children 匹配池**（Task 8 把外围
    事件从链层路由到 root.peripheral_events），此处刻意保留全量中台池，维持预判
    注入的既有语义不被链层改动波及。
    """
    from aistock_agent.domain.attribution.attribution_chain import (  # noqa: PLC0415
        _sector_tokens,
        _warehouse_match_weight,
        load_chain_warehouse_events,
    )

    tokens: list[str] = []
    for name in sector_names:
        tokens.extend(_sector_tokens(name))
    tokens = [token for token in dict.fromkeys(tokens) if token]
    if not tokens:
        return [], []
    try:
        warehouse_events = await load_chain_warehouse_events(
            report_date, include_peripheral=True
        )
    except Exception as exc:  # noqa: BLE001 — 注入失败不阻断预判产出
        logger.warning(
            "predict_input.warehouse_read_failed", date=report_date, error=str(exc)
        )
        return [], []
    scored: list[tuple[int, int, int, dict[str, object]]] = []
    for index, event in enumerate(warehouse_events):
        if not isinstance(event, dict):
            continue
        weight = _warehouse_match_weight(tokens, event)
        if weight <= 0:
            continue
        title = str(event.get("title") or "").strip()
        # 契约同链事件层：中台事件 id 必须非空、标题必须非空（宁缺不造）
        event_id = str(event.get("event_id") or event.get("app_event_id") or "").strip()
        if not title or not event_id:
            continue
        impact = event.get("impact_score")
        scored.append(
            (
                -weight,
                -(impact if isinstance(impact, int) else 0),
                index,
                {
                    "event_id": event_id,
                    "ref": str(event.get("url") or "").strip() or f"event:{event_id}",
                    "headline": title,
                },
            )
        )
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    items = [item[3] for item in scored[:_MAX_INPUT_WAREHOUSE_EVENTS]]
    return items, [str(item["event_id"]) for item in items]


async def _build_event_input(
    report_date: str,
    sector_names: list[str],
    *,
    market_summary: str | None = None,
) -> tuple[dict[str, object], list[str]]:
    """依据增强注入块 + 留痕 refs（spec §4.2/§4.4）。

    - ``chain_events``：当日链上事件（板块路径=该板块 children[].events；大盘路径=全部
      children），≤5 条；无链/无该板块入链 → 省略该键；
    - ``warehouse_events``：当日中台存量事件按板块关键词匹配，≤3 条；关键词取
      `sector_names`，大盘路径（未指定板块）取链上主驱动板块名；无匹配 → 省略该键；
    - ``market_summary`` 非 None 时注入 ``attribution_summary``：当日链根摘要，无链
      回退该入口的溯源结论（同源），皆空则省略；传 None 表示该路径不注入（板块路径已由
      market_trace_brief 承载大盘结论）。

    链读取失败/无链只降级不报错；任一来源为空 → **省略对应键**（不注入空数组/占位）。
    整体 fail-safe：任何未预期异常（含读取封装被违反契约）→ warning + 返回空块，
    **绝不因"依据增强"失败而丢掉整条预判**（对齐 spec §4.4 无匹配即维持现状预判）。
    """
    try:
        chain = await node_api.get_attribution_chain(report_date)
        children = _chain_children(chain)
        chain_events, chain_refs = _chain_event_items(chain, sector_names)
        warehouse_names = sector_names or [
            str(child.get("sector") or "") for child in children
        ]
        warehouse_events, warehouse_refs = await _warehouse_event_items(
            report_date, warehouse_names
        )
    except Exception as exc:  # noqa: BLE001 — 依据增强失败不阻断预判产出
        logger.warning(
            "predict_input.event_context_failed", report_date=report_date, error=str(exc)
        )
        return {}, []
    block: dict[str, object] = {}
    if chain_events:
        block["chain_events"] = chain_events
    if warehouse_events:
        block["warehouse_events"] = warehouse_events
    if market_summary is not None:
        root = chain.get("root") if isinstance(chain, dict) else None
        chain_summary = str(root.get("summary") or "").strip() if isinstance(root, dict) else ""
        summary = chain_summary or market_summary.strip()
        if summary:
            block["attribution_summary"] = summary
    refs = list(dict.fromkeys([*chain_refs, *warehouse_refs]))
    if block:
        logger.info(
            "predict_input.event_context_injected",
            report_date=report_date,
            chain_events=len(chain_events),
            warehouse_events=len(warehouse_events),
            refs=len(refs),
        )
    return block, refs


async def _load_trace_and_snapshot(
    trace_id: str, trade_date: str
) -> tuple[MarketTraceResult, MarketTraceSnapshot]:
    """按读取链重建 (trace, snapshot)：a. 缓存直读 → b. DB 重建；都失败抛 TraceUnavailableError。"""
    # a. 缓存直读：ReviewArtifact dict → model_validate（旧缓存缺字段/多余字段按不可重建处理）
    cached = await get_cached_review(trade_date)
    if cached is not None:
        try:
            artifact = ReviewArtifact.model_validate(cached)
            logger.debug(
                "predict_from_trace.cache_hit",
                trace_id=trace_id,
                trade_date=trade_date,
                snapshot_id=artifact.snapshot.snapshot_id,
            )
            return artifact.trace, artifact.snapshot
        except Exception as exc:
            logger.warning("predict_from_trace.cache_invalid", error=str(exc))
    # b. DB 重建：analysis_reports.content.market_trace = {"snapshot": ..., "trace": ...}
    report = await node_api.get_analysis_report("review", trade_date)
    if report is not None:
        content = report.get("content")
        market_trace = content.get("market_trace") if isinstance(content, dict) else None
        if isinstance(market_trace, dict):
            snapshot_data = market_trace.get("snapshot")
            trace_data = market_trace.get("trace")
            if isinstance(snapshot_data, dict) and isinstance(trace_data, dict):
                try:
                    snapshot = MarketTraceSnapshot.model_validate(snapshot_data)
                    trace = MarketTraceResult.model_validate(trace_data)
                    logger.debug(
                        "predict_from_trace.db_rebuild",
                        trace_id=trace_id,
                        trade_date=trade_date,
                        snapshot_id=snapshot.snapshot_id,
                    )
                    return trace, snapshot
                except Exception as exc:
                    # extra="forbid" 下旧数据字段缺失/多余 → 按不可重建处理
                    logger.warning("predict_from_trace.db_rebuild_failed", error=str(exc))
    raise TraceUnavailableError(f"no trace available for review:{trade_date}")


def _replay_minimal_trace_snapshot(
    trade_date: str,
) -> tuple[MarketTraceResult, MarketTraceSnapshot]:
    """回放态最小合法 trace/snapshot（P4，无 DB 访问）。

    prediction 产片源（prediction_verified_scan）不落市场快照/溯源链，case.meta
    只带 {target, trade_date, prediction, verification}；真实上下文经 replay_context
    注入 run_predict 的 prompt_input（历史快照源 Spec D 未落地前，回放输入 =
    验证画像增强 + 原 prediction 输入，对齐计划 P4 裁决）。此处仅构造能通过
    run_predict 门禁/输入构造的最小结构对象（chains 空、a_share 空）。
    """
    discovery = PhenomenonDiscoveryResult(
        status="insufficient_data",
        primary=None,
        concurrent_phenomena=[],
        data_readiness=DataReadiness(
            market_data="incomplete",
            attribution_inputs="missing",
            causal_evidence="not_ready",
        ),
        diagnostics=[],
    )
    snapshot = MarketTraceSnapshot(
        snapshot_id=f"replay_{trade_date}",
        trade_date=trade_date,
        captured_at=datetime.now(UTC),
        a_share={},
        sources={},
        missing_fields=[],
        phenomenon_discovery=discovery,
    )
    trace = MarketTraceResult(
        schema_version="1.1",
        attribution_status="confirmed",
        candidates=[],
        primary_chain_id=None,
        alternative_chain_id=None,
        confidence="medium",
        unresolved_questions=[],
    )
    return trace, snapshot


async def _replay_predict_from_case(
    case_id: str, trade_date: str
) -> PredictionRunResult:
    """回放态预测：从 case slice meta 重建输入（无 DB 访问），并入验证反馈。

    REPLAY_CASE_ID 存在时由 predict_from_trace 顶部转调（P4）。从 case.meta 提取
    {target, trade_date, prediction, verification}：
    - recorded prediction + verification entries 作为回放上下文注入 run_predict
      ——LLM 看到「前次预判 + 到期验证结果」，据此按变体逻辑重出预判；
    - 验证画像按 case.meta target 读取（Target 维度一致，替代默认上证指数）。
    返回 PredictionRunResult；落库由调用方跳过（回放只读，post 已被 no-op）。
    """
    from aistock_agent.iterate.case_builder import load_case

    case = load_case(case_id)
    meta = case.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    meta_trade_date = str(meta.get("trade_date") or "")
    if meta_trade_date and meta_trade_date != trade_date:
        raise TraceUnavailableError(
            f"replay case meta trade_date {meta_trade_date} != trade_date {trade_date}"
        )
    trace, snapshot = _replay_minimal_trace_snapshot(meta_trade_date or trade_date)
    prediction = meta.get("prediction")
    prediction = prediction if isinstance(prediction, dict) else {}
    verification = meta.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    target = str(meta.get("target") or "")
    replay_context: dict[str, object] = {
        "replay": True,
        "recorded_prediction": prediction,
        "verification_feedback": [
            v for v in verification.values() if isinstance(v, dict)
        ],
    }
    if target:
        replay_context["target"] = target
    return await run_predict(trace, snapshot, replay_context=replay_context)


def attach_prediction_lineage(
    prediction: PredictionResult,
    *,
    profile: str,
    report_date: str,
    parent_judgment_ids: list[str],
    relation: JudgmentRelation | None,
    scope: str = "market",
    confidence: ConfidenceLevel | None = None,
    parent_status: ParentStatus | None = None,
) -> None:
    """写入预测判断血缘：judgment id 由 profile/date/scope 确定性生成。"""
    prediction.lineage = JudgmentLineage(
        judgment_id=make_judgment_id("prediction", report_date, scope),
        profile=profile,
        trade_date=report_date,
        parent_judgment_ids=parent_judgment_ids,
        relation=relation,
        confidence=confidence,
        parent_status=parent_status,
    )


def extract_sector_trace_judgment_id(
    report: object, sector_names: Sequence[str]
) -> str | None:
    """从 sector_trace 落库报告读指定板块的规范 judgment_id。

    sector_trace 一天一份、含多个板块，ID 存在 ``content.judgment_ids`` 映射；
    兼容单板块旧报告的 ``display_report.sector_traces[板块].judgment_id``。
    """
    if not isinstance(report, Mapping):
        return None
    content = report.get("content")
    if not isinstance(content, Mapping):
        return None
    judgment_ids = content.get("judgment_ids")
    if isinstance(judgment_ids, Mapping):
        for name in sector_names:
            value = judgment_ids.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
    display = content.get("display_report")
    traces = display.get("sector_traces") if isinstance(display, Mapping) else None
    if isinstance(traces, Mapping):
        for name in sector_names:
            trace = traces.get(name)
            if isinstance(trace, Mapping):
                value = trace.get("judgment_id")
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


async def predict_from_trace(
    trace_id: str, trade_date: str
) -> tuple[PredictionRunResult, dict[str, object] | None]:
    """大盘溯源后接预测的独立执行入口（PR-A/T3）。

    流程：缓存直读 → DB 重建 → snapshot.trade_date 校验 → run_predict → 按状态落库。
    trace_id 当前用于日志标识（source_id 统一为 review:{trade_date}，与 review 内联落库一致）；
    后续个股溯源/事件传导复用本入口时，trace_id 可作为溯源标识扩展点。

    REPLAY 回放态（P4）：REPLAY_CASE_ID 环境变量存在时，顶部转调
    `_replay_predict_from_case`——从 case slice meta 重建输入（无 DB 访问）、
    并入验证反馈，且不落库（record=None）。

    落库规则：
    - ok → 完整 prediction 记录（status 不传，Node 默认 pending）；越年近似档
      经 due_dates_approximate 显式标记（Node 侧合并进 prediction jsonb）；
    - gate_skipped → status=skipped + skip_reason（硬约束 3 闭环）；
    - llm_failed / parse_failed → 瞬时失败不落库（由调用方决定重试），record=None。

    Returns:
        (run_result, save_prediction 返回的 record 或 None)。
    """
    if os.environ.get("REPLAY_CASE_ID"):
        # P4 回放态：从 case slice meta 重建输入，回放只读不落库
        return (
            await _replay_predict_from_case(os.environ["REPLAY_CASE_ID"], trade_date),
            None,
        )
    trace, snapshot = await _load_trace_and_snapshot(trace_id, trade_date)
    # 校验：快照日期必须与目标交易日一致（对照 review.py L983 先例，防旧快照误用）
    if snapshot.trade_date != trade_date:
        raise TraceUnavailableError(
            f"snapshot trade_date {snapshot.trade_date} != trade_date {trade_date}"
        )
    result = await run_predict(trace, snapshot)
    if result.status == "ok":
        assert result.prediction is not None
        review_id = f"review:{trade_date}"
        # 规则 16：只有已加载的 review artifact 自身带规范 judgment_id 才引用
        review_found = extract_judgment_id(trace.model_dump(mode="json"))
        if review_found == review_id:
            parent_ids = [review_id]
            parent_status: ParentStatus = "ok"
            parent_relation = select_relation(
                parent_judgment_ids=parent_ids,
                current=JudgmentSnapshot(),
                parent=None,
                intent="carry_forward",
                parent_available=True,
            ).relation
        else:
            parent_ids = []
            parent_status = "parent_missing"
            parent_relation = None
        attach_prediction_lineage(
            result.prediction,
            profile="prediction_market",
            report_date=trade_date,
            parent_judgment_ids=parent_ids,
            relation=parent_relation,
            parent_status=parent_status,
        )
        payload: dict[str, object] = {
            "source_type": "market_trace",
            "source_id": f"review:{trade_date}",
            "schema_version": result.prediction.schema_version,
            "prediction": result.prediction.model_dump(mode="json"),
            "due_dates": result.due_dates,
        }
        if result.approximate_horizons:
            # 越年近似档显式标记（仅非空携带，向后兼容；Node 侧合并进 prediction jsonb）
            payload["due_dates_approximate"] = result.approximate_horizons
    elif result.status == "gate_skipped":
        # 硬约束 3：skipped 落库闭环（skip_reason 存 prediction 对象内）
        payload = {
            "source_type": "market_trace",
            "source_id": f"review:{trade_date}",
            "schema_version": "1.0",
            "status": "skipped",
            "prediction": {"skip_reason": result.reason or _DEFAULT_SKIP_REASON},
            "due_dates": {},
        }
    else:
        # llm_failed / parse_failed：瞬时失败，不落库
        return result, None
    try:
        record = await node_api.save_prediction(payload)
    except Exception as exc:
        logger.error(
            "prediction.persist_failed",
            source_id=f"review:{trade_date}",
            error=str(exc),
            exc_info=True,
        )
        raise
    return result, record


async def save_skipped_prediction(source_id: str, reason: str) -> dict[str, object] | None:
    """落一条 skipped 预测记录（供消费者/端点在 TraceUnavailableError 等场景调用）。

    内部调 save_prediction：status=skipped、prediction={"skip_reason": reason}、
    due_dates={}、schema_version=1.0。
    """
    payload: dict[str, object] = {
        "source_type": "market_trace",
        "source_id": source_id,
        "schema_version": "1.0",
        "status": "skipped",
        "prediction": {"skip_reason": reason},
        "due_dates": {},
    }
    return await node_api.save_prediction(payload)


def _gate_chat_snapshot(snapshot: dict[str, object]) -> str | None:
    """对话内预测门禁：缺行情关键字段返回原因（None = 通过）。

    - quote 必须为非空 dict（行情关键字段缺失 → synth 走既有 D35 降级提示）；
    - flow 不设门禁条件：缺失/为空 dict 均通过（指数无个股资金流，
      属"不适用"而非"缺失"；flow_id 派生逻辑同样以"非空 dict"为准）；
    - trade_date 必须可解析（到期日确定性计算的基准日）。
    """
    quote = snapshot.get("quote")
    if not isinstance(quote, dict) or not quote:
        return "missing quote"
    trade_date = snapshot.get("trade_date")
    if not isinstance(trade_date, str):
        return "missing trade_date"
    try:
        date.fromisoformat(trade_date)
    except ValueError:
        return "invalid trade_date"
    return None


def _chat_item_ids(
    snapshot: dict[str, object],
    news: list[dict[str, object]],
) -> tuple[str, str | None, list[str | None]]:
    """现状快照各输入项的 evidence_id（LLM 输入与后处理过滤共用同一套 id）。

    - quote：优先取快照自带 quote_evidence_id，缺省 "quote:{symbol}"（确定性）；
    - flow：仅在快照携带非空 dict flow 时派生 flow_id，否则为 None
      （指数无个股资金流 → LLM 输入不含 capital_flow 块，也不可被预测引用）；
    - news：逐项取 evidence_id/id/source_id 首个非空字符串，无 id 项为 None
      （不可被预测引用，LLM 输入中也不携带 evidence_id）。
    """
    symbol = str(snapshot.get("symbol", ""))
    quote_id = str(snapshot.get("quote_evidence_id") or f"quote:{symbol}")
    flow = snapshot.get("flow")
    if isinstance(flow, dict) and flow:
        flow_id: str | None = str(snapshot.get("flow_evidence_id") or f"flow:{symbol}")
    else:
        flow_id = None
    news_ids: list[str | None] = []
    for item in news:
        nid = item.get("evidence_id") or item.get("id") or item.get("source_id")
        news_ids.append(nid if isinstance(nid, str) and nid else None)
    return quote_id, flow_id, news_ids


def _collect_chat_evidence_ids(
    snapshot: dict[str, object], news: list[dict[str, object]]
) -> set[str]:
    """输入快照/新闻中实际存在项的 evidence_id 集合（预测只能引用这些）。"""
    quote_id, flow_id, news_ids = _chat_item_ids(snapshot, news)
    ids = {quote_id}
    if flow_id is not None:
        ids.add(flow_id)
    ids.update(nid for nid in news_ids if nid is not None)
    return ids


def _build_chat_prediction_input(
    snapshot: dict[str, object],
    news: list[dict[str, object]],
    context: dict[str, object],
) -> dict[str, object]:
    """现状快照驱动的 LLM 输入包（行情/资金/新闻 + 上下文，无溯源因果链）。

    指数场景（flow 缺失）→ 不携带 capital_flow 块（"不适用"而非"缺失"，不编造指数资金流）。
    """
    quote_id, flow_id, news_ids = _chat_item_ids(snapshot, news)
    news_blocks: list[dict[str, object]] = []
    for item, nid in zip(news, news_ids):
        block = dict(item)
        if nid is not None:
            block["evidence_id"] = nid
        news_blocks.append(block)
    payload: dict[str, object] = {
        "input_mode": "snapshot_driven",
        "symbol": snapshot.get("symbol", ""),
        "trade_date": snapshot.get("trade_date"),
        "context": context,
        "quote": {"evidence_id": quote_id, "data": snapshot.get("quote")},
        "news": news_blocks,
    }
    if flow_id is not None:
        payload["capital_flow"] = {"evidence_id": flow_id, "data": snapshot.get("flow")}
    return payload


async def _enrich_chat_input_with_profile(
    prompt_input: dict[str, object], symbol: str
) -> dict[str, object]:
    """Spec B §4.3：预判产出方绑定——产出前读 target 验证画像并入 LLM 输入。

    依赖 skill 的 read_validation_profile + enrich_prediction_input（缓存优先，miss 拉取重算）。
    红线：画像只作输入参考；解析 target 失败/读取异常 → 原样返回（不阻断产出）。
    """
    from aistock_agent.skills.prediction_validation import (
        enrich_prediction_input,
        read_validation_profile,
    )

    if not symbol:
        return prompt_input
    target = make_target(symbol)
    if target is None:
        logger.debug("chat_prediction.enrich_skipped_no_target", symbol=symbol)
        return prompt_input
    try:
        profile = await read_validation_profile(target)
    except Exception:  # noqa: BLE001
        logger.debug("chat_prediction.enrich_profile_failed", symbol=symbol, exc_info=True)
        return prompt_input
    return enrich_prediction_input(prompt_input, profile)


# run_predict（大盘溯源）反哺画像的代表 target：run_predict 预测的是市场整体影响
# 持续性，prediction.horizons[].target 归一化到上证指数（INDEX_TARGETS 首个）。绑定
# 到该指数画像即可复用验证闭环；target 解析/读取失败 → 原样返回（同 chat 红线）。
_MARKET_PROFILE_SYMBOL = "上证指数"


async def _enrich_predict_input_for_target(
    prompt_input: dict[str, object], target: Target
) -> dict[str, object]:
    """Spec B §4.3 / Task 0.5：按 Target 对象读验证画像并入预判输入。

    板块链路已持有 resolved Target（``sector_target_from_resolved``，
    internal_id = resolved.ts_code），直接用对象读取——画像缓存 key 与记录匹配口径
    都是 internal_id，不经 make_target(板块名) 退化（那会剥后缀 + code=None，key 对不上）。
    红线：画像只作输入参考；读取异常 → 原样返回（不阻断产出）。
    """
    from aistock_agent.skills.prediction_validation import (
        enrich_prediction_input,
        read_validation_profile,
    )

    try:
        profile = await read_validation_profile(target)
    except Exception:  # noqa: BLE001
        logger.debug(
            "predict_input.enrich_profile_failed", target=target.internal_id, exc_info=True
        )
        return prompt_input
    return enrich_prediction_input(prompt_input, profile)


async def _enrich_predict_input_for_symbol(
    prompt_input: dict[str, object], symbol: str
) -> dict[str, object]:
    """Spec B §4.3：按 symbol 读验证画像并入预判输入（回放态按 case.meta target 分层）。

    大盘溯源（review）固定上证指数；P4 迭代回放用产片源锚定的 target（可能为
    板块/个股），Target 维度一致。红线：画像只作输入参考；解析 target 失败/读取
    异常 → 原样返回（不阻断产出）。
    """
    target = make_target(symbol)
    if target is None:
        return prompt_input
    return await _enrich_predict_input_for_target(prompt_input, target)


async def _enrich_market_predict_input(prompt_input: dict[str, object]) -> dict[str, object]:
    """Spec B §4.3：run_predict（大盘溯源）预判产出方绑定——读市场指数验证画像并入输入。"""
    return await _enrich_predict_input_for_symbol(prompt_input, _MARKET_PROFILE_SYMBOL)


# P0-3：chat 禁点位红线后处理硬校验（防 prompt 改动静默失效；仅 chat 入口）
_PRICE_PATTERN = re.compile(r"\d+(?:\.\d{1,2})?\s*元")
_RANGE_PATTERN = re.compile(r"\d{3,6}\s*[-~至]\s*\d{3,6}\s*(?:点|区间)?")
# D5 补丁：裸数字点位——上下文词（指数/点位/大盘）+ 3-6 位数字（可带"点"后缀），
# 拦截"目标点位 12000"/"上证指数 12000"式绕过；刻意不匹配"成交额达 1000 亿"（量词非点位）
_POINT_PATTERN = re.compile(
    r"(?:上证|深证|创业板|科创|沪深|大盘|指数|点位|目标点位)\s*\d{3,6}(?:\s*点)?")
_ABSOLUTE_VERBS = ("维持", "涨至", "跌至", "看至", "目标价")  # D5：不加入"达"（防误杀量词）
_REDACTED_TEXT = "（点位表述已按合规要求移除）"


def _contains_absolute_point(text: str) -> bool:
    """绝对点位检测：价格（X 元）/ 点位区间（3500-3600 点）/ 绝对动词 / 裸数字点位（D5）。

    刻意不匹配"涨幅/涨跌幅 20%"（相对描述）与"围绕当前价位窄幅整理"（相对区间）——
    产品红线禁的是绝对价格/点位（PREDICTION_CHAT_PROMPT 语义）。"""
    if not text:
        return False
    if _PRICE_PATTERN.search(text):
        return True
    if _RANGE_PATTERN.search(text):
        return True
    if _POINT_PATTERN.search(text):
        return True
    return any(v in text for v in _ABSOLUTE_VERBS)


_HARD_VALIDATED_FIELDS = ("metric_projection", "evolution_narrative", "attribution_summary")


def _hard_validate_chat_prediction(prediction: PredictionResult, symbol: str) -> PredictionResult:
    """chat 预测后处理红线硬校验：命中绝对点位 → 剥离该字段并记独立日志（G5：不静默）。

    覆盖全文本字段（A6：narrative 是绕行通道）：顶层 evolution_narrative/attribution_summary
    以及每个 horizon 的 metric_projection。命中 → 用占位文案替换，绝不静默丢弃。"""
    changes: dict[str, object] = {}
    for fld in ("evolution_narrative", "attribution_summary"):
        val = getattr(prediction, fld, None)
        if isinstance(val, str) and _contains_absolute_point(val):
            logger.warning(
                "chat_prediction.hard_validation_failed",
                field=fld,
                symbol=symbol,
            )
            changes[fld] = _REDACTED_TEXT
    # horizon 级 metric_projection（prediction_jsonb 全文本覆盖，A6）
    new_horizons: list[object] = []
    for h in prediction.horizons:
        mp = getattr(h, "metric_projection", None)
        if isinstance(mp, str) and _contains_absolute_point(mp):
            logger.warning(
                "chat_prediction.hard_validation_failed",
                field="metric_projection",
                symbol=symbol,
            )
            new_horizons.append(h.model_copy(update={"metric_projection": _REDACTED_TEXT}))
        else:
            new_horizons.append(h)
    horizons_changed = (
        len(new_horizons) != len(prediction.horizons)
        or any(n is not o for n, o in zip(new_horizons, prediction.horizons))
    )
    if changes or horizons_changed:
        update = dict(changes)
        if horizons_changed:
            update["horizons"] = new_horizons
        prediction = prediction.model_copy(update=update)
    return prediction


async def _persist_chat_prediction(
    prediction: PredictionResult,
    snapshot: dict[str, object],
    due_dates: dict[str, str],
    approximate_horizons: list[str],
) -> dict[str, object] | None:
    """方案A：对话预判落库（Spec A §4.2/§11）。

    index/sector/stock 三类 target 均 → status=pending 纳入 16:00 到期验证（Spec B
    个股数据源已接入，prediction_validator 支持 6 位裸码/带后缀 ts_code——个股
    不再分流 skipped，个股对话预判成为个股验证/迭代的即时样本源）。落库失败不阻断
    返回值（"永不 500"）。
    """
    source_id = f"chat:{snapshot.get('symbol', '')}:{snapshot.get('trade_date', '')}"
    prediction_payload: dict[str, object] = prediction.model_dump(mode="json")
    payload: dict[str, object] = {
        "source_type": "chat_prediction",
        "source_id": source_id,
        "schema_version": prediction.schema_version,
        "prediction": prediction_payload,
        "due_dates": due_dates,
    }
    if approximate_horizons:
        payload["due_dates_approximate"] = approximate_horizons
    try:
        return await node_api.save_prediction(payload)
    except Exception as exc:
        logger.warning("chat_prediction.persist_failed", source_id=source_id, error=str(exc))
        return None


async def run_chat_prediction(
    snapshot: dict[str, object], news: list[dict[str, object]], context: dict[str, object]
) -> PredictionResult | None:
    """无溯源链的现状快照驱动预测入口（CHAT QA 对话内预测专用，Phase 4-1）。

    输入契约（Task 2+ 由 skill_executor 汇总 Evidence.raw 构造）：
    - snapshot：{"symbol", "trade_date", "quote"?, "flow"?,
      "quote_evidence_id"?, "flow_evidence_id"?}——quote/flow 分别对齐
      stock_snapshot raw.quote / capital_flow raw.flow 结构；flow 为可选
      （指数无个股资金流属"不适用"而非"缺失"）；
    - news：list[dict]，每项可选 evidence_id/id/source_id（无 id 项不可被引用）；
    - context：用户问题上下文（question/time_range 等），透传 LLM 参考。

    门禁：快照缺行情关键字段（quote 非空 dict、trade_date 可解析）→
    返回 None，由 synth_answer 走既有 D35 降级提示；flow 缺失/为空 dict 均
    通过门禁（指数场景，LLM 输入不携带 capital_flow 块，不编造指数资金流）。后处理：
    - prediction_status 强制 "hypothesis"（无溯源链不得 confirmed）；
    - evidence_ids 只保留输入快照/新闻存在项（过滤而非抛错，区别于 run_predict）；
    - 落库（Spec A §4.2/§9-2 方案 A）：恢复 _compute_due_dates 到期日计算，经
      _persist_chat_prediction 写入 prediction_records——index/sector 纳入 16:00
      到期验证，stock 分流 skipped（v1 验证器个股源未接，防 pending 堆积）。
    任一失败返回 None（"永不 500"铁律）。不产生交易指令。
    """
    gate_reason = _gate_chat_snapshot(snapshot)
    if gate_reason is not None:
        logger.info("chat_prediction.gate_skip", reason=gate_reason)
        return None
    try:
        prompt_input = _build_chat_prediction_input(snapshot, news, context)
        # Spec B §4.3：验证画像并入 LLM 输入（预判反哺；only 输入参考，异常/无 target 不阻断）
        prompt_input = await _enrich_chat_input_with_profile(
            prompt_input, str(snapshot.get("symbol", "") or ""),
        )
        # P10 计费口径：对齐 skill_executor 其它 skill，用 quick_think 单次调用
        # （deep_think 26-47s/次，chat UX 不可接受）；json_mode 结构化输出
        # （DeepSeek thinking 兼容，项目记忆 lesson 8）直接产出已解析的
        # PredictionResult，省去手动 raw 文本 + _strip_code_fences + validate。
        # Task4b 动态档位：driver 先于 prompt 组装提取，注入与后续 apply 复用同一值。
        # chat 无溯源因果链 → driver 保守回落 transient_market（classify_driver(None, kind)
        # 恒保守单 short；板块对话走 predict_sector 不经过此入口，kind 传对话标的默认 stock）。
        from aistock_agent.domain.prediction.prediction_horizon_policy import classify_driver

        driver_type = classify_driver(None, "stock")
        llm = _build_prediction_llm()
        messages = [
            SystemMessage(
                content=_inject_horizon_policy(
                    PREDICTION_CHAT_PROMPT, driver_type, "stock"
                )
            ),
            HumanMessage(content=json.dumps(prompt_input, ensure_ascii=False, indent=2)),
        ]
        structured = with_chat_structured_output(llm, PredictionResult)
        # 结构化输出 Runnable.ainvoke 返回 Any，显式 cast 收敛为 PredictionResult，
        # 避免下游（_normalize/_hard_validate/model_copy）被 Any 污染（mypy no-any-return）。
        prediction = cast("PredictionResult", await structured.ainvoke(messages))
        # Task4 动态档位：确定性强制层（spec §5.4）。抛 ValueError（结构性
        # 漏 short）→ 落入本函数外层 except → 返回 None（skill 层既有降级，不落脏 pending）。
        prediction = apply_horizon_policy(prediction, driver_type, "stock")
        # Spec A §4.1：anchor.direction 归一化兜底（json_mode 结构化输出同样适用，
        # direction 缺省 neutral，LLM 不产时按文本确定性提取，不 parse_failed）
        prediction = _normalize_conditions_anchor_direction(prediction)
        allowed = _collect_chat_evidence_ids(snapshot, news)
        prediction = prediction.model_copy(
            update={
                "prediction_status": "hypothesis",
                "evidence_ids": [sid for sid in prediction.evidence_ids if sid in allowed],
            }
        )
        # P0-3：红线硬校验（chat 专属；run_predict 允许点位区间，不做此校验）
        prediction = _hard_validate_chat_prediction(
            prediction, str(snapshot.get("symbol", "")))
        # A3 确定性钳制：confidence 后处理覆盖（与 run_predict 同一后处理；拉取失败不钳制）
        try:
            records = await node_api.list_verified_predictions(limit=500)
        except Exception:
            records = None
        stats = _load_horizon_stats(records or [])
        for h in prediction.horizons:
            conf, source = _apply_confidence_cap(
                h.horizon,
                h.confidence,
                stats,
                mid_enabled=settings.prediction_conf_cap_mid != "high",
            )
            h.confidence = cast("Literal['high', 'medium', 'low']", conf)
            h.confidence_source = cast("Literal['llm', 'deterministic'] | None", source)
        # Spec A §4.2/§9-2（方案 A）：恢复到期日计算并落库。chat 预判 index/sector
        # 纳入 16:00 到期验证；stock 由 _persist_chat_prediction 分流 skipped。越年
        # 近似档经 due_dates_approximate 显式标记。
        due_dates, approximate_horizons = _compute_due_dates(
            str(snapshot["trade_date"]), prediction.horizons,
        )
        await _persist_chat_prediction(
            prediction, snapshot, due_dates, approximate_horizons,
        )
        # A2 独立源冲突检测接线：确定性方向提取自输入（LLM 不产数值）；结果仅作为
        # 独立证据字段，绝不覆盖 confidence（佐证信号 ≠ 置信度）。run_predict 路径
        # 无此接线——输入仅指数行情方向，恒 insufficient，不误报。
        inputs = _corroboration_inputs(snapshot, news)
        prediction.evidence_corroboration = corroborate_evidence(
            direction=prediction.horizons[0].direction,
            quote_dir=inputs[0],
            flow_dir=inputs[1],
            news_dirs=inputs[2],
        )
        return prediction
    except Exception as exc:
        logger.warning("chat_prediction.failed", error=str(exc), exc_info=True)
        return None


async def _market_trace_brief(report_date: str) -> str:
    """当日大盘 review 结论摘要（Spec D · 板块预判级联输入组装）。

    取 review 持久化 content.display_report.summary（大盘结论一句话摘要，
    即 review.py _build_review_report 的 artifact.trace_summary）；
    报告缺失/结构不符/读取异常 → 返回 ""（级联降级，不阻断板块预判）。
    """
    try:
        report = await node_api.get_analysis_report(
            report_type="review", report_date=report_date
        )
    except Exception as exc:
        logger.debug("sector_prediction.market_brief_read_failed", error=str(exc))
        return ""
    content = report.get("content") if isinstance(report, dict) else None
    display = content.get("display_report") if isinstance(content, dict) else None
    summary = display.get("summary") if isinstance(display, dict) else None
    if isinstance(summary, str) and summary:
        return summary
    return ""


def _collect_sector_evidence_ids(
    sector_snapshot: dict[str, object], sector_id: str
) -> set[str]:
    """板块预判输入可引用证据 id：确定性 ``sector:{ts_code}`` + 快照内显式 evidence_id 条目。

    对齐 run_chat_prediction 语义：quote/flow 用确定性 id、news 仅带 evidence_id 的
    条目可被引用——板块场景下板块主体恒带确定性 id（sector:{internal_id}），
    快照内 dict/list 条目显式携带 evidence_id 时同样可引用，无 id 项不可引用。
    """
    ids = {sector_id}
    candidates: list[dict[str, object]] = []
    for value in sector_snapshot.values():
        if isinstance(value, dict):
            candidates.append(value)
        elif isinstance(value, list):
            candidates.extend(item for item in value if isinstance(item, dict))
    for item in candidates:
        eid = item.get("evidence_id")
        if isinstance(eid, str) and eid:
            ids.add(eid)
    return ids


async def _sector_prediction_core(
    *,
    report_date: str,
    sector: dict[str, object],
    sector_evidence_id: str,
    sector_snapshot: dict[str, object],
    market_brief: str,
    extra_input: dict[str, object] | None = None,
    resolved_target: Target | None = None,
) -> PredictionResult | None:
    """板块预判 LLM 结构化链（生产/回放共用，Spec D · 预判环）。

    构造 prompt_input（sector_snapshot_driven 形态）→ quick_think json_mode
    结构化输出（P10 计费口径，DeepSeek thinking 兼容）→ 后处理管线：
    - anchor.direction 归一化兜底（_normalize_conditions_anchor_direction）；
    - evidence_ids 只留输入存在项（_collect_sector_evidence_ids，过滤而非抛错）；
    - prediction_status 强制 "hypothesis"（级联 brief 仅输入上下文，非因果链证据）；
    - P0-3 点位红线 _hard_validate_chat_prediction（板块不产绝对点位）；
    - A3 确定性钳制（confidence 后处理覆盖，拉取失败不钳制）；
    - target 归一（Task 0.5b）：resolved_target 存在时一律覆盖为 resolved ts_code。
    生产路径（predict_sector resolve 后）与回放路径（_replay_predict_sector_from_case）
    调同一管线——后处理语义严格一致，杜绝复制漂移。LLM/解析任一失败返回 None
    （对齐 run_chat_prediction 契约，永不 500）。
    """
    try:
        prompt_input: dict[str, object] = {
            "input_mode": "sector_snapshot_driven",
            "report_date": report_date,
            "sector": sector,
            "sector_evidence_id": sector_evidence_id,
            "sector_snapshot": sector_snapshot,
            "market_trace_brief": market_brief,
        }
        # P4 回放：历史验证结果反馈并入输入（recorded prediction + verification
        # entries），LLM 据此按变体逻辑重出预判（对齐 run_predict 的 replay_context）。
        # Task 0.5：生产路径同键并入板块验证画像（predict_sector 注入 validation_profile）。
        if extra_input:
            prompt_input = {**prompt_input, **extra_input}
        # Task4b 动态档位：driver 先于 prompt 组装提取，注入与后续 apply 复用同一值。
        # 板块 driver 依级联上下文归类（大盘结论摘要 market_trace_brief / 预留
        # driver_category），无 → sector_rotation（白名单 short+mid）。
        driver_type = _extract_driver_for_sector(
            {"market_trace_brief": market_brief, **sector_snapshot}
        )
        llm = _build_prediction_llm()
        messages = [
            SystemMessage(
                content=_inject_horizon_policy(
                    PREDICTION_CHAT_PROMPT, driver_type, "sector"
                )
            ),
            HumanMessage(content=json.dumps(prompt_input, ensure_ascii=False, indent=2)),
        ]
        # 结构化输出 Runnable.ainvoke 返回 Any，显式 cast 收敛为 PredictionResult
        # （同 run_chat_prediction，避免下游被 Any 污染，mypy no-any-return）。
        structured = with_chat_structured_output(llm, PredictionResult)
        prediction = cast("PredictionResult", await structured.ainvoke(messages))
        # scenario_keywords 遵循防御（2026-09-03）：仅靠文字约束模型可能整批漏输出
        # （无 JSON 示例时 12/12 全空）——全 conditions 都空时重试一次；JSON 示例已
        # 让一次通过率接近 100%，此兜底只在低概率遗漏时多一次调用。
        if prediction.conditions and all(
            not c.scenario_keywords for c in prediction.conditions
        ):
            logger.info(
                "sector_prediction.scenario_keywords_empty_retry",
                sector=sector.get("name"),
            )
            prediction = cast("PredictionResult", await structured.ainvoke(messages))
        # Task4 动态档位：确定性强制层（spec §5.4）。抛 ValueError（结构性漏 short）
        # → 外层 except → None 降级。
        prediction = apply_horizon_policy(prediction, driver_type, "sector")
        prediction = _normalize_conditions_anchor_direction(prediction)
        allowed = _collect_sector_evidence_ids(sector_snapshot, sector_evidence_id)
        # 无溯源链不得 confirmed；证据只保留输入存在项（过滤而非抛错，对齐 chat）
        prediction = prediction.model_copy(
            update={
                "prediction_status": "hypothesis",
                "evidence_ids": [sid for sid in prediction.evidence_ids if sid in allowed],
            }
        )
        # P0-3 红线硬校验：板块不产绝对点位（命中 → 占位文案替换 + 独立日志，不静默）
        prediction = _hard_validate_chat_prediction(
            prediction, str(sector.get("name") or ""))
        # A3 确定性钳制：confidence 后处理覆盖（与 run_predict/chat 同一后处理；拉取失败不钳制）
        try:
            records = await node_api.list_verified_predictions(limit=500)
        except Exception:
            records = None
        stats = _load_horizon_stats(records or [])
        for h in prediction.horizons:
            conf, source = _apply_confidence_cap(
                h.horizon,
                h.confidence,
                stats,
                mid_enabled=settings.prediction_conf_cap_mid != "high",
            )
            h.confidence = cast("Literal['high', 'medium', 'low']", conf)
            h.confidence_source = cast("Literal['llm', 'deterministic'] | None", source)
        # Task 0.5b 写入侧归一（画像匹配闭环）：板块 target 一律以 resolved ts_code 为准
        # —— 板块所用 PREDICTION_CHAT_PROMPT 未要求顶层 target（只有 horizons[].target
        # 自由文本，按 prompt 常写"上证指数"），落库 target 为 None 会让画像匹配
        # （_record_target 结构化优先）恒 miss（n=0）。此处直接采用 sector_target_from_resolved
        # 产出的 resolved Target（internal_id=code=ts_code），不复用
        # _repair_llm_target_internal_id（那条是 make_target(name) 的补全兜底，板块名会
        # 退化成剥后缀名 → 与画像 key 口径冲突）。resolved 缺失（回放态无 ts_code）→
        # 不伪造 target（保持原样，可能是 None），warning 留痕。
        if resolved_target is not None:
            prediction = prediction.model_copy(update={"target": resolved_target})
        else:
            logger.warning(
                "sector_prediction.target_unresolved",
                sector=sector.get("name"),
                llm_target=prediction.target.internal_id if prediction.target else None,
            )
        return prediction
    except Exception as exc:
        logger.warning("sector_prediction.failed", error=str(exc), exc_info=True)
        return None


async def _replay_predict_sector_from_case(*, report_date: str) -> PredictionResult | None:
    """回放态板块预判（Spec D 迭代回放，对齐 P4 _replay_predict_from_case）。

    REPLAY_CASE_ID 存在时由 predict_sector 顶部转调。prediction 产片源
    （prediction_verified_scan）case.meta 落 {target, trade_date, prediction,
    verification}——据此从 case meta 重建输入（无 DB/无 resolve/不落库）：
    - meta.trade_date 与入参 report_date 不一致 → TraceUnavailableError（对齐
      _replay_predict_from_case 校验语义，防切片错位）；
    - target 作板块名锚（回放态无 ts_code，evidence 过滤收敛到空快照允许集）；
    - recorded prediction + verification entries 作 replay 反馈并入 prompt_input，
      LLM 按变体逻辑重出预判，评估端与同一 verification entries 对比评分。
    返回新 PredictionResult|None（run_once 序列化为 final_response，
    evaluate_verification 消费）。
    """
    from aistock_agent.iterate.case_builder import load_case

    case_id = os.environ.get("REPLAY_CASE_ID", "")
    if not case_id:
        return None
    case = load_case(case_id)
    meta = case.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    meta_trade_date = str(meta.get("trade_date") or "")
    if meta_trade_date and meta_trade_date != report_date:
        raise TraceUnavailableError(
            "replay sector case meta trade_date "
            f"{meta_trade_date} != report_date {report_date}"
        )
    target = str(meta.get("target") or "")
    if not target:
        logger.info("sector_prediction.replay_missing_target", case_id=case_id)
        return None
    prediction = meta.get("prediction")
    prediction = prediction if isinstance(prediction, dict) else {}
    verification = meta.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    replay_input: dict[str, object] = {
        "replay": True,
        "recorded_prediction": prediction,
        "verification_feedback": [
            v for v in verification.values() if isinstance(v, dict)
        ],
        # 回放态无当日大盘结论：级联降级为空串（对齐 _market_trace_brief 失败语义）
        "market_trace_brief": "",
    }
    if target:
        replay_input["target"] = target
    return await _sector_prediction_core(
        report_date=meta_trade_date or report_date,
        sector={"kind": "sector", "name": target},
        sector_evidence_id="",  # 回放无 resolve → 无真实 ts_code，不设伪证据前缀
        sector_snapshot={},
        market_brief="",
        extra_input=replay_input,
    )


async def predict_sector(
    *,
    report_date: str,
    sector_name: str,
    sector_snapshot: dict[str, object],
    extraction_source: str = "",
    attribution_weak: bool = False,
) -> PredictionResult | None:
    """板块预判入口（Spec D · 预判环 · 级联输入组装）。

    级联 = 输入组装非事件驱动：内部拉当日大盘 review 结论摘要作上下文
    （_market_trace_brief，失败降级 ""），不订阅事件、不新增触发方式。
    板块 Target 解析失败（resolve_sector_target → None）→ 返回 None 不产出
    （无法解析即无法验证，无产出优于编造）。

    落库前 fail-safe 幂等（Task 0.1）：同 source_id 已有记录 → 跳过不产。
    source_id 口径（Task 0.2）与批量路径 sector_wind_prediction 统一为
    `sector:{resolved 权威名}:{YYYY-MM-DD}`（raw 名随别名漂移会导致同板块两条记录）。

    REPLAY 回放态（Spec D 迭代回放）：REPLAY_CASE_ID 环境变量存在时顶部转调
    `_replay_predict_sector_from_case`——从 case slice meta 重建输入（无 DB 访问）、
    并入验证反馈，且不落库（回放只读；save_prediction → post no-op 兜底双保险）。

    LLM 结构化链与后处理统一走 `_sector_prediction_core`（生产/回放共用）：
    - prediction_status 强制 "hypothesis"（级联 brief 仅输入上下文，非因果链证据）；
    - 点位红线 _hard_validate_chat_prediction（板块预判不产绝对点位，P0-3 不回退）；
    - evidence_ids 过滤按输入存在项（_collect_sector_evidence_ids，对齐 chat）；
    - A3 置信钳制 + _compute_due_dates 复用既有后处理。
    - Task 9.1：`extraction_source`/`attribution_weak`（板块提取弱依据标记）系统填充
      写入产物留痕，不影响触发与输出语义。
    落库 source_type="sector_prediction"（验证环回扫 conditions[]）；落库失败仅
    warning 不阻断（永不 500）。任一失败返回 None（对齐 run_chat_prediction 契约）。
    """
    if os.environ.get("REPLAY_CASE_ID"):
        # P4/Spec D 回放态：从 case slice meta 重建输入，回放只读不落库
        return await _replay_predict_sector_from_case(report_date=report_date)
    resolved = await resolve_sector_target(sector_name)
    if resolved is None:
        logger.info("sector_prediction.unresolved_target", sector_name=sector_name)
        return None
    target = sector_target_from_resolved(sector_name, resolved)
    # source_id 口径与批量路径（sector_wind_prediction）统一为 resolved 权威名：
    # raw 名（review 快照名/候选名）会随别名漂移，导致同板块同日两条记录、批量侧
    # 幂等查询看不到级联写入的记录。日志同时带 raw 名便于排查。
    source_id = f"sector:{target.name}:{report_date}"
    try:
        existing = await node_api.list_predictions(source_id)
    except Exception:  # noqa: BLE001 —— fail-safe：查询失败宁可不生成，也不覆盖
        logger.warning(
            "sector_predict_idempotent_check_failed",
            source_id=source_id,
            sector_name=sector_name,
        )
        return None
    if existing:
        logger.info(
            "sector_predict_idempotent_skipped",
            source_id=source_id,
            sector_name=sector_name,
        )
        return None
    try:
        market_brief = await _market_trace_brief(report_date)
        sector_id = f"sector:{target.internal_id}"
        # Task 0.5：板块画像注入（对齐大盘 run_predict/_enrich_market_predict_input）——
        # target 用 resolved ts_code（sector_target_from_resolved，internal_id=ts_code）；
        # 无画像/读取失败 → 空 dict 不并入（省略该块，不报错、不阻断产出）。
        profile_input = await _enrich_predict_input_for_target({}, target)
        # P2' 依据增强（spec §4.2）：注入该板块在当日链上的 events（≤5，未入链则省略）
        # + 中台匹配事件（≤3）；板块名同时用 raw 名与 resolved 名匹配（链 children
        # 用溯源侧名、批量路径用 resolved 名，两口径都要能命中）。
        # market_summary=None：板块入口不注入 attribution_summary（大盘结论已由
        # market_trace_brief 承载，避免同义键重复）。
        event_block, input_event_refs = await _build_event_input(
            report_date, [sector_name, target.name]
        )
        prediction = await _sector_prediction_core(
            report_date=report_date,
            sector=target.model_dump(mode="json"),
            sector_evidence_id=sector_id,
            sector_snapshot=sector_snapshot,
            market_brief=market_brief,
            extra_input={**profile_input, **event_block},
            # Task 0.5b：写入侧归一 prediction.target 为 resolved ts_code（画像匹配闭环；
            # LLM 侧 prompt 不产顶层 target，缺则落库 target=None → 画像恒 miss）
            resolved_target=target,
        )
        if prediction is None:
            return None
        # 依据增强留痕（spec §4.2）：注入事件 id/ref 写入产物（系统填充，非 LLM 产出）
        # Task 9.1：弱依据留痕（板块提取来源 + 弱标记）同批系统填充——板块提取走候选链/
        # 快照兜底时点亮，主链命中保持 False/""（展示层据此提示证据不足，不改预判语义）
        prediction = prediction.model_copy(
            update={
                "input_event_refs": input_event_refs,
                "attribution_weak": attribution_weak,
                "extraction_source": extraction_source,
            }
        )
        # 到期日确定性计算（越年近似档显式标记，P2 裁决语义）
        due_dates, approximate_horizons = _compute_due_dates(
            report_date, prediction.horizons,
        )
        # 规则 3/16：只引用 sector_trace 落库报告里真实存在的板块 judgment_id。
        try:
            sector_trace_report = await node_api.get_analysis_report_quiet(
                "sector_trace", report_date
            )
        except Exception:  # noqa: BLE001 - 血缘读取失败不阻断预测
            sector_trace_report = None
        sector_trace_id = extract_sector_trace_judgment_id(
            sector_trace_report, [sector_name, target.name]
        )
        if sector_trace_id:
            sector_parent_ids = [sector_trace_id]
            sector_parent_status: ParentStatus = "ok"
            sector_relation = select_relation(
                parent_judgment_ids=sector_parent_ids,
                current=JudgmentSnapshot(),
                parent=None,
                intent="explain",
                parent_available=True,
            ).relation
        else:
            sector_parent_ids = []
            sector_parent_status = "parent_missing"
            sector_relation = None
        attach_prediction_lineage(
            prediction,
            profile="prediction_sector",
            report_date=report_date,
            parent_judgment_ids=sector_parent_ids,
            relation=sector_relation,
            scope=f"sector:{sector_name}",
            parent_status=sector_parent_status,
        )
        payload: dict[str, object] = {
            "source_type": "sector_prediction",
            "source_id": source_id,
            "schema_version": prediction.schema_version,
            "prediction": prediction.model_dump(mode="json"),
            "due_dates": due_dates,
        }
        if approximate_horizons:
            payload["due_dates_approximate"] = approximate_horizons
        try:
            await node_api.save_prediction(payload)
        except Exception as exc:
            # 落库失败仅 warning 不阻断返回（永不 500，对齐 save_prediction 契约）
            logger.warning(
                "sector_prediction.persist_failed", source_id=source_id, error=str(exc),
            )
        return prediction
    except Exception as exc:
        logger.warning("sector_prediction.failed", error=str(exc), exc_info=True)
        return None


async def _stock_prediction_core(
    *,
    report_date: str,
    stock: dict[str, object],
    stock_evidence_id: str,
    stock_snapshot: dict[str, object],
    extra_input: dict[str, object] | None = None,
) -> PredictionResult | None:
    """个股预判 LLM 结构化链（生产/回放共用，Spec D 同构 · 个股预判入口）。

    构造 prompt_input（stock_snapshot_driven 形态）→ quick_think json_mode 结构化
    输出 → 后处理管线（direction 归一化 / evidence 只留输入存在项 / 强制 hypothesis /
    P0-3 点位红线 / A3 置信钳制）。生产路径（predict_stock）与回放路径
    （_replay_predict_stock_from_case）调同一管线——后处理语义严格一致不漂移。
    任一失败返回 None（对齐 run_chat_prediction 契约，永不 500）。
    """
    try:
        prompt_input: dict[str, object] = {
            "input_mode": "stock_snapshot_driven",
            "report_date": report_date,
            "stock": stock,
            "stock_evidence_id": stock_evidence_id,
            "stock_snapshot": stock_snapshot,
        }
        if extra_input:
            prompt_input = {**prompt_input, **extra_input}
        # Task4b 动态档位：prompt 注入白名单实例，model_validate 后下方 apply_horizon_policy
        # 强制层复用同一 driver_type（spec §5.4）——个股 chat 无溯源因果链，driver 按其
        # target kind=stock 用 classify_driver 保守回落 transient_market。
        from aistock_agent.domain.prediction.prediction_horizon_policy import classify_driver

        driver_type = classify_driver(None, "stock")
        llm = _build_prediction_llm()
        messages = [
            SystemMessage(
                content=_inject_horizon_policy(
                    PREDICTION_CHAT_PROMPT, driver_type, "stock"
                )
            ),
            HumanMessage(content=json.dumps(prompt_input, ensure_ascii=False, indent=2)),
        ]
        # 结构化输出 Runnable.ainvoke 返回 Any，显式 cast 收敛为 PredictionResult
        structured = with_chat_structured_output(llm, PredictionResult)
        prediction = cast("PredictionResult", await structured.ainvoke(messages))
        # Task4 动态档位：确定性强制层（spec §5.4，对齐 run_chat_prediction chat 语义）——
        # 越界裁剪/short 恒产/required degraded+omitted 留痕。driver 与 prompt 注入同一值
        # （transient_market）。抛 ValueError（结构性漏 short）→ 外层 except → 返回 None 降级。
        prediction = apply_horizon_policy(prediction, driver_type, "stock")
        prediction = _normalize_conditions_anchor_direction(prediction)
        allowed = _collect_sector_evidence_ids(stock_snapshot, stock_evidence_id)
        # 无溯源链不得 confirmed；证据只保留输入存在项（过滤而非抛错）
        prediction = prediction.model_copy(
            update={
                "prediction_status": "hypothesis",
                "evidence_ids": [sid for sid in prediction.evidence_ids if sid in allowed],
            }
        )
        # P0-3 红线硬校验：个股预判不产绝对点位（命中 → 占位文案替换 + 独立日志）
        prediction = _hard_validate_chat_prediction(
            prediction, str(stock.get("name") or ""))
        # A3 确定性钳制：confidence 后处理覆盖（拉取失败不钳制）
        try:
            records = await node_api.list_verified_predictions(limit=500)
        except Exception:
            records = None
        stats = _load_horizon_stats(records or [])
        for h in prediction.horizons:
            conf, source = _apply_confidence_cap(
                h.horizon,
                h.confidence,
                stats,
                mid_enabled=settings.prediction_conf_cap_mid != "high",
            )
            h.confidence = cast("Literal['high', 'medium', 'low']", conf)
            h.confidence_source = cast("Literal['llm', 'deterministic'] | None", source)
        return prediction
    except Exception as exc:
        logger.warning("stock_prediction.failed", error=str(exc), exc_info=True)
        return None


async def _replay_predict_stock_from_case(*, report_date: str) -> PredictionResult | None:
    """回放态个股预判（对齐 P4 _replay_predict_sector_from_case）。

    REPLAY_CASE_ID 存在时由 predict_stock 顶部转调。prediction 产片源
    （prediction_verified_scan）case.meta 落 {target, trade_date, prediction,
    verification}——target 即个股 code（6 位裸码或带后缀 ts_code，对话 chat 通道
    落 6 位裸码；验证器/迭代样本源不限 source_type）。从 case meta 重建输入
    （无 DB/无网络/不落库）：recorded prediction + verification entries 作回放
    反馈，LLM 按变体逻辑重出预判，评估端与同一 verification entries 对比评分。
    """
    from aistock_agent.iterate.case_builder import load_case

    case_id = os.environ.get("REPLAY_CASE_ID", "")
    if not case_id:
        return None
    case = load_case(case_id)
    meta = case.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    meta_trade_date = str(meta.get("trade_date") or "")
    if meta_trade_date and meta_trade_date != report_date:
        raise TraceUnavailableError(
            "replay stock case meta trade_date "
            f"{meta_trade_date} != report_date {report_date}"
        )
    target = str(meta.get("target") or "")
    if not target:
        logger.info("stock_prediction.replay_missing_target", case_id=case_id)
        return None
    prediction = meta.get("prediction")
    prediction = prediction if isinstance(prediction, dict) else {}
    verification = meta.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    code, kind = resolve_index_or_stock_code(target)
    if kind != "stock":
        # target 非个股 code（中文名等）→ 无法作为回放标的，如实不产出
        logger.info("stock_prediction.replay_non_stock_target", target=target)
        return None
    replay_input: dict[str, object] = {
        "replay": True,
        "recorded_prediction": prediction,
        "verification_feedback": [
            v for v in verification.values() if isinstance(v, dict)
        ],
    }
    if target:
        replay_input["target"] = target
    return await _stock_prediction_core(
        report_date=meta_trade_date or report_date,
        stock={"kind": "stock", "name": target, "code": code or ""},
        stock_evidence_id=f"stock:{code}",
        stock_snapshot={},
        extra_input=replay_input,
    )


async def predict_stock(
    *,
    report_date: str,
    stock_code: str,
    stock_snapshot: dict[str, object],
) -> PredictionResult | None:
    """个股预判统一入口（Spec D 同构 · 个股预判环，对话/服务层通道共用落点）。

    stock_code 接受 6 位裸码或带交易所后缀 ts_code（Target.internal_id 形态，
    与验证器归一一致）；非个股 code（指数别名/板块名/中文名）→ None 不产出
    （验证器无 name→code 通道，宁缺毋滥）。

    REPLAY 回放态（个股验证驱动迭代）：REPLAY_CASE_ID 存在时顶部转调
    `_replay_predict_stock_from_case`——从 case slice meta 重建输入、不落库。

    LLM 链与后处理统一走 `_stock_prediction_core`（生产/回放共用）。落库
    source_type="stock_prediction"（source_id=stock:{code}:{date}，Node 幂等
    upsert），status 默认 pending → 16:00 到期验证 → 画像 → 迭代样本。
    """
    if os.environ.get("REPLAY_CASE_ID"):
        # P4/Spec D 回放态：从 case slice meta 重建输入，回放只读不落库
        return await _replay_predict_stock_from_case(report_date=report_date)
    name = (stock_code or "").strip()
    if not name:
        logger.info("stock_prediction.unresolved_stock", stock_code=stock_code)
        return None
    code, kind = resolve_index_or_stock_code(name)
    if kind != "stock" or not code:
        # 非个股 code：不误产（个股预判入口只服务股票；指数/板块走各自入口）
        logger.info("stock_prediction.non_stock_target", target=name, kind=kind)
        return None
    try:
        prediction = await _stock_prediction_core(
            report_date=report_date,
            stock={"kind": "stock", "name": name, "code": code},
            stock_evidence_id=f"stock:{code}",
            stock_snapshot=stock_snapshot,
        )
        if prediction is None:
            return None
        # 到期日确定性计算（越年近似档显式标记，P2 裁决语义）
        due_dates, approximate_horizons = _compute_due_dates(
            report_date, prediction.horizons,
        )
        source_id = f"stock:{code}:{report_date}"
        payload: dict[str, object] = {
            "source_type": "stock_prediction",
            "source_id": source_id,
            "schema_version": prediction.schema_version,
            "prediction": prediction.model_dump(mode="json"),
            "due_dates": due_dates,
        }
        if approximate_horizons:
            payload["due_dates_approximate"] = approximate_horizons
        try:
            await node_api.save_prediction(payload)
        except Exception as exc:
            logger.warning(
                "stock_prediction.persist_failed", source_id=source_id, error=str(exc),
            )
        return prediction
    except Exception as exc:
        logger.warning("stock_prediction.failed", error=str(exc), exc_info=True)
        return None


def render_prediction_markdown(prediction: PredictionResult) -> str:
    """从已验证的 PredictionResult 渲染展示层 Markdown（可复用于各 agent）。"""
    status_map = {"confirmed": "已确认", "hypothesis": "假设推演", "insufficient": "证据不足"}
    phase_map = {
        "building": "影响形成",
        "peaking": "影响高峰",
        "decaying": "影响衰减",
        "returning": "回归常态",
    }
    horizon_label = {"short": "短线(1-5交易日)", "mid": "中线(1-4周)", "long": "长线(1-6月)"}
    lines: list[str] = []
    lines.append("## 影响持续性预判")
    lines.append(
        f"- 预测状态：{status_map.get(prediction.prediction_status, prediction.prediction_status)}"
    )
    if prediction.attribution_summary:
        lines.append(f"- 结论：{prediction.attribution_summary}")
    for h in prediction.horizons:
        label = horizon_label.get(h.horizon, h.horizon)
        lines.append(
            f"- **{label}**：{h.remaining_estimate}｜阶段：{phase_map.get(h.phase, h.phase)}"
            f"｜方向：{h.direction}｜置信：{h.confidence}"
        )
        lines.append(f"  - 验证对象：{h.target}｜预期：{h.metric_projection}")
    if prediction.evolution_steps:
        lines.append("- 演化路径：")
        for step in prediction.evolution_steps:
            lines.append(f"  - {step.label}：{step.text}")
    elif prediction.evolution_narrative:
        lines.append(f"- 演化路径：{prediction.evolution_narrative}")
    if prediction.risks:
        lines.append("- 风险因素：")
        for risk in prediction.risks:
            lines.append(f"  - {risk.factor}：{risk.invalidation}")
    lines.append("")
    return "\n".join(lines)
