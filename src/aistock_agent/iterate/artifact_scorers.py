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
