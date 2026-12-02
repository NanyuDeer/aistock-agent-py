"""D2 标准答案人工签核（GT signoff）。

规范 §9.1 / §18.1：D2 的 GT 必须人工签核，机器猜的/低置信 GT 不得用于放行。
本模块只做两件事：

1. 校验 GT 的 ``signoff`` 字段（reviewer / reviewed_at / decision）；
2. 给 GT 写入签核字段（由 ``scripts/sign_ground_truth.py`` 调用）。

GT 文件形状（``data/ground_truths/gt_<case_id>.json``，gitignore）::

    {
      "gt_id": "gt_case_...",
      "case_id": "case_...",
      "gt_version": 2,
      "confidence": "high",
      "attribution": {"direction": ..., "drivers": ..., ...},
      "signoff": {
        "reviewer": "尹辰",
        "reviewed_at": "2026-12-02T18:00:00+08:00",
        "decision": "approved"
      }
    }

``decision`` 只允许 ``approved`` / ``rejected``；只有 ``approved`` 才算签核通过。
``confidence=low`` 的 GT 即使签核也不得用于 D2 放行（机器猜的 GT 不能靠补签绕过）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SIGNOFF_DECISIONS: tuple[str, ...] = ("approved", "rejected")
_SH = ZoneInfo("Asia/Shanghai")


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def validate_signoff(gt: Mapping[str, object]) -> list[str]:
    """返回 signoff 字段的结构问题列表；空列表 = 结构合法（不判断 decision）。"""
    signoff = _mapping(gt.get("signoff"))
    if not signoff:
        return ["缺少 signoff"]
    problems: list[str] = []
    reviewer = signoff.get("reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        problems.append("signoff.reviewer 为空")
    reviewed_at = signoff.get("reviewed_at")
    if not isinstance(reviewed_at, str) or not reviewed_at.strip():
        problems.append("signoff.reviewed_at 为空")
    else:
        try:
            datetime.fromisoformat(reviewed_at)
        except ValueError:
            problems.append(f"signoff.reviewed_at 非法: {reviewed_at}")
    decision = signoff.get("decision")
    if decision not in SIGNOFF_DECISIONS:
        problems.append(f"signoff.decision 非法: {decision!r}")
    return problems


def is_signed_off(gt: Mapping[str, object]) -> bool:
    """结构合法且 decision=approved 才算签核通过。"""
    if validate_signoff(gt):
        return False
    return _mapping(gt.get("signoff")).get("decision") == "approved"


def d2_ground_truth_blockers(gt: Mapping[str, object]) -> list[str]:
    """D2 放行前必须清掉的 GT 问题（签核 + 低置信）。空列表 = 可放行。"""
    blockers = list(validate_signoff(gt))
    if not blockers and not is_signed_off(gt):
        blockers.append("signoff.decision 非 approved")
    confidence = str(gt.get("confidence", "low")).lower()
    if confidence == "low":
        blockers.append("confidence=low（机器猜的/低置信 GT 不得放行）")
    return blockers


def sign_ground_truth(
    path: Path,
    *,
    reviewer: str,
    decision: str = "approved",
    reviewed_at: str | None = None,
    notes: str = "",
) -> dict[str, object]:
    """给 GT 文件写入 signoff 并原子落盘，返回写入后的完整 GT。"""
    if not reviewer.strip():
        raise ValueError("reviewer 不能为空")
    if decision not in SIGNOFF_DECISIONS:
        raise ValueError(
            f"decision 非法：{decision!r}，允许：{list(SIGNOFF_DECISIONS)}"
        )
    reviewed_at = reviewed_at or datetime.now(_SH).isoformat(timespec="seconds")
    try:
        datetime.fromisoformat(reviewed_at)
    except ValueError as exc:
        raise ValueError(f"reviewed_at 非法：{reviewed_at!r}") from exc

    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"GT 必须是 JSON 对象：{path}")
    signoff: dict[str, object] = {
        "reviewer": reviewer.strip(),
        "reviewed_at": reviewed_at,
        "decision": decision,
    }
    if notes.strip():
        signoff["notes"] = notes.strip()
    payload["signoff"] = signoff

    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return payload
