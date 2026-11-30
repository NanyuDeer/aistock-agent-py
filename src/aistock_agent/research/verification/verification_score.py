"""验证评分（门侧，确定性、禁 LLM）——从 iterate 剥离出来的「结果验证」评分器。

口径（总纲 §7.15.2）：验证能力按两种语义切分，与生成/迭代分离（judgment 与 execution 分离）：

- **结果验证（outcome，验证门 gate）**：本模块——方向预判、条件成立、量级阈值的确定性
  hit/miss/命中率评分，**禁 LLM**。对应主流架构的「验证门」：只查确定性事实，不给定性判断。
- **过程验证（process，审查者 reviewer）**：溯源归因、因果链、主因判断——证据可追溯 +
  时间顺序一致 + 反证强度 + 停止条件。由 ``debate_gate`` / ``risk_override`` / 方法卡
  ``falsification_conditions``/``stop_conditions`` 承载，不产「对/错」，只查推理过程合规。

本模块原位于 ``iterate/evaluator.py``（与 LLM 归因评分 ``evaluate_attribution`` 混在一起），
2026-11-28 轻量剥离到此：iterate 通过 re-export 保持向后兼容（``from aistock_agent.iterate
.evaluator import evaluate_verification`` 仍可用），不破坏 run_case / regression_golden /
variant_engine 的现有引用。

纯函数/确定性逻辑，不触网、不调 LLM、不读系统时间。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field


@dataclass
class VerificationScore:
    """预判验证评分（Spec C §4.2，与归因评分器并列不混用）。

    - 基础分 hit_rate：到期命中率（确定性，来自验证 entry）
    - direction_score：方向维度（预测 direction 与到期实际方向一致性）
    - condition_met_rate：条件成立命中率（存在 False entry 时；仅 true 无参照 → None）
    - miss_insights：失效模式归类（strong_reversal/plain_miss）
    - total/score：按 present 维度权重重归一化后的综合分
    - available_weight：剔除无对比对象维度后的可用权重和（对齐 ScoreDetail）
    """

    hit_rate: float
    direction_score: float
    condition_met_rate: float | None
    miss_insights: list[dict[str, object]]
    total: float
    n: int
    score: float = 0.0  # 降级/空样本时为 0；有判档时等于 total
    gap_analysis: str = field(default="")
    available_weight: float = 1.0

    def __post_init__(self) -> None:
        # 兼容测试/调用方读取 score：有可用权重时 score 即综合分，否则 0
        if self.available_weight > 0:
            self.score = self.total


# neutral 方向判定阈值（横盘命中，对齐 validation _NEUTRAL_PCT_THRESHOLD 语义）
_NEUTRAL_PCT = 0.5
# 维度权重：基础分 hit_rate / 方向维度 / condition 维度
_W_HIT = 0.5
_W_DIRECTION = 0.3
_W_CONDITION = 0.2


def _extract_prediction_direction(
    prediction: object, horizon: str, condition_index: int | None
) -> str | None:
    """从 prediction（PredictionResult 或 dict）取某档/某条件的方向。

    返回 bullish/bearish/neutral；无法解析返回 None（该 entry 不参与方向维度）。
    """
    if hasattr(prediction, "horizons") and hasattr(prediction, "conditions"):
        # PredictionResult / 类 dict 对象
        horizons = prediction.horizons
        conds = prediction.conditions
    elif isinstance(prediction, dict):
        horizons = prediction.get("horizons")
        conds = prediction.get("conditions")
    else:
        return None
    if condition_index is not None:
        # condition entry → 用 conditions[condition_index].anchor.direction
        cl = conds if isinstance(conds, list) else []
        if 0 <= condition_index < len(cl):
            cond = cl[condition_index]
            anchor = getattr(cond, "anchor", None)
            if isinstance(anchor, dict):
                d = anchor.get("direction")
                return d if isinstance(d, str) else None
            d = getattr(anchor, "direction", None)  # PredictionAnchor / 类 dict 对象
            return d if isinstance(d, str) else None
        return None
    # horizon entry → 用 horizons[].direction（匹配 horizon 名）
    hl = horizons if isinstance(horizons, list) else []
    for h in hl:
        name = getattr(h, "horizon", None) if not isinstance(h, dict) else h.get("horizon")
        if name != horizon:
            continue
        if isinstance(h, dict):
            d = h.get("direction")
            return d if isinstance(d, str) else None
        d = getattr(h, "direction", None)  # PredictionHorizon / 类 dict 对象
        return d if isinstance(d, str) else None
    return None


def _parse_actual_pct(actual: object) -> float | None:
    """解析 entry.actual 涨跌幅字符串（"+2.00%"→2.0、"-3.00%"→-3.0）。失败返回 None。"""
    if not isinstance(actual, str) or not actual:
        return None
    m = re.search(r"[-+]?\d+(?:\.\d+)?", actual)
    return float(m.group(0)) if m else None


def _actual_direction_matches(pred_dir: str, pct: float | None) -> bool | None:
    """预测方向与实际涨跌幅符号一致性：True=一致 / False=相反 / None=无法判定。"""
    if pct is None:
        return None
    if pred_dir == "bullish":
        return pct > 0
    if pred_dir == "bearish":
        return pct < 0
    # neutral：横盘（|pct| 低于阈值）视为一致
    return abs(pct) < _NEUTRAL_PCT


def _classify_miss_insights(entries: list[dict[str, object]]) -> list[dict[str, object]]:
    """失效模式归类（对齐 prediction_stats._classify_miss_patterns 语义）。

    仅凭结构化 grade 字段归类，不解析自然语言 reason（防 LLM 文案抖动漂移）：
    - ``strong_reversal``：grade=strong_miss（窗口内反向幅度充足，强反向失败）
    - ``plain_miss``：其余 miss（方向未兑现，无强反向信号）
    """
    counts: dict[str, int] = {}
    for e in entries:
        if e.get("result") != "miss":
            continue
        label = "strong_reversal" if e.get("grade") == "strong_miss" else "plain_miss"
        counts[label] = counts.get(label, 0) + 1
    return [
        {"pattern": p, "count": c}
        for p, c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    ]


def evaluate_verification(
    prediction: object,
    verification_entries: list[dict[str, object]],
) -> VerificationScore:
    """对预判在某 target 的到期验证结果评分（确定性，无 LLM）。

    与归因评分器（evaluate_attribution）并列不混用（双链路分离，对齐全局 §3.4/Spec C §4.2）：
    预判迭代的"标准答案"= 到期验证结果（hit/miss/condition_met），非归因对照。

    维度：
    - 基础分 hit_rate（权重 0.5）：非 approximate 且 result∈{hit, miss} 的命中率。
    - 方向维度 direction_score（0.3）：预测 direction 与到期实际方向符号一致性。
    - condition 维度 condition_met_rate（0.2）：condition_met 成立命中率。**仅当存在
      `condition_met is False` 的 entry 时**才参与（第①段只写 true，无 false 参照的全 true
      样本不算命中率，见终审 #4），否则该维度剔除并按 present 维度重归一化。
    按 present 维度权重重归一化（对齐 evaluate_attribution 的 available_weight）。

    空/无判档样本：返回降级 VerificationScore（total=0，gap 标注"无已验证样本"），不触发迭代。
    "时点锚定"（✓）：本函数只消费 ``verification_entries``（到期后快照），可安全回放。
    """
    scoped = [e for e in verification_entries if isinstance(e, dict)]
    judged = [e for e in scoped if e.get("result") in {"hit", "miss"} and not e.get("approximate")]
    if not judged:
        default = VerificationScore(
            hit_rate=0.0,
            direction_score=0.0,
            condition_met_rate=None,
            miss_insights=[],
            total=0.0,
            n=0,
            score=0.0,
            gap_analysis="无已验证样本（无 hit/miss 判档）",
            available_weight=0.0,
        )
        return default

    n = len(judged)
    hits = sum(1 for e in judged if e.get("result") == "hit")
    hit_rate = round(hits / n, 4)

    # 方向维度：逐 entry 判定预测 direction vs 实际符号一致性
    dir_matches: list[bool] = []
    for e in judged:
        horizon = str(e.get("horizon") or "")
        ci = e.get("condition_index")
        ci_val = int(ci) if isinstance(ci, int) else None
        pred_dir = _extract_prediction_direction(prediction, horizon, ci_val)
        if pred_dir is None:
            continue
        matched = _actual_direction_matches(pred_dir, _parse_actual_pct(e.get("actual")))
        if matched is not None:
            dir_matches.append(matched)
    direction_present = len(dir_matches) > 0
    direction_score = (
        round(len([m for m in dir_matches if m]) / len(dir_matches), 4)
        if direction_present
        else 0.0
    )

    # condition 维度：condition_met 为 bool 的 entry 成立命中率。
    # **终审 #4**：两段判定的第①段只写 true、不写 false，故"只有 true"没有任何反例参照；
    # 按全 True 算会读成 100% 命中率并把本维度（0.2 权重）当天花板抬高综合分。
    # 口径修正：仅当存在 `condition_met is False` 的 entry 时才计算并纳入评分，否则视为无该维度。
    met_vals = [
        e.get("condition_met") for e in scoped if isinstance(e.get("condition_met"), bool)
    ]
    condition_present = any(v is False for v in met_vals)
    condition_met_rate = (
        round(len([v for v in met_vals if v is True]) / len(met_vals), 4)
        if condition_present
        else None
    )

    available_weight = (
        (_W_HIT if n > 0 else 0.0)
        + (_W_DIRECTION if direction_present else 0.0)
        + (_W_CONDITION if condition_present else 0.0)
    )
    raw = (
        _W_HIT * hit_rate
        + (_W_DIRECTION * direction_score if direction_present else 0.0)
        + (_W_CONDITION * (condition_met_rate or 0.0) if condition_present else 0.0)
    )
    total = round(raw / available_weight, 4) if available_weight > 0 else 0.0

    miss_insights = _classify_miss_insights(judged)
    gaps: list[str] = []
    if hit_rate < 0.5:
        gaps.append(f"到期命中率偏低 {hit_rate:.0%}（n={n}）")
    if direction_present and direction_score < 0.5:
        gaps.append(f"方向一致性偏低 {direction_score:.0%}")
    if condition_present and (condition_met_rate or 0.0) < 0.5:
        gaps.append(f"条件成立命中率偏低 {condition_met_rate or 0.0:.0%}")
    for p in miss_insights:
        c = p["count"]
        if p["pattern"] == "strong_reversal" and isinstance(c, int) and c > 0:
            gaps.append(f"强反向失效 {c} 次")
    gap_analysis = "；".join(gaps) if gaps else "无显著差距"

    return VerificationScore(
        hit_rate=hit_rate,
        direction_score=direction_score,
        condition_met_rate=condition_met_rate,
        miss_insights=miss_insights,
        total=total,
        n=n,
        score=total,
        gap_analysis=gap_analysis,
        available_weight=round(available_weight, 4),
    )


def verification_gt_from_case(
    case: dict[str, object],
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """从 case.meta 提取验证驱动迭代的"标准答案"（Spec C §4.2，P4）。

    prediction 产片源（prediction_verified_scan）在 meta 落
    {record_id, target, trade_date, prediction, due_dates, verification}：
    - prediction：recorded prediction（dict，足够 evaluate_verification 解析
      direction/conditions）
    - verification：{horizon/condition 键 → 到期验证 entry dict}，entries =
      dict 值列表（每个含 result/horizon/actual/grade/condition_met 等）。

    返回 (prediction_dict, verification_entries)；无 meta/字段缺失 → 空 dict + 空列表
    （evaluate_verification 对空样本返回降级 0 分，不触发迭代）。
    """
    meta = case.get("meta")
    meta = meta if isinstance(meta, dict) else {}
    prediction = meta.get("prediction")
    prediction = prediction if isinstance(prediction, dict) else {}
    verification = meta.get("verification")
    verification = verification if isinstance(verification, dict) else {}
    entries = [v for v in verification.values() if isinstance(v, dict)]
    return prediction, entries


__all__ = [
    "VerificationScore",
    "evaluate_verification",
    "verification_gt_from_case",
]
