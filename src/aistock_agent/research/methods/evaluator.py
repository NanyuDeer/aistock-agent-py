"""方法卡评测：方法卡成为可评测、可版本化、可 A/B 的方法候选（MethodCandidate）。

P4 把 iterate 从"prompt 优化器"升级为"方法学习闭环"的落地侧：方法卡
（prompts/methods/*.yaml）不再只是静态 prompt，而是可评测、可版本化、
可离线 A/B 晋级的方法候选。

硬纪律（north-star §4 / 总纲 §7.14 硬承诺 4）：
- 方法改进必须**离线 A/B 达标才发布**；
- 不允许线上自动改方法；
- ``MethodCandidate`` 永远是草稿（``draft=True`` / ``applied_to_production=False``），
  ``ab_passed`` 仅表示"可提交人工复核"，本模块**不提供**任何写生产方法的 API。

本模块全部为纯函数/确定性逻辑，不读系统时间、不触网、不调用 LLM。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pydantic import BaseModel, ConfigDict

from aistock_agent.brain_v4.learning.candidates import (
    MethodCandidate,
    create_candidate,
    record_ab,
    record_replay,
    reject_candidate,
)

# ---------------------------------------------------------------------------
# 方法卡结构完整性评测
# ---------------------------------------------------------------------------

#: 方法卡成为"可评测方法候选"的必备字段（north-star §3.5）：
#: 适用边界 / 证据要求 / 反证条件 / 停止条件 / 失败案例。
REQUIRED_METHOD_CARD_FIELDS: frozenset[str] = frozenset(
    {
        "method_id",
        "version",
        "applicable_problems",
        "evidence_requirements",
        "falsification_conditions",
        "stop_conditions",
        "failure_cases",
    }
)

#: 完整方法卡还应具备的研究步骤与输出结构（缺失不算"不可评测"，但记录为弱项）。
RECOMMENDED_METHOD_CARD_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "research_steps",
        "output_structure",
    }
)


class MethodCardEvaluation(BaseModel):
    """一张方法卡的结构完整性评测结果。

    ``evaluable`` 由必备字段缺失推导，模型无法自评绕过；``weak_fields`` 记录
    推荐字段缺失，供方法作者补全，不阻断评测。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    method_id: str
    version: str
    evaluable: bool
    missing_fields: list[str]
    weak_fields: list[str]


def evaluate_method_card(card: Mapping[str, Any]) -> MethodCardEvaluation:
    """评测方法卡结构完整性（确定性，无 LLM）。

    必备字段（REQUIRED_METHOD_CARD_FIELDS）任一缺失或为空 → ``evaluable=False``。
    推荐字段缺失 → 记入 ``weak_fields``，不阻断评测。
    """
    missing: list[str] = []
    for field in REQUIRED_METHOD_CARD_FIELDS:
        value = card.get(field)
        if value is None or value == "" or value == []:
            missing.append(field)
    weak: list[str] = []
    for field in RECOMMENDED_METHOD_CARD_FIELDS:
        value = card.get(field)
        if value is None or value == "" or value == []:
            weak.append(field)
    return MethodCardEvaluation(
        method_id=str(card.get("method_id", "")),
        version=str(card.get("version", "")),
        evaluable=not missing,
        missing_fields=sorted(missing),
        weak_fields=sorted(weak),
    )


# ---------------------------------------------------------------------------
# 配对 A/B 晋级判定
# ---------------------------------------------------------------------------


class ABComparison(BaseModel):
    """同一冻结案例集上的新旧方法卡配对 A/B 结果。

    ``promote`` 只在"每个案例新卡不劣于旧卡（容差内）且聚合均值不劣于旧卡"
    时才为 True——即"新卡不劣于旧卡才晋级"。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    promote: bool
    old_mean: float
    new_mean: float
    per_case_deltas: dict[str, float]
    degraded_case_ids: list[str]
    reason: str


def compare_method_ab(
    *,
    case_ids: Sequence[str],
    old_scores: Mapping[str, float],
    new_scores: Mapping[str, float],
    eps: float = 0.0,
) -> ABComparison:
    """配对 A/B：同一冻结案例集，新卡不劣于旧卡才晋级。

    - 要求 ``case_ids`` 非空，且每个 case 在 ``old_scores`` / ``new_scores`` 都有分，
      否则抛 ``ValueError``（配对 A/B 不允许缺失对）。
    - 每个案例容差内不劣化：``new_score >= old_score - eps``。
    - 聚合均值不劣化：``new_mean >= old_mean - eps``。
    - 任一案例退化（超出容差）→ ``promote=False`` 并列出退化案例。
    """
    case_list = list(case_ids)
    if not case_list:
        raise ValueError("配对 A/B 必须提供至少一个 case_id")
    missing_old = [c for c in case_list if c not in old_scores]
    missing_new = [c for c in case_list if c not in new_scores]
    if missing_old or missing_new:
        raise ValueError(
            f"配对 A/B 分数缺失：old 缺 {sorted(missing_old)}，new 缺 {sorted(missing_new)}"
        )

    deltas: dict[str, float] = {}
    degraded: list[str] = []
    for case_id in sorted(case_list):
        delta = round(float(new_scores[case_id]) - float(old_scores[case_id]), 6)
        deltas[case_id] = delta
        if delta < -eps:
            degraded.append(case_id)

    old_mean = round(sum(float(old_scores[c]) for c in case_list) / len(case_list), 6)
    new_mean = round(sum(float(new_scores[c]) for c in case_list) / len(case_list), 6)

    per_case_ok = not degraded
    mean_ok = new_mean >= old_mean - eps
    promote = per_case_ok and mean_ok

    if degraded:
        reason = (
            f"退化案例 {degraded}（新卡劣于旧卡超过容差 eps={eps}），不晋级"
        )
    elif not mean_ok:
        reason = f"聚合均值劣化（old={old_mean}, new={new_mean}, eps={eps}），不晋级"
    else:
        reason = f"新卡不劣于旧卡（old_mean={old_mean}, new_mean={new_mean}），可晋级"

    return ABComparison(
        promote=promote,
        old_mean=old_mean,
        new_mean=new_mean,
        per_case_deltas=deltas,
        degraded_case_ids=sorted(degraded),
        reason=reason,
    )


# ---------------------------------------------------------------------------
# ErrorTags → MethodCandidate（验证学习闭环的"反思"一环）
# ---------------------------------------------------------------------------

#: 错误标签 → 方法改进方向的固定映射（只覆盖 P4 先落地的 3 个核心标签；
#: 其余 brain_v4 七标签（time_leakage/shallow_evidence/unsupported_edge/
#: insufficient_missed）暂未映射到方法改动方向，标注"待定口径"）。
#: 注：口径 5（2026-11-28 定案）后，错误分类转向「方向轴 + 自由诊断」，
#: 此死表仅作向后兼容保留；新链路由 ``candidate_from_error_axes`` + 检索命中驱动。
_ERROR_TAG_CHANGE_HINTS: dict[str, str] = {
    "direction_wrong": "修正方向判定",
    "cause_wrong": "修正主因归因",
    "overconfidence": "高置信 miss，需置信校准",
}

#: 方向轴 → 方法改进方向（口径 5；轴命中由确定性信号兜底，诊断文本由 AI 自由生成）。
#: 仅作 change_summary 的稳定措辞来源；真正的「检索哪个方法」由 error_retrieval 双路召回决定。
_AXIS_CHANGE_HINTS: dict[str, str] = {
    "direction": "修正方向判定",
    "cause": "修正主因归因",
    "magnitude": "修正量级/幅度估计",
    "timing": "修正时机/拐点判断",
    "evidence": "补强证据支撑",
    "causality": "修正因果链/传导",
    "confidence": "置信度校准",
    "scope": "补遗漏变量/扩展覆盖",
}


def candidate_from_error_tags(
    *,
    candidate_id: str,
    feature_id: str,
    new_method_version: str,
    error_tags: Sequence[str] = (),
    source_run_ids: Sequence[str] = (),
    extra_summary: str = "",
) -> MethodCandidate:
    """从错误标签产出方法候选草稿（闭环的"离线反思"一步）。

    只产出 draft 候选，绝不写生产方法。``change_summary`` / ``rationale`` 由
    错误标签确定性拼出（不在线上改方法），供离线回放 + A/B 后人工复核。
    """
    tags = [t for t in error_tags if t in _ERROR_TAG_CHANGE_HINTS]
    hints = [_ERROR_TAG_CHANGE_HINTS[t] for t in tags] or ["方向/主因/置信度复核"]
    change_summary = "、".join(hints)
    if extra_summary:
        change_summary = f"{change_summary}；{extra_summary}"
    rationale = (
        f"到期验证命中错误标签 {sorted(tags) or ['无核心标签']}，"
        "需离线回放 + 配对 A/B 后人工复核再决定是否发布"
    )
    return create_candidate(
        candidate_id=candidate_id,
        feature_id=feature_id,
        method_version=new_method_version,
        change_summary=change_summary,
        rationale=rationale,
        source_run_ids=list(source_run_ids),
    )


def candidate_from_error_axes(
    *,
    candidate_id: str,
    feature_id: str,
    new_method_version: str,
    axes: Sequence[str] = (),
    diagnosis_text: str = "",
    source_run_ids: Sequence[str] = (),
    extra_summary: str = "",
) -> MethodCandidate:
    """从方向轴 + 自由诊断文本产出方法候选草稿（口径 5 的「离线反思」一步）。

    与 ``candidate_from_error_tags`` 并列（旧标签链路保留兼容）：轴措辞来自
    ``_AXIS_CHANGE_HINTS``，诊断文本由 AI 自由生成（``error_retrieval.generate_diagnosis``），
    二者拼成更对症的 change_summary。仍只产出 draft 候选，绝不写生产方法。

    注意：change_summary 的「方向」只描述改什么；真正「检索哪个方法卡」由
    ``error_retrieval.retrieve_method_candidates`` 双路召回决定，二者职责分离。
    """
    hints = [
        _AXIS_CHANGE_HINTS[a] for a in axes if a in _AXIS_CHANGE_HINTS
    ] or ["方向/主因/置信度复核"]
    change_summary = "、".join(hints)
    if diagnosis_text:
        change_summary = f"{change_summary}；诊断：{diagnosis_text[:120]}"
    if extra_summary:
        change_summary = f"{change_summary}；{extra_summary}"
    rationale = (
        f"错误方向轴 {sorted(set(axes)) or ['无轴命中']}，"
        "需离线回放 + 配对 A/B 后人工复核再决定是否发布"
    )
    return create_candidate(
        candidate_id=candidate_id,
        feature_id=feature_id,
        method_version=new_method_version,
        change_summary=change_summary,
        rationale=rationale,
        source_run_ids=list(source_run_ids),
    )


# ---------------------------------------------------------------------------
# 离线晋级门禁：draft → replay_passed → ab_passed（绝不写生产）
# ---------------------------------------------------------------------------


def promote_after_ab(
    candidate: MethodCandidate,
    *,
    comparison: ABComparison,
    comparison_id: str,
) -> MethodCandidate:
    """离线 A/B 晋级门禁：A/B 达标才把候选推进到 ``ab_passed``，否则否决。

    - 输入候选必须已处于 ``replay_passed``（先回放后 A/B，状态机硬约束）；
    - ``comparison.promote`` 为 False → 直接 ``rejected``，保留证据；
    - 达标 → ``ab_passed``（仅表示"可提交人工复核"，仍不写生产方法）。
    """
    if candidate.status != "replay_passed":
        raise ValueError(
            f"只有 replay_passed 才能登记 A/B，当前状态为 {candidate.status}"
        )
    if not comparison.promote:
        return reject_candidate(candidate, reason=comparison.reason)
    return record_ab(candidate, ab_comparison_ids=[comparison_id])


__all__ = [
    "ABComparison",
    "RECOMMENDED_METHOD_CARD_FIELDS",
    "REQUIRED_METHOD_CARD_FIELDS",
    "MethodCardEvaluation",
    "MethodCandidate",
    "candidate_from_error_axes",
    "candidate_from_error_tags",
    "compare_method_ab",
    "evaluate_method_card",
    "promote_after_ab",
    "record_replay",
]
