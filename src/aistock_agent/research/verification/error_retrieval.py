"""错误反思检索层 —— RAG 双路召回 + LLM 适用性过滤（口径 5，总纲 §7.15.1）。

错误分类不再固定枚举，改为「**方向轴（metadata filter）+ 自由诊断文本（语义检索）**」：

- **轴命中由确定性信号兜底**（``error_tags.classify_error_axes``），AI 不负责「哪个轴
  错了」，只负责生成「具体错在哪、为什么」的自由诊断文本——避免纯 LLM 幻觉。
- **方法改进用双路召回**（主流 RAG metadata filtering 模式）：
  - 第一路：方向轴 → 方法卡精确匹配（结构化过滤）；
  - 第二路：诊断文本 → 方法卡语义匹配（关键词重叠，v1；预留向量库接口）；
  - 交集后按置信度排序，再经 **LLM 适用性过滤** 剔除误召回。
- **纪律不变**（north-star / 总纲 §7.15.1）：反思也可能有害（VRL-Bench），命中方法卡
  后仍走离线回放 + 配对 A/B 门禁，**绝不线上改方法**。

确定性部分（``retrieve_method_candidates`` 及以下）为纯函数，不触网、不调 LLM；
``generate_diagnosis`` / ``filter_applicable`` 为可选 LLM 步骤，由 feature flag 控制、
调用方显式触发。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from aistock_agent.research.methods.method_selector import (
    list_method_ids,
    load_method_card,
)
from aistock_agent.research.verification.error_tags import ErrorAxis

# ---------------------------------------------------------------------------
# 方向轴 → 方法卡文本的关键词（第一路「结构化精确匹配」的精确匹配词表）
# ---------------------------------------------------------------------------
# 每个轴给出在方法卡 applicable_problems / failure_cases / falsification_conditions /
# stop_conditions 文本里最可能出现的锚词。v1 用子串精确匹配（确定性、可单测）；
# 未来可替换为向量库 metadata filter（接口不变，只换匹配实现）。
_AXIS_KEYWORDS: dict[ErrorAxis, tuple[str, ...]] = {
    "direction": ("方向", "涨跌", "看多", "看空", "判断", "趋势"),
    "cause": ("主因", "归因", "驱动", "根源", "因素", "原因"),
    "magnitude": ("幅度", "量级", "程度", "过度", "不足", "高估", "低估"),
    "timing": ("时机", "拐点", "时间顺序", "先后", "提前", "滞后"),
    "evidence": ("证据", "支撑", "验证", "依据", "充分", "可追溯"),
    "causality": ("传导", "因果", "链条", "路径", "环节", "机制"),
    "confidence": ("置信", "过度自信", "把握", "确信", "校准"),
    "scope": ("覆盖", "遗漏", "范围", "变量", "维度", "盲区"),
}

#: 双路召回的综合权重：结构化轴匹配（确定性）优先于文本语义匹配。
_W_AXIS = 0.6
_W_TEXT = 0.4


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ErrorDiagnosis:
    """一次错误反思的结构化诊断（口径 5 的产物）。

    - ``axes``：命中的方向轴（``classify_error_axes`` 确定性兜底）；
    - ``text``：AI 自由生成的诊断文本（具体错在哪、为什么）；
    - ``evidence``：确定性证据（direction_score / drivers_score 等，供审计回放）。
    """

    axes: tuple[ErrorAxis, ...]
    text: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MethodCardHit:
    """一张方法卡的召回命中。

    - ``axis_score``：方向轴精确匹配得分（0-1）；
    - ``text_score``：诊断文本语义匹配得分（0-1）；
    - ``score``：综合分（_W_AXIS * axis_score + _W_TEXT * text_score）；
    - ``applicable``：LLM 适用性过滤结果（未过滤时默认 True）。
    """

    method_id: str
    axis_score: float
    text_score: float
    score: float
    applicable: bool = True
    reason: str = ""


# ---------------------------------------------------------------------------
# 双路召回（确定性，纯函数）
# ---------------------------------------------------------------------------


def _axis_hit_keywords(axes: Sequence[ErrorAxis]) -> tuple[str, ...]:
    """方向轴 → 匹配关键词（去重、固定顺序）。"""
    seen: list[str] = []
    for axis in axes:
        for kw in _AXIS_KEYWORDS.get(axis, ()):
            if kw not in seen:
                seen.append(kw)
    return tuple(seen)


def _entry_text(value: object) -> str:
    """字段条目 → 参与匹配的文本（兼容旧卡字符串 + B6 结构化 CheckDecl）。"""
    if isinstance(value, dict):
        parts = [str(value.get(key) or "") for key in ("expect", "check", "field")]
        return " ".join(part for part in parts if part)
    return str(value)


def _card_text(card: dict[str, Any]) -> str:
    """方法卡里参与匹配的文本字段（适用边界 + 失败案例 + 反证 + 停止条件）。"""
    parts: list[str] = []
    for key in ("applicable_problems", "inapplicable_problems", "failure_cases",
                "falsification_conditions", "stop_conditions"):
        value = card.get(key)
        if isinstance(value, list):
            parts.extend(_entry_text(v) for v in value)
        elif value:
            parts.append(_entry_text(value))
    return "\n".join(parts)


def axis_match_score(method_id: str, axes: Sequence[ErrorAxis]) -> float:
    """第一路：方向轴 → 方法卡精确匹配得分（结构化过滤）。

    命中任一轴关键词即计入；得分 = 命中关键词数 / 轴关键词总数（0-1）。
    无轴命中（axes 空或关键词为空）→ 0.0。
    """
    keywords = _axis_hit_keywords(axes)
    if not keywords:
        return 0.0
    card = load_method_card(method_id)
    if not card:
        return 0.0
    text = _card_text(card)
    hits = sum(1 for kw in keywords if kw in text)
    return round(hits / len(keywords), 4)


def text_match_score(method_id: str, diagnosis_text: str) -> float:
    """第二路：诊断文本 → 方法卡语义匹配得分（v1 关键词重叠）。

    用诊断文本切分出的词项与方法卡文本做重叠率；v1 用 2 字连续片段重叠
    （对齐 iterate/evaluator._quote_traceable 的溯源口径，防逐字匹配失败）。
    未来接向量库后本函数替换为 embedding 相似度，接口不变。
    """
    text = (diagnosis_text or "").strip()
    if not text:
        return 0.0
    card = load_method_card(method_id)
    if not card:
        return 0.0
    card_text = _card_text(card)
    if not card_text:
        return 0.0
    # 2 字连续片段作为 v1 语义匹配的最小词项（与 _quote_traceable 同口径）。
    grams = {text[i : i + 2] for i in range(len(text) - 1)}
    if not grams:
        return 0.0
    hits = sum(1 for g in grams if g in card_text)
    return round(hits / len(grams), 4)


def retrieve_method_candidates(
    *,
    axes: Sequence[ErrorAxis],
    diagnosis_text: str = "",
    method_ids: Sequence[str] | None = None,
) -> list[MethodCardHit]:
    """双路召回：方向轴精确匹配 + 诊断文本语义匹配 → 综合分排序。

    - ``method_ids`` 缺省时扫描方法卡目录全部卡（``list_method_ids``）；
    - 返回按综合分降序的命中列表（未做 LLM 适用性过滤，``applicable=True`` 占位）。
    """
    ids = list(method_ids) if method_ids is not None else list_method_ids()
    hits: list[MethodCardHit] = []
    for method_id in ids:
        axis_score = axis_match_score(method_id, axes)
        text_score = text_match_score(method_id, diagnosis_text)
        score = round(_W_AXIS * axis_score + _W_TEXT * text_score, 4)
        if score <= 0:
            continue  # 双路皆无命中 → 不产出（防噪声）
        hits.append(MethodCardHit(
            method_id=method_id,
            axis_score=axis_score,
            text_score=text_score,
            score=score,
        ))
    hits.sort(key=lambda h: (-h.score, h.method_id))
    return hits


# ---------------------------------------------------------------------------
# LLM 步骤（可选，feature flag 控制，调用方显式触发）
# ---------------------------------------------------------------------------

#: 诊断文本生成 prompt（自由发挥，不给固定标签——口径 5 核心）。
_DIAGNOSIS_PROMPT = """你是投研错误诊断助手。给定一次归因分析的结果与命中的错误方向轴，
自由描述「这次分析具体错在哪、为什么」。不要复述轴名，不要套固定标签，用自然语言说清楚
「错了什么、根源在哪、下一步该往哪个方向补」。只输出 JSON：{"diagnosis": "..."}。"""

#: 方法卡适用性过滤 prompt（过滤双路召回的误召回）。
_APPLICABILITY_PROMPT = """你是方法卡适用性判断器。给定一次错误诊断和若干张方法卡
（含 method_id 与适用边界/失败案例），判断哪些方法卡真的适用于改进这次错误。
只保留「适用边界匹配、能对症解决该错误」的方法卡，剔除误召回。
只输出 JSON：{"applicable": ["method_id", ...]}。"""


class _DiagnosisResult(BaseModel):
    """诊断文本结构化输出契约。"""

    diagnosis: str


class _ApplicabilityResult(BaseModel):
    """适用性过滤结构化输出契约。"""

    applicable: list[str]


async def generate_diagnosis(
    *,
    axes: Sequence[ErrorAxis],
    agent_output: str = "",
    ground_truth: dict[str, Any] | None = None,
) -> str:
    """用 LLM 自由生成诊断文本（口径 5 的「自由发挥」部分）。

    输入命中轴 + agent 输出 + 标准答案，LLM 自由描述「错在哪、为什么」；
    不产出固定标签。解析失败/空返回 → 空串（调用方降级为纯轴检索）。
    这是可选步骤，由 feature flag 控制，默认不调用（确定性检索可独立工作）。
    """

    from aistock_agent.model import llm as llm_service

    payload = {
        "axes": list(axes),
        "agent_output": (agent_output or "")[:4000],
        "ground_truth": ground_truth or {},
    }
    try:
        llm = llm_service.with_chat_structured_output(
            llm_service.get_quick_think(), _DiagnosisResult
        )
        result = await llm.ainvoke([
            {"role": "system", "content": _DIAGNOSIS_PROMPT},
            {"role": "user", "content": str(payload)},
        ])
    except Exception:  # noqa: BLE001 —— LLM 失败降级为纯轴检索
        return ""
    if result is None:
        return ""
    return getattr(result, "diagnosis", "") or ""


async def filter_applicable(
    hits: Sequence[MethodCardHit],
    diagnosis_text: str,
) -> list[MethodCardHit]:
    """LLM 适用性过滤：剔除双路召回里的误召回（可选，feature flag 控制）。

    输入命中列表 + 诊断文本，LLM 判断哪些方法卡真的适用；不适用 → ``applicable=False``。
    LLM 失败/解析失败 → 原样返回（不误伤，降级为不过滤）。
    """
    if not hits:
        return []
    from aistock_agent.model import llm as llm_service

    cards: list[dict[str, Any]] = [
        {"method_id": h.method_id, "card": load_method_card(h.method_id)}
        for h in hits
    ]
    payload = {
        "diagnosis": diagnosis_text,
        "method_cards": [
            {
                "method_id": c["method_id"],
                "applicable_problems": (c["card"] or {}).get("applicable_problems", []),
                "failure_cases": (c["card"] or {}).get("failure_cases", []),
            }
            for c in cards
        ],
    }
    try:
        llm = llm_service.with_chat_structured_output(
            llm_service.get_quick_think(), _ApplicabilityResult
        )
        result = await llm.ainvoke([
            {"role": "system", "content": _APPLICABILITY_PROMPT},
            {"role": "user", "content": str(payload)},
        ])
    except Exception:  # noqa: BLE001 —— LLM 失败降级为不过滤
        return list(hits)
    if result is None:
        return list(hits)
    applicable_ids = set(getattr(result, "applicable", []) or [])
    return [
        MethodCardHit(
            method_id=h.method_id,
            axis_score=h.axis_score,
            text_score=h.text_score,
            score=h.score,
            applicable=h.method_id in applicable_ids,
            reason="" if h.method_id in applicable_ids else "LLM 适用性过滤：误召回",
        )
        for h in hits
    ]


__all__ = [
    "ErrorDiagnosis",
    "MethodCardHit",
    "axis_match_score",
    "text_match_score",
    "retrieve_method_candidates",
    "generate_diagnosis",
    "filter_applicable",
]
