"""V1-M3：把 M2 冻结快照变成节奏卡上的**纯解释性引用**。

三条硬约束：

1. **只读**。本模块不产生任何仓位判定，`derive_position_index` 的入参里没有研判。
2. **只从显式注入的本地冻结输入读**。没有默认路径、不触网、不查库；
   调用方必须把快照（或快照 JSON 的路径）显式交进来。
3. **只有严格准入能用**。`replay_mode != strict` 或 `admitted != True` 一律不给引用——
   事后重建、blocked 的产物都不允许出现在用户卡面。

准入之外还要过 P0 的身份/时间校验（R2/R3）：

- R2（身份与范围）：`world_state.scope == cn_market`；case 为 `market_insight` /
  subject `market:ALL` / `horizon 1d`；`judgment.slot == daily_chain`。
- R3（时间与目标）：`as_of`、`data_cutoff` 带时区且 `as_of ≥ data_cutoff`；
  `data_cutoff` 的日期等于 case 的 anchor；`verify_at`（冻结的下一交易日）
  必须等于本次 morning 的目标交易日。

任何一条不满足都返回 ``None`` + 稳定原因码，由调用方记进回放记录——**不降级引用**。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import structlog
from pydantic import ValidationError

from aistock_agent.domain.top_level.replay import ReplaySnapshot
from aistock_agent.schemas.top_level_contract import parse_case_id

logger = structlog.get_logger()

#: 引用载荷的 schema 版本：卡面消费方据此判字段。
EXPLANATION_REF_SCHEMA = "rhythm.explanation_ref.v1"

#: 拒绝原因码（稳定，供测试与回放记录）。
REFUSAL_TEXT: dict[str, str] = {
    "no_snapshot": "未注入研判快照",
    "snapshot_unparsable": "研判快照无法解析为 ReplaySnapshot",
    "not_admitted": "研判未通过严格准入（replay_mode≠strict 或 admitted≠True）",
    "row_version_missing": "研判缺少行版本，无法定位冻结版本",
    "artifact_id_mismatch": "judgment_id 与 artifact_id 不一致（产物可能被改过）",
    "scope_mismatch": "P0 R2：世界状态范围不是 cn_market",
    "case_mismatch": "P0 R2：case 不是 market_insight / market:ALL / 1d",
    "slot_mismatch": "P0 R2：研判 slot 不是 daily_chain",
    "time_invalid": "P0 R3：as_of / data_cutoff 缺失、无时区或不满足 as_of ≥ data_cutoff",
    "cutoff_date_mismatch": "P0 R3：data_cutoff 日期与 case.anchor_date 不一致",
    "target_date_mismatch": "P0 R3：verify_at 不是本次 morning 的目标交易日",
    "not_morning_slot": "本批只给 morning 挂引用",
}


def _reason(code: str, detail: str = "") -> dict[str, str]:
    text = REFUSAL_TEXT.get(code, code)
    return {"status": "skipped", "reason": code, "detail": detail or text}


def load_snapshot(source: object) -> ReplaySnapshot | None:
    """把「路径 / dict / 已解析对象」统一成 ReplaySnapshot；解析失败返回 None。

    只接受调用方显式传入的本地冻结输入——不读环境变量、不读默认目录。
    """
    try:
        if isinstance(source, ReplaySnapshot):
            return source
        if isinstance(source, Path):
            return ReplaySnapshot.model_validate_json(source.read_text(encoding="utf-8"))
        if isinstance(source, str):
            return ReplaySnapshot.model_validate_json(Path(source).read_text(encoding="utf-8"))
        if isinstance(source, Mapping):
            return ReplaySnapshot.model_validate(source)
    except (ValidationError, OSError, ValueError) as exc:
        logger.warning("v1_m3_snapshot_unparsable error=%s", exc)
        return None
    return None


def _p0_identity(snapshot: ReplaySnapshot) -> str | None:
    """P0 R2：范围、profile、标的、期限、slot。返回原因码或 None。"""
    if snapshot.world_state.scope != "cn_market":
        return "scope_mismatch"
    try:
        parsed = parse_case_id(snapshot.judgment.case_id)
    except ValueError:
        return "case_mismatch"
    if (
        parsed.get("profile") != "market_insight"
        or parsed.get("subject_type") != "market"
        or str(parsed.get("code")).upper() != "ALL"
        or parsed.get("horizon") != "1d"
    ):
        return "case_mismatch"
    if snapshot.judgment.slot != "daily_chain":
        return "slot_mismatch"
    return None


def _p0_time(snapshot: ReplaySnapshot) -> str | None:
    """P0 R3：as_of / data_cutoff 的时区、先后与日期口径。返回原因码或 None。"""
    judgment = snapshot.judgment
    as_of, cutoff = judgment.as_of, judgment.data_cutoff
    if as_of.tzinfo is None or cutoff.tzinfo is None or as_of < cutoff:
        return "time_invalid"
    try:
        anchor: date = parse_case_id(judgment.case_id)["anchor_date"]  # type: ignore[assignment]
    except (ValueError, KeyError, TypeError):
        return "case_mismatch"
    if cutoff.date() != anchor:
        return "cutoff_date_mismatch"
    return None


def build_explanation_ref(
    source: object,
    *,
    target_date: str,
    slot: str = "morning",
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """构建卡面引用。

    返回 ``(payload, audit)``：通过时 payload 为可 JSON 化的引用、audit 记 ``ok``；
    不通过时 payload 为 ``None``、audit 记稳定原因码（调用方写进回放记录）。
    """
    if slot != "morning":
        return None, _reason("not_morning_slot", f"slot={slot}")
    snapshot = load_snapshot(source)
    if snapshot is None:
        return None, _reason("no_snapshot" if source is None else "snapshot_unparsable")

    provenance = snapshot.provenance
    if provenance.replay_mode != "strict" or provenance.admitted is not True:
        return None, _reason(
            "not_admitted", f"replay_mode={provenance.replay_mode} admitted={provenance.admitted}"
        )
    if not provenance.row_version:
        return None, _reason("row_version_missing")

    artifact_id = provenance.artifact_id or ""
    judgment_id = snapshot.judgment_id
    if not artifact_id or not judgment_id.endswith(f"@{artifact_id}"):
        return None, _reason("artifact_id_mismatch", f"judgment_id={judgment_id}")

    for code in (_p0_identity(snapshot), _p0_time(snapshot)):
        if code is not None:
            return None, _reason(code)

    verify_at = snapshot.judgment.verify_at.isoformat()
    if target_date != verify_at:
        return None, _reason("target_date_mismatch", f"verify_at={verify_at} target={target_date}")

    payload: dict[str, Any] = {
        "schema": EXPLANATION_REF_SCHEMA,
        "judgment_id": judgment_id,
        "artifact_id": artifact_id,
        "row_version": provenance.row_version,
        "source_revision_id": snapshot.world_state.source_revision_id,
        "method_version": snapshot.world_state.method_version,
        "replay_mode": provenance.replay_mode,
        "as_of": snapshot.judgment.as_of.isoformat(),
        "data_cutoff": snapshot.judgment.data_cutoff.isoformat(),
        "verify_at": verify_at,
        # 只带状态 claim 的 id，不带 statement：卡面要的是「引用了哪条」，
        # 解释文案仍由市场洞见的既有输出负责，避免两套措辞打架。
        "q1_state_claims": list(snapshot.world_state.state_claim_ids),
    }
    return payload, {"status": "ok", "reason": "", "detail": ""}


def summarize_for_log(audit: Mapping[str, str]) -> str:
    """一行日志用；不打印快照内容，只打印结论与原因。"""
    if audit.get("status") == "ok":
        return "judgment_ref ok"
    return f"judgment_ref skipped reason={audit.get('reason')} detail={audit.get('detail')}"


def dumps(payload: Mapping[str, Any] | None) -> str:
    """稳定序列化（测试与归档用）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


__all__ = [
    "EXPLANATION_REF_SCHEMA",
    "REFUSAL_TEXT",
    "build_explanation_ref",
    "dumps",
    "load_snapshot",
    "summarize_for_log",
]
