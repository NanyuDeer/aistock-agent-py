"""世界模型内部评测台 RunArchive 生成器。

两类对照：
1. ``world_market_insight``：从**合格 M4 归档**生成市场洞见五问对照
   （strict / reconstructed_post_hoc / synthetic 显式标记）；
2. ``world_rhythm_morning``：**只消费已有 M3 冻结 fixture 或包含**
   ``rhythm_responses``、``judgment_snapshot``、``judgment_context`` 的 RunArchive；
   绝不从 M4 状态行直接重建。

正式匿名评审：A/B 来源映射与答案只写私有目录（formal 模式必须显式指定
``docs/`` 目录之外的 ``--private-dir``）；公开 RunArchive 使用中性变体名，
生成后执行公开产物泄漏检查。

用法::

    ./.venv/Scripts/python.exe scripts/build_world_model_eval_runs.py \
        --m4-archive-root <共享归档根> \
        --runs-dir <本地 runs 根> \
        --private-dir <docs 之外的私有目录> \
        --mode reference
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import random
from datetime import datetime
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo

from aistock_agent.common.m4_eval import check_public_leaks, env_flag_enabled
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.domain.rhythm.judgment_ref import REFUSAL_TEXT
from aistock_agent.domain.top_level.m4_admission import verify_archive_dir
from aistock_agent.domain.top_level.market_insight_shadow import (
    CANONICAL_DAILY_CHAIN_CUTOFF,
    ReadabilityProof,
    StateFacts,
    compare_with_market_insight,
    row_version,
    run_shadow,
)
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.research.contracts import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.schemas.top_level_contract import (
    CaseEnvelope,
    PricingQuestionState,
    SlotEnvelope,
)

SH = ZoneInfo("Asia/Shanghai")
REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_DOCS = (REPO_ROOT / "docs").resolve()

SAMPLE_KIND_LABEL = {
    "strict": "严格 PIT",
    "reconstructed_post_hoc": "事后重建",
    "synthetic": "构造样本",
}

RHYTHM_SOURCE_KEYS = ("rhythm_responses", "judgment_snapshot", "judgment_context")


def _load_json(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"JSON 不是对象：{path}")
    return raw


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def unwrap_market_insight(raw: dict[str, Any]) -> dict[str, Any]:
    """兼容数据库行包装与直接 payload。"""
    payload = raw.get("payload")
    if isinstance(payload, dict):
        return payload
    return raw


def validate_private_dir(private_dir: Path | None, *, mode: str) -> Path:
    """formal 模式强制 private-dir 显式传入且位于仓库 docs/ 之外。"""
    if mode == "formal":
        if private_dir is None:
            raise ValueError("formal 模式必须显式传入 --private-dir（docs 目录之外）")
        resolved = private_dir.resolve()
        if resolved == REPO_DOCS or REPO_DOCS in resolved.parents:
            raise ValueError("formal 模式的 --private-dir 不得位于仓库 docs/ 目录内")
        return resolved
    if private_dir is not None:
        return private_dir.resolve()
    return (REPO_ROOT / "_tmp" / "m4-private").resolve()


def load_verified_m4_sample(manifest_path: Path) -> dict[str, Any]:
    """读取并复核合格 M4 归档（与正式打包共用 m4_admission 准入逻辑）。"""
    manifest_path = Path(manifest_path)
    admission = verify_archive_dir(manifest_path.parent)
    if not admission.ok:
        raise ValueError(admission.reasons[0] if admission.reasons else "archive_not_admitted")
    if (
        admission.state is None
        or admission.payload is None
        or admission.case is None
        or admission.slot is None
        or admission.read_at is None
    ):
        raise ValueError("archive_incomplete")
    trade_date = str(
        admission.manifest.get("trade_date") or admission.state.get("trade_date") or ""
    )
    return {
        "manifest": admission.manifest,
        "manifest_path": admission.manifest_path,
        "archive_dir": admission.archive_dir,
        "state": admission.state,
        "payload": admission.payload,
        "case": admission.case,
        "slot": admission.slot,
        "state_row_version": admission.state_row_version,
        "payload_row_version": admission.payload_row_version,
        "state_computed_at": admission.state_computed_at,
        "payload_computed_at": admission.payload_computed_at,
        "read_at": admission.read_at,
        "trade_date": trade_date,
    }


def _markdown_baseline(rows: list[dict[str, Any]], label: str) -> str:
    lines = [f"样本口径：{label}。", ""]
    for row in rows:
        lines += [f"### {row['question']}", "", str(row.get("existing") or "未覆盖"), ""]
    return "\n".join(lines).rstrip()


def _markdown_shadow(rows: list[dict[str, Any]], label: str) -> str:
    lines = [f"样本口径：{label}。", ""]
    for row in rows:
        claims = "、".join(row.get("shadow_claims") or []) or "无"
        missing = "；".join(row.get("shadow_missing") or []) or "无"
        lines += [
            f"### {row['question']}",
            "",
            f"状态 {row.get('shadow_status')}；主张 {claims}；缺项 {missing}。",
            "",
            f"对照 {row.get('consistency')}。{row.get('note') or ''}",
            "",
        ]
    return "\n".join(lines).rstrip()


def _q4_gate(run: Any) -> dict[str, str]:
    pricing = run.replay.snapshot.questions["pricing"]
    if isinstance(pricing, PricingQuestionState):
        return {
            "priced_in": pricing.priced_in.status,
            "not_priced_in": pricing.not_priced_in.status,
            "repricing_trigger": pricing.repricing_trigger.status,
        }
    status = pricing.status
    return {
        "priced_in": status,
        "not_priced_in": status,
        "repricing_trigger": status,
    }


def _archive_readability_credential_1900(sample: dict[str, Any]) -> dict[str, Any]:
    """保留 M4 归档入口接受的 19:00 时槽同版本可读凭证（不改写原始时间戳）。"""
    # 复用正式准入 verify_archive_dir 已核定的两表时间（旧 manifest 缺字段时由原始行回读）
    manifest = sample["manifest"]
    state_at = sample.get("state_computed_at") or _dt(manifest.get("state_computed_at"))
    payload_at = sample.get("payload_computed_at") or _dt(manifest.get("payload_computed_at"))
    read_at = sample["read_at"]
    cutoff_1900 = datetime.fromisoformat(f"{sample['trade_date']}T19:00:00+08:00")
    same_row_version = sample["state_row_version"] == sample["payload_row_version"]
    valid = bool(
        same_row_version
        and state_at is not None
        and payload_at is not None
        and state_at <= read_at <= cutoff_1900
        and payload_at <= read_at
    )
    return {
        "accepted_slot": "19:00",
        "nominal_cutoff": str(manifest.get("nominal_cutoff") or "19:00"),
        "cutoff": "19:00",
        "row_version_id": sample["state_row_version"],
        "payload_row_version_id": sample["payload_row_version"],
        "same_row_version": same_row_version,
        "readable_at": read_at.isoformat(),
        "state_computed_at": state_at.isoformat() if state_at is not None else "",
        "payload_computed_at": payload_at.isoformat() if payload_at is not None else "",
        "source": f"m4_archive:{sample['manifest_path'].parent.name}",
        "valid": valid,
    }


def _strict_pit_1600_acceptance(sample: dict[str, Any]) -> dict[str, Any]:
    """单独表达 16:00 严格 PIT 验收结果，不与 19:00 归档准入混为一个标签。"""
    manifest = sample["manifest"]
    cutoff_1600 = datetime.fromisoformat(f"{sample['trade_date']}T16:00:00+08:00")
    state_at = sample.get("state_computed_at") or _dt(manifest.get("state_computed_at"))
    payload_at = sample.get("payload_computed_at") or _dt(manifest.get("payload_computed_at"))
    read_at = sample["read_at"].astimezone(SH)
    reasons: list[str] = []
    slot_cutoff = sample["slot"].data_cutoff.astimezone(SH)
    if slot_cutoff.time() != CANONICAL_DAILY_CHAIN_CUTOFF:
        reasons.append(f"archive_slot_is_{slot_cutoff:%H%M}")
    if state_at is None or state_at > cutoff_1600:
        reasons.append("state_computed_after_1600_cutoff")
    if payload_at is None or payload_at > cutoff_1600:
        reasons.append("payload_computed_after_1600_cutoff")
    if read_at > cutoff_1600:
        reasons.append("readable_credential_after_1600_cutoff")
    if sample["state_row_version"] != sample["payload_row_version"]:
        reasons.append("row_version_mismatch")
    return {
        "cutoff": "16:00",
        "status": "passed" if not reasons else "failed",
        "reasons": reasons,
    }


def build_market_insight_envelope(
    manifest_path: Path,
    *,
    sample_kind: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """从合格 M4 归档生成五问对照 envelope（返回 envelope dict 与私有答案）。"""
    sample = load_verified_m4_sample(manifest_path)
    manifest = sample["manifest"]
    # M4 合格归档只证明「19:00 归档准入」，不证明「16:00 严格 PIT」；
    # 默认按事后重建（reconstructed_post_hoc）标注，禁止把 19:00 样本误标为严格 PIT。
    kind = sample_kind or (
        "synthetic"
        if manifest.get("fixture_kind") == "synthetic"
        else "reconstructed_post_hoc"
    )
    if kind not in SAMPLE_KIND_LABEL:
        raise ValueError(f"unknown sample_kind: {kind}")
    if (
        kind == "strict"
        and sample["slot"].data_cutoff.astimezone(SH).time() > CANONICAL_DAILY_CHAIN_CUTOFF
    ):
        raise ValueError("strict_requires_1600_cutoff")
    label = SAMPLE_KIND_LABEL[kind]
    readability_proof = None
    if kind == "strict":
        readability_proof = ReadabilityProof(
            row_version_id=sample["state_row_version"],
            readable_at=sample["read_at"],
            source=f"m4_archive:{sample['manifest_path'].parent.name}",
        )
    run = run_shadow(
        sample["state"],
        case=sample["case"],
        slot=sample["slot"],
        exported_at=sample["read_at"],
        readability_proof=readability_proof,
        fixture_kind="synthetic" if kind == "synthetic" else "real",
    )
    if kind == "strict" and (run.mode != "strict" or not run.admitted):
        raise ValueError(f"strict_run_not_admitted:{run.mode}")
    if kind == "reconstructed_post_hoc" and run.mode != "reconstructed_post_hoc":
        raise ValueError(f"reconstructed_run_mode_mismatch:{run.mode}")
    comparison = compare_with_market_insight(run, sample["payload"])
    rows = comparison.to_rows()
    readability_credential_1900 = _archive_readability_credential_1900(sample)
    readability_proof_1900 = {
        "cutoff": "19:00",
        "row_version_id": readability_credential_1900["row_version_id"],
        "readable_at": readability_credential_1900["readable_at"],
        "source": readability_credential_1900["source"],
        "valid": readability_credential_1900["valid"],
    }
    strict_pit_1600 = _strict_pit_1600_acceptance(sample)
    envelope = ShadowComparisonEnvelope(
        feature_id="world_market_insight",
        report_date=sample["trade_date"],
        slot=None,
        run_id=f"world_market_insight:{sample['trade_date']}:{kind}:{run.artifact_id[-12:]}",
        profile="world_market_insight",
        as_of=sample["slot"].as_of.isoformat(),
        baseline=ShadowSide(
            variant="匿名输出 A",
            content_type="markdown",
            content=_markdown_baseline(rows, label),
            status="valid",
        ),
        candidate=ShadowSide(
            variant="匿名输出 B",
            content_type="markdown",
            content=_markdown_shadow(rows, label),
            status="valid",
        ),
        evidence_count=len(run.replay.snapshot.evidence),
        comparison={
            "sample_kind": kind,
            "admission": run.mode,
            "strict_pair": kind == "strict",
            "artifact_id": run.artifact_id,
            "row_version_id": sample["state_row_version"],
            "payload_aligned": comparison.payload_aligned,
            "data_cutoff": sample["slot"].data_cutoff.isoformat(),
            "archive_entry_slot": "19:00",
            "archive_admission": readability_credential_1900,
            "readability_proof_1900": readability_proof_1900,
            "strict_pit_1600": strict_pit_1600,
            "rows": rows,
            "missing_fields": list(comparison.missing_fields),
            "manifest_path": str(sample["manifest_path"]),
        },
    )
    private_answers = {
        "sample_id": f"{sample['trade_date']}:{run.artifact_id}",
        "sample_kind": kind,
        "row_version_id": sample["state_row_version"],
        "payload_row_version_id": sample["payload_row_version"],
        "rows": rows,
        "archive_entry_slot": "19:00",
        "archive_admission": readability_credential_1900,
        "readability_proof_1900": readability_proof_1900,
        "strict_pit_1600": strict_pit_1600,
        "gates": {
            "G-Q3": run.replay.snapshot.questions["expectation"].status,
            "G-Q4": _q4_gate(run),
        },
    }
    return envelope.model_dump(mode="json"), private_answers


def build_reference_market_insight_envelope(
    fixture_dir: Path,
    *,
    sample_kind: str = "reconstructed_post_hoc",
) -> tuple[dict[str, Any], dict[str, Any]]:
    """从开发/参考夹具生成事后重建或构造样本的五问对照（显式标记口径）。"""
    fixture_dir = Path(fixture_dir)
    if sample_kind not in ("reconstructed_post_hoc", "synthetic"):
        raise ValueError("reference fixture 只支持 reconstructed_post_hoc / synthetic")
    state = _load_json(fixture_dir / "state_daily.json")
    payload = unwrap_market_insight(_load_json(fixture_dir / "market_insight_daily.json"))
    meta = _load_json(fixture_dir / "fixture_meta.json")
    case = CaseEnvelope.model_validate(_load_json(fixture_dir / "case.json"))
    slot = SlotEnvelope.model_validate(_load_json(fixture_dir / "slot.json"))
    exported_raw = meta.get("exported_at") or meta.get("read_at") or ""
    exported_at = (
        datetime.fromisoformat(str(exported_raw).replace("Z", "+00:00"))
        if exported_raw
        else datetime.now(SH)
    )
    proof: ReadabilityProof | None = None
    if sample_kind == "synthetic":
        facts = StateFacts.from_payload(state)
        if facts is None:
            raise ValueError("state_row_unparsable")
        read_at = _dt(meta.get("read_at")) or exported_at
        proof = ReadabilityProof(
            row_version_id=row_version(facts),
            readable_at=read_at,
            source="synthetic-fixture",
        )
    run = run_shadow(
        state,
        case=case,
        slot=slot,
        exported_at=exported_at,
        readability_proof=proof,
        fixture_kind="synthetic" if sample_kind == "synthetic" else "real",
    )
    if sample_kind == "reconstructed_post_hoc" and run.mode == "strict":
        raise ValueError("reconstructed 参考夹具不应进入 strict 模式")
    comparison = compare_with_market_insight(run, payload)
    rows = comparison.to_rows()
    label = SAMPLE_KIND_LABEL[sample_kind]
    trade_date = str(meta.get("trade_date") or case.anchor_date)
    envelope = ShadowComparisonEnvelope(
        feature_id="world_market_insight",
        report_date=trade_date,
        slot=None,
        run_id=f"world_market_insight:{trade_date}:{sample_kind}:{run.artifact_id[-12:]}",
        profile="world_market_insight",
        as_of=slot.as_of.isoformat(),
        baseline=ShadowSide(
            variant="匿名输出 A",
            content_type="markdown",
            content=_markdown_baseline(rows, label),
            status="valid",
        ),
        candidate=ShadowSide(
            variant="匿名输出 B",
            content_type="markdown",
            content=_markdown_shadow(rows, label),
            status="valid",
        ),
        evidence_count=len(run.replay.snapshot.evidence),
        comparison={
            "sample_kind": sample_kind,
            "admission": run.mode,
            "strict_pair": False,
            "artifact_id": run.artifact_id,
            "row_version_id": run.replay.snapshot.provenance.row_version,
            "payload_aligned": comparison.payload_aligned,
            "data_cutoff": slot.data_cutoff.isoformat(),
            "rows": rows,
            "missing_fields": list(comparison.missing_fields),
        },
    )
    private_answers = {
        "sample_id": f"{trade_date}:{run.artifact_id}",
        "sample_kind": sample_kind,
        "rows": rows,
        "gates": {
            "G-Q3": run.replay.snapshot.questions["expectation"].status,
            "G-Q4": _q4_gate(run),
        },
    }
    return envelope.model_dump(mode="json"), private_answers


def _write_private_sample(
    private_root: Path,
    sample_id: str,
    answers: dict[str, Any],
    *,
    order_sources: bool = True,
) -> Path:
    """把 A/B 映射与答案写到私有目录（公开目录绝不落这些文件）。"""
    digest = hashlib.sha1(sample_id.encode("utf-8")).hexdigest()[:12]
    sample_dir = private_root / digest
    sample_dir.mkdir(parents=True, exist_ok=True)
    mapping_file = sample_dir / "ab_mapping.json"
    if mapping_file.is_file():
        try:
            existing = json.loads(mapping_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
    else:
        existing = None
    if isinstance(existing, dict) and isinstance(existing.get("order"), list) and len(existing["order"]) == 2:
        order = existing["order"]
    else:
        sides = ["v1_shadow", "baseline"]
        if order_sources:
            random.SystemRandom().shuffle(sides)
        order = sides
    marker = hashlib.sha256((sample_id + "|" + "|".join(order)).encode("utf-8")).hexdigest()[:16]
    mapping = {
        "sample_id": sample_id,
        "order": order,
        "X": order[0] if order_sources else "",
        "Y": order[1] if order_sources else "",
        "source_by_side": {"A": order[0], "B": order[1]} if order_sources else {},
        "mapping_fingerprint": hashlib.sha256(json.dumps(order).encode()).hexdigest(),
    }
    mapping_file.write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    answers_with_marker = {**answers, "private_marker": marker}
    (sample_dir / "answers.json").write_text(
        json.dumps(answers_with_marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return sample_dir


def _write_envelope(
    *,
    runs_root: Path,
    profile: str,
    report_date: str,
    envelope: dict[str, Any],
) -> Path:
    # 再次校验契约，防止字段漂移
    ShadowComparisonEnvelope.model_validate(envelope)
    return write_run_archive(
        profile=profile,
        run_id=str(envelope["run_id"]),
        report_date=report_date,
        payload=envelope,
        base_dir=runs_root,
        refresh_console=False,
    )


# ------------------------- rhythm morning（只消费 M3 冻结输入） -------------------------


def validate_rhythm_source(raw: dict[str, Any]) -> None:
    missing = [k for k in RHYTHM_SOURCE_KEYS if k not in raw]
    if missing:
        raise ValueError(
            "rhythm_source_missing_fields:"
            + ",".join(missing)
            + "（只消费 M3 冻结 fixture 或含 rhythm_responses/judgment_snapshot/judgment_context 的 RunArchive，禁止从 M4 状态行直接重建）"
        )
    ctx = raw.get("judgment_context")
    if not isinstance(ctx, dict) or not isinstance(ctx.get("case"), dict) or not isinstance(
        ctx.get("slot"), dict
    ):
        raise ValueError("rhythm_source_invalid_judgment_context")


def _rhythm_sample_kind(raw: dict[str, Any]) -> str:
    explicit = raw.get("sample_kind")
    if isinstance(explicit, str) and explicit in SAMPLE_KIND_LABEL:
        return explicit
    snapshot = raw.get("judgment_snapshot")
    provenance = snapshot.get("provenance") if isinstance(snapshot, dict) else {}
    if not isinstance(provenance, dict):
        provenance = {}
    if provenance.get("fixture_kind") == "synthetic":
        return "synthetic"
    if provenance.get("replay_mode") != "strict" or provenance.get("admitted") is not True:
        return "reconstructed_post_hoc"
    return "strict"


def _rhythm_card(out: dict[str, Any]) -> dict[str, Any]:
    reports = out.get("analysis_reports")
    if not isinstance(reports, dict):
        return {}
    rhythm = reports.get("rhythm_master")
    if not isinstance(rhythm, dict):
        return {}
    card = rhythm.get("rhythm_card")
    return card if isinstance(card, dict) else {}


def _rhythm_markdown(prefix: str, card: dict[str, Any] | None, *, ref_audit: dict[str, Any] | None = None) -> str:
    lines = [prefix, ""]
    if card:
        lines += [
            f"- 仓位序号：{card.get('position_index')}",
            f"- 建议仓位：{(card.get('position_band') or {}).get('text', '未覆盖')}",
        ]
        if card.get("explanation_ref"):
            lines += ["", "### 解释性引用", ""]
            ref = card["explanation_ref"]
            for key in (
                "schema",
                "judgment_id",
                "artifact_id",
                "row_version",
                "source_revision_id",
                "method_version",
                "replay_mode",
                "as_of",
                "data_cutoff",
                "verify_at",
                "q1_state_claims",
            ):
                lines.append(f"- {key}：{ref.get(key)}")
        else:
            lines += ["", "引用：无"]
    if ref_audit and ref_audit.get("status") != "ok":
        lines += [
            "",
            f"- 引用状态：skipped（reason={ref_audit.get('reason', '')}）",
            f"- 缺口：{ref_audit.get('detail') or REFUSAL_TEXT.get(str(ref_audit.get('reason')), '')}",
        ]
    return "\n".join(lines).rstrip()


def build_rhythm_morning_envelope(
    source_archive: Path,
    *,
    sample_kind: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """从 M3 冻结输入 RunArchive 生成 rhythm morning 引用对照。"""
    source_archive = Path(source_archive)
    raw = _load_json(source_archive)
    validate_rhythm_source(raw)
    kind = sample_kind if sample_kind in SAMPLE_KIND_LABEL else _rhythm_sample_kind(raw)

    from aistock_agent.agents.workers import rhythm_master
    from aistock_agent.domain.rhythm import rhythm_engine as engine_mod

    ctx = raw["judgment_context"]
    slot_ctx = ctx.get("slot") or {}
    target_date = str(
        raw.get("target_date")
        or raw.get("report_date")
        or slot_ctx.get("target_date")
        or ""
    )
    if not target_date:
        raise ValueError("rhythm_source_missing_target_date")
    base_state: dict[str, Any] = {
        "trigger_source": "scheduler",
        "refresh_slot": "morning",
        "report_date": target_date,
        "rhythm_responses": raw["rhythm_responses"],
        "judgment_context": ctx,
    }
    with_ref_state = {**base_state, "judgment_snapshot": raw["judgment_snapshot"]}

    calls: list[int] = []
    original = engine_mod.derive_position_index

    def _counted(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        return original(*args, **kwargs)

    # 离线评测生成：禁用 LLM 综合（只用冻结输入回放，不触网、不烧钱、结果可复现）
    orig_run_synthesis = getattr(rhythm_master, "run_synthesis", None)
    orig_validate_synthesis = getattr(rhythm_master, "validate_synthesis", None)

    async def _no_synthesis(*args: Any, **kwargs: Any) -> None:
        return None

    async def _no_validate(*args: Any, **kwargs: Any) -> bool:
        return False

    if orig_run_synthesis is not None:
        setattr(rhythm_master, "run_synthesis", _no_synthesis)
    if orig_validate_synthesis is not None:
        setattr(rhythm_master, "validate_synthesis", _no_validate)
    setattr(engine_mod, "derive_position_index", _counted)
    try:
        before_base = len(calls)
        base_out = asyncio.run(rhythm_master.run(cast(AgentState, dict(base_state))))
        base_calls = len(calls) - before_base
        before_ref = len(calls)
        ref_out = asyncio.run(rhythm_master.run(cast(AgentState, dict(with_ref_state))))
        ref_calls = len(calls) - before_ref
    finally:
        setattr(engine_mod, "derive_position_index", original)
        if orig_run_synthesis is not None:
            setattr(rhythm_master, "run_synthesis", orig_run_synthesis)
        if orig_validate_synthesis is not None:
            setattr(rhythm_master, "validate_synthesis", orig_validate_synthesis)

    base_card = _rhythm_card(base_out)
    ref_card = _rhythm_card(ref_out)
    explanation_ref = ref_card.get("explanation_ref")
    audit = ref_out.get("judgment_ref")
    if not isinstance(audit, dict):
        audit = {"status": "skipped", "reason": "no_snapshot", "detail": ""}
    attached = bool(explanation_ref)
    reason = str(audit.get("reason") or "")
    detail = str(audit.get("detail") or "")
    reference_status = {
        "status": "attached" if attached else "skipped",
        "reason": "" if attached else reason,
        "detail": "" if attached else detail,
    }
    gaps: list[str] = []
    if not attached:
        refusal_hint = REFUSAL_TEXT.get(reason, reason or "未挂引用")
        gaps.append(f"{reason}: {detail or refusal_hint}" if reason else refusal_hint)
    data_missing = ref_card.get("data_missing")
    if isinstance(data_missing, list):
        gaps.extend(str(x) for x in data_missing if str(x).strip())

    label = SAMPLE_KIND_LABEL[kind]
    comparison = {
        "sample_kind": kind,
        "admission": "strict" if attached else "skipped",
        "explanation_ref": explanation_ref,
        "reference_status": reference_status,
        "gaps": gaps,
        "engine_calls": [base_calls, ref_calls],
        "position_index_equal": base_card.get("position_index") == ref_card.get("position_index"),
        "position_text_equal": (base_card.get("position_band") or {}).get("text")
        == (ref_card.get("position_band") or {}).get("text"),
        "position_ledger_equal": base_card.get("position_ledger")
        == ref_card.get("position_ledger"),
        "source_archive": source_archive.name,
    }
    digest = hashlib.sha1(
        f"{source_archive}|{target_date}|{kind}|{explanation_ref}".encode()
    ).hexdigest()[:10]
    envelope = ShadowComparisonEnvelope(
        feature_id="world_rhythm_morning",
        report_date=target_date,
        slot="pre",
        run_id=f"world_rhythm_morning:{target_date}:{kind}:{digest}",
        profile="world_rhythm_morning",
        as_of=str(slot_ctx.get("as_of") or "") or None,
        baseline=ShadowSide(
            variant="匿名输出 A",
            content_type="markdown",
            content=_rhythm_markdown(f"样本口径：{label}。同输入无引用。", base_card, ref_audit=None),
            status="valid",
        ),
        candidate=ShadowSide(
            variant="匿名输出 B",
            content_type="markdown",
            content=_rhythm_markdown(
                f"样本口径：{label}。同输入带引用。",
                ref_card,
                ref_audit=audit,
            ),
            status="valid",
        ),
        comparison=comparison,
    )
    private_answers = {
        "sample_id": envelope.run_id,
        "sample_kind": kind,
        "explanation_ref": explanation_ref,
        "reference_status": reference_status,
        "gaps": gaps,
        "source_archive": str(source_archive),
    }
    return envelope.model_dump(mode="json"), private_answers


def generate_all(
    *,
    m4_archive_root: Path | None,
    runs_root: Path,
    private_dir: Path | None,
    mode: str = "reference",
    reference_fixtures: list[Path] | None = None,
    rhythm_sources: list[Path] | None = None,
    workbench_path: Path | None = None,
    scoring_locked: bool | None = None,
    unblind_confirmed: bool | None = None,
    formal_results_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    from aistock_agent.common.m4_eval import (
        resolve_m4_formal_roots,
        scan_formal_packages,
        scan_m4_manifests,
        scoring_state,
    )

    private_root = validate_private_dir(private_dir, mode=mode)
    private_root.mkdir(parents=True, exist_ok=True)
    runs_root.mkdir(parents=True, exist_ok=True)

    requested_locked = (
        scoring_locked
        if scoring_locked is not None
        else env_flag_enabled("AISTOCK_M4_SCORING_LOCKED")
    )
    requested_unblind = (
        unblind_confirmed
        if unblind_confirmed is not None
        else env_flag_enabled("AISTOCK_M4_UNBLIND_CONFIRMED")
    )
    formal_roots = resolve_m4_formal_roots(formal_results_dirs)
    formal_packages = scan_formal_packages(formal_roots) if formal_roots else []
    stage = scoring_state(
        formal_packages,
        scoring_locked=requested_locked,
        unblind_confirmed=requested_unblind,
    )
    named_visible = bool(stage["named_comparison_visible"])
    # 满 6 个独立合格交易日 + 评分锁定 + 组长确认揭盲后才写公开 RunArchive 根；
    # 否则可识别来源的对照留在私有区。
    comparison_root = runs_root if named_visible else (private_root / "comparisons")
    comparison_root.mkdir(parents=True, exist_ok=True)

    generated: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    manifests = scan_m4_manifests(m4_archive_root) if m4_archive_root else []
    for m in manifests:
        if m.get("capture_status") != "captured" or m.get("admission_status") != "qualified":
            skipped.append({"manifest": str(m.get("manifest_path")), "reason": "not_qualified"})
            continue
        try:
            envelope, answers = build_market_insight_envelope(Path(str(m["manifest_path"])))
            path = _write_envelope(
                runs_root=comparison_root,
                profile="world_market_insight",
                report_date=str(envelope["report_date"]),
                envelope=envelope,
            )
            sample_id = str(answers.get("sample_id") or envelope["run_id"])
            _write_private_sample(private_root, sample_id, answers)
            generated.append(
                {
                    "profile": "world_market_insight",
                    "run_id": envelope["run_id"],
                    "sample_kind": envelope["comparison"]["sample_kind"],
                    "path": str(path),
                }
            )
        except (OSError, ValueError) as exc:
            skipped.append({"manifest": str(m.get("manifest_path")), "reason": str(exc)})

    for fixture in reference_fixtures or []:
        try:
            envelope, answers = build_reference_market_insight_envelope(fixture)
            path = _write_envelope(
                runs_root=comparison_root,
                profile="world_market_insight",
                report_date=str(envelope["report_date"]),
                envelope=envelope,
            )
            _write_private_sample(private_root, str(answers.get("sample_id") or envelope["run_id"]), answers)
            generated.append(
                {
                    "profile": "world_market_insight",
                    "run_id": envelope["run_id"],
                    "sample_kind": envelope["comparison"]["sample_kind"],
                    "path": str(path),
                }
            )
        except (OSError, ValueError) as exc:
            skipped.append({"fixture": str(fixture), "reason": str(exc)})

    for source in rhythm_sources or []:
        try:
            envelope, answers = build_rhythm_morning_envelope(source)
            path = _write_envelope(
                runs_root=comparison_root,
                profile="world_rhythm_morning",
                report_date=str(envelope["report_date"]),
                envelope=envelope,
            )
            _write_private_sample(
                private_root,
                str(answers.get("sample_id") or envelope["run_id"]),
                answers,
                order_sources=False,
            )
            generated.append(
                {
                    "profile": "world_rhythm_morning",
                    "run_id": envelope["run_id"],
                    "sample_kind": envelope["comparison"]["sample_kind"],
                    "path": str(path),
                }
            )
        except (OSError, ValueError) as exc:
            skipped.append({"rhythm_source": str(source), "reason": str(exc)})

    leaks = check_public_leaks(
        runs_dir=runs_root,
        workbench_path=workbench_path,
        private_dirs=[private_root],
    )
    return {
        "run_archive_root": str(runs_root),
        "comparison_root": str(comparison_root),
        "comparison_visibility": "public" if named_visible else "private",
        "named_comparison_visible": named_visible,
        **stage,
        "private_root": str(private_root),
        "generated": generated,
        "skipped": skipped,
        "public_leaks": leaks,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成世界模型内部评测 RunArchive 对照")
    ap.add_argument("--m4-archive-root", type=Path, default=None)
    ap.add_argument("--runs-dir", type=Path, required=True)
    ap.add_argument("--private-dir", type=Path, default=None)
    ap.add_argument("--mode", choices=("formal", "reference"), default="reference")
    ap.add_argument(
        "--reference-fixture",
        type=Path,
        action="append",
        default=[],
        help="开发/参考夹具目录（生成 reconstructed_post_hoc 对照）",
    )
    ap.add_argument(
        "--rhythm-source",
        type=Path,
        action="append",
        default=[],
        help="M3 冻结输入 RunArchive（须含 rhythm_responses/judgment_snapshot/judgment_context）",
    )
    ap.add_argument("--workbench", type=Path, default=None, help="泄漏检查覆盖的工作台 HTML")
    ap.add_argument(
        "--formal-results-dir",
        type=Path,
        action="append",
        default=[],
        help="formal 打包成功结果根（用于判断是否满 6 个独立交易日才解锁公开对照）",
    )
    ap.add_argument(
        "--scoring-locked",
        action="store_true",
        help="评分已锁定（仍需 formal 独立交易日 >= 6 且组长确认揭盲才写公开对照）",
    )
    ap.add_argument(
        "--unblind-confirmed",
        action="store_true",
        help="组长已确认揭盲",
    )
    args = ap.parse_args(argv)
    try:
        result = generate_all(
            m4_archive_root=args.m4_archive_root,
            runs_root=args.runs_dir,
            private_dir=args.private_dir,
            mode=args.mode,
            reference_fixtures=args.reference_fixture,
            rhythm_sources=args.rhythm_source,
            workbench_path=args.workbench,
            scoring_locked=True if args.scoring_locked else None,
            unblind_confirmed=True if args.unblind_confirmed else None,
            formal_results_dirs=args.formal_results_dir,
        )
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not result["public_leaks"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
