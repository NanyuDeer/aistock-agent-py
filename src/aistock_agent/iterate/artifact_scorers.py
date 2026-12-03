"""P2：ranking / briefing / dual-layer 的确定性评分器。

只做确定性比较，不调用 LLM；用于 ``flag_gate`` 两臂对比。
输出缺失/标准答案缺失一律 0 分，避免把“没跑到”读成“没退化”。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence

_WS_RE = re.compile(r"\s+")


def _normalize(value: object) -> str:
    return _WS_RE.sub(" ", str(value or "").strip().lower())


def _as_payload(output: Mapping[str, object]) -> Mapping[str, object]:
    structured = output.get("structured")
    if isinstance(structured, Mapping):
        return structured
    raw = output.get("final_response")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, Mapping) else {}
    return {}


def _identity(item: object) -> str:
    if isinstance(item, Mapping):
        return _normalize(item.get("symbol") or item.get("name") or item.get("id"))
    return _normalize(item)


def _items(payload: Mapping[str, object], key: str) -> list[object]:
    value = payload.get(key)
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        return list(value)
    return []


def evaluate_ranking(
    output: Mapping[str, object], ground_truth: Mapping[str, object], *, k: int = 5
) -> float:
    """top-k 加权命中率：命中越靠前得分越高，0–1。"""
    payload = _as_payload(output)
    predicted = [_identity(i) for i in _items(payload, "items")]
    expected = [_identity(i) for i in _items(ground_truth, "items")]
    if not predicted or not expected:
        return 0.0
    top_pred = predicted[:k]
    top_gt = expected[:k]
    weights = {ident: 1.0 / (idx + 1) for idx, ident in enumerate(top_gt)}
    total = sum(weights.values())
    hit = sum(weights[ident] for ident in top_pred if ident in weights)
    return round(hit / total, 4) if total else 0.0


def evaluate_briefing(
    output: Mapping[str, object], ground_truth: Mapping[str, object]
) -> float:
    """简报关键字段：headline / scenario_labels / invalidators 的加权匹配。"""
    payload = _as_payload(output)
    checks: list[tuple[float, float]] = []

    gt_headline = _normalize(ground_truth.get("headline"))
    if gt_headline:
        checks.append((0.4, 1.0 if _normalize(payload.get("headline")) == gt_headline else 0.0))

    for key, weight in (("scenario_labels", 0.3), ("invalidators", 0.3)):
        expected = {_normalize(x) for x in _items(ground_truth, key)}
        if not expected:
            continue
        actual = {_normalize(x) for x in _items(payload, key)}
        checks.append((weight, len(expected & actual) / len(expected)))

    if not checks:
        return 0.0
    weight_sum = sum(w for w, _ in checks)
    return round(sum(w * s for w, s in checks) / weight_sum, 4) if weight_sum else 0.0


def evaluate_report(
    output: Mapping[str, object], ground_truth: Mapping[str, object]
) -> float:
    """报告型（ReportArtifact）：summary / sections 的关键词覆盖率，0–1。

    GT 形状：``{"summary_keywords": [...], "section_keywords": [...]}``；只做确定性
    子串匹配，不调用 LLM。两层都缺失 → 0 分（没有可比信号）。
    """
    payload = _as_payload(output)
    summary = _normalize(payload.get("summary"))
    raw_sections = payload.get("sections")
    sections = (
        " ".join(
            _normalize(item.get("body"))
            for item in raw_sections
            if isinstance(item, Mapping)
        )
        if isinstance(raw_sections, Sequence) and not isinstance(raw_sections, str | bytes)
        else ""
    )
    checks: list[tuple[float, float]] = []
    for key, weight, text in (
        ("summary_keywords", 0.5, summary),
        ("section_keywords", 0.5, summary + " " + sections),
    ):
        expected = {_normalize(x) for x in _items(ground_truth, key)}
        if not expected:
            continue
        hit = sum(1 for keyword in expected if keyword and keyword in text)
        checks.append((weight, hit / len(expected)))
    if not checks:
        return 0.0
    weight_sum = sum(weight for weight, _ in checks)
    return round(sum(weight * score for weight, score in checks) / weight_sum, 4)


def evaluate_dual_layer(
    output: Mapping[str, object], ground_truth: Mapping[str, object]
) -> float:
    """播报双层：两个字段非空 + 必需关键词覆盖率。"""
    payload = _as_payload(output)
    display = str(payload.get("display_report") or "")
    podcast = str(payload.get("podcast_brief") or "")
    if not display.strip() or not podcast.strip():
        return 0.0

    keywords = [_normalize(x) for x in _items(ground_truth, "keywords")]
    if not keywords:
        return 1.0
    joined = _normalize(display + " " + podcast)
    hit = sum(1 for kw in keywords if kw and kw in joined)
    return round(hit / len(keywords), 4)


def _nested(payload: Mapping[str, object], outer: str, inner: str) -> object:
    """取嵌套字段：``payload[outer][inner]``，任一层不是 Mapping 即 None。"""
    block = payload.get(outer)
    return block.get(inner) if isinstance(block, Mapping) else None


def _as_int(value: object) -> int | None:
    """严格整数（bool 不算）：档位/外力的取值域是整数，浮点字符串一律视为缺失。"""
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def evaluate_position(
    output: Mapping[str, object], ground_truth: Mapping[str, object]
) -> float:
    """仓位卡（节奏大师 ``RhythmCard.v1``）：档位 + 体温档 + 外力归因的一致性，0–1。

    GT 形状（``data/ground_truths/gt_<case>.json``，人工签核）::

        {"position_index": 2, "thermal_band": "偏冷",
         "force_attribution": "全面撤退", "force_score": -1}

    只比对 GT 里**显式给出**的项（缺项不参与，权重重新归一），因为不同案例的
    可靠项不同（例如外力数据缺失的那天，人工只签档位）。

    两条硬规则（防止把「悄悄接线」判成通过）：

    1. ``market_thermal.wired_to_position`` / ``force.wired_to_position`` 为 true → 直接 0 分。
       D1 红线：体温与外力只落库、不进档位；一旦有人接线，卡里这两个字段的语义
       就变了，与 GT（按影子口径签的）不可比。
    2. 档位相邻给 0.5 分而不是 0：门控要的是「退化监测」，差一档与差三档不该同分；
       但也绝不给满分——档位是这张卡唯一的结论。

    输出缺失/卡字段缺失 → 该项 0 分（不跳过），避免「没跑到」被读成「没退化」。
    """
    payload = _as_payload(output)
    card = payload.get("rhythm_card")
    if not isinstance(card, Mapping):
        # 允许直接把卡当 payload 传（回放产物两种形状都出现过）
        card = payload

    for block in ("market_thermal", "force"):
        if _nested(card, block, "wired_to_position") is True:
            return 0.0

    checks: list[tuple[float, float]] = []

    gt_index = _as_int(ground_truth.get("position_index"))
    if gt_index is not None:
        actual_index = _as_int(card.get("position_index"))
        if actual_index is None:
            checks.append((0.5, 0.0))
        else:
            gap = abs(actual_index - gt_index)
            checks.append((0.5, 1.0 if gap == 0 else (0.5 if gap == 1 else 0.0)))

    gt_band = _normalize(ground_truth.get("thermal_band"))
    if gt_band:
        checks.append(
            (0.2, 1.0 if _normalize(_nested(card, "market_thermal", "band")) == gt_band else 0.0)
        )

    gt_attr = _normalize(ground_truth.get("force_attribution"))
    if gt_attr:
        checks.append(
            (0.2, 1.0 if _normalize(_nested(card, "force", "attribution")) == gt_attr else 0.0)
        )

    gt_force = _as_int(ground_truth.get("force_score"))
    if gt_force is not None:
        actual_force = _as_int(_nested(card, "force", "score"))
        checks.append((0.1, 1.0 if actual_force == gt_force else 0.0))

    if not checks:
        return 0.0
    weight_sum = sum(weight for weight, _ in checks)
    return (
        round(sum(weight * score for weight, score in checks) / weight_sum, 4)
        if weight_sum
        else 0.0
    )
