"""V1-M4 评审包生成器（开发回归 / 正式盲测共用）。

只做三件事：冻结哈希 → 生成匿名 A/B 与共用事实卡 → 生成评分表骨架。
**A/B 映射与答案写到 ``_private/``，不进交付包**。

用法::

    ./.venv/Scripts/python.exe scripts/v1_m4_review_package.py \
        --fixture tests/fixtures/brain_v4/v1_m2/2026-12-09 \
        --out docs/planning/m4-dev-2026-12-09 \
        --label 开发回归
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from aistock_agent.common.m4_eval import (
    scan_formal_packages,
    select_formal_packages_per_day,
)
from aistock_agent.domain.top_level.m4_admission import verify_archive_dir
from aistock_agent.domain.top_level.market_insight_shadow import (
    ReadabilityProof,
    StateFacts,
    compare_with_market_insight,
    row_version,
    run_shadow,
)
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

INPUT_FILES = (
    "state_daily.json",
    "market_insight_daily.json",
    "case.json",
    "slot.json",
    "fixture_meta.json",
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load(fixture: Path, name: str) -> dict[str, Any]:
    raw = json.loads((fixture / name).read_text(encoding="utf-8"))
    return cast(dict[str, Any], raw)


def _load_market_insight(fixture: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """读取 market_insight_daily.json，返回 (payload, row_meta)。

    兼容两种真实结构：
    - 采集脚本写出的数据库行包装 ``{trade_date, payload, spec_version, computed_at}``；
    - 早期开发夹具直接存 payload 本身。
    """
    raw = _load(fixture, "market_insight_daily.json")
    if isinstance(raw, dict) and isinstance(raw.get("payload"), dict):
        row_meta = {
            "wrapped": True,
            "computed_at": raw.get("computed_at"),
            "spec_version": raw.get("spec_version"),
            "trade_date": raw.get("trade_date"),
        }
        return raw["payload"], row_meta
    return (raw if isinstance(raw, dict) else {}), {"wrapped": False}


def _state_computed_at(meta: dict[str, Any], raw_state: dict[str, Any]) -> str:
    return str(meta.get("state_computed_at") or raw_state.get("computed_at") or "")


def _payload_computed_at(
    meta: dict[str, Any], payload: dict[str, Any], row_meta: dict[str, Any]
) -> str:
    return str(
        meta.get("payload_computed_at")
        or row_meta.get("computed_at")
        or payload.get("computed_at")
        or ""
    )


def freeze_manifest(fixture: Path, label: str) -> dict[str, Any]:
    meta = _load(fixture, "fixture_meta.json")
    payload, row_meta = _load_market_insight(fixture)
    extra = {
        key: meta[key]
        for key in (
            "read_at",
            "state_computed_at",
            "payload_computed_at",
            "state_row_version",
            "baseline_referenced_row_version",
            "baseline_row_version_id",
            "cutoff_readable_proof",
            "baseline_readable_proof",
            "qualification",
            "rejection_reason",
            "file_sha256",
        )
        if key in meta
    }
    computed_at = (
        meta.get("computed_at")
        or meta.get("payload_computed_at")
        or row_meta.get("computed_at")
        or payload.get("computed_at")
        or ""
    )
    exported_at = meta.get("exported_at") or meta.get("read_at") or computed_at
    return {
        **extra,
        "label": label,
        "trade_date": meta.get("trade_date") or row_meta.get("trade_date") or "",
        "nominal_cutoff": "19:00",
        "market_window_end": "15:00",
        "computed_at": computed_at,
        "exported_at": exported_at,
        "source": meta.get("source") or "生产只读导出",
        "files": {name: _sha256(fixture / name) for name in INPUT_FILES if (fixture / name).exists()},
    }


@dataclass(frozen=True)
class Admission:
    """正式打包准入结论（凭证链核验）。"""

    ok: bool
    reasons: tuple[str, ...]
    proof: ReadabilityProof | None
    state_row_version: str
    baseline_row_version: str


def _dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _payload_row_version_id(payload: dict[str, Any]) -> str:
    """基线 payload 自己声明的状态行版本（app-api 写入的 provenance.state.row_version_id）。"""
    provenance = payload.get("provenance") or {}
    state = provenance.get("state") or {}
    return str(state.get("row_version_id") or state.get("row_version") or "")


def assess_admission(fixture: Path, slot: SlotEnvelope) -> Admission:
    """写文件前核验凭证链。

    1. 基线 payload **自己声明**的 `row_version_id` 必须等于原始状态行现算版本；
    2. 两份原始文件的 SHA-256 必须等于采集时记录值（内容变了就是另一份输入）；
    3. 状态行与基线**各自**有 cutoff 前的可读凭证。

    任一不满足即拒绝正式打包（不降级成"勉强能跑"）。
    """
    meta = _load(fixture, "fixture_meta.json")
    raw_state = _load(fixture, "state_daily.json")
    payload, row_meta = _load_market_insight(fixture)
    facts = StateFacts.from_payload(raw_state)
    if facts is None:
        return Admission(False, ("state_row_unparsable",), None, "", "")
    actual = row_version(facts)
    baseline = _payload_row_version_id(payload)

    reasons: list[str] = []
    if not baseline:
        reasons.append("baseline_row_version_missing")
    elif baseline != actual:
        reasons.append("baseline_row_version_mismatch")

    recorded = meta.get("files") or {}
    raw_state_for_hash = fixture / "state_daily.json"
    insight_for_hash = fixture / "market_insight_daily.json"
    for path, name, code in (
        (raw_state_for_hash, "state_daily.json", "state_file_hash_mismatch"),
        (insight_for_hash, "market_insight_daily.json", "baseline_file_hash_mismatch"),
    ):
        expected = str(recorded.get(name) or "")
        if not expected:
            reasons.append(f"{code}_missing")
        elif not path.exists() or _sha256(path) != expected:
            reasons.append(code)

    # 正式准入四项时点约束（全部同时检查）：
    # state_computed_at <= read_at、payload_computed_at <= read_at、read_at <= 19:00
    read_at = _dt(meta.get("read_at"))
    state_computed_raw = _state_computed_at(meta, raw_state)
    payload_computed_raw = _payload_computed_at(meta, payload, row_meta)
    state_at_dt = _dt(state_computed_raw) or facts.computed_at
    payload_at_dt = _dt(payload_computed_raw)
    cutoff_proof = _dt(meta.get("cutoff_readable_proof"))
    baseline_proof = _dt(meta.get("baseline_readable_proof"))

    if read_at is None:
        reasons.append("missing_readability_proof")
    else:
        if read_at > slot.data_cutoff:
            reasons.append("proof_time_out_of_range")
        if state_at_dt is None:
            reasons.append("state_computed_at_missing")
        elif state_at_dt > read_at:
            reasons.append("state_computed_after_read")
        if payload_at_dt is None:
            reasons.append("payload_computed_at_missing")
        elif payload_at_dt > read_at:
            reasons.append("payload_computed_after_read")

    # 兼容旧凭证字段（存在时同样纳入区间检查）
    if cutoff_proof is not None and not (facts.computed_at <= cutoff_proof <= slot.data_cutoff):
        if "proof_time_out_of_range" not in reasons:
            reasons.append("proof_time_out_of_range")
    if baseline_proof is not None:
        if baseline_proof > slot.data_cutoff:
            reasons.append("baseline_proof_after_cutoff")
        elif payload_at_dt is not None and baseline_proof < payload_at_dt:
            reasons.append("baseline_proof_before_generation")

    readable_at = read_at or cutoff_proof or baseline_proof
    proof = (
        ReadabilityProof(
            row_version_id=actual,
            readable_at=readable_at,
            source=str(meta.get("source") or ""),
        )
        if readable_at is not None
        else None
    )
    return Admission(not reasons, tuple(reasons), proof, actual, baseline)


def _ab_order(sample_id: str, private: Path) -> tuple[tuple[str, str], str]:
    """每案**一次**随机分配；映射落私有文件，重跑一律沿用（不重新洗牌）。

    返回 ((X 来源, Y 来源), 分配方式)。
    """
    mapping_file = private / "ab_mapping.json"
    if mapping_file.exists():
        saved = json.loads(mapping_file.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            order = saved.get("order")
            if (
                saved.get("sample_id") == sample_id
                and isinstance(order, list)
                and len(order) == 2
                and all(isinstance(item, str) for item in order)
            ):
                return (str(order[0]), str(order[1])), "reused"
    sides = ["v1_shadow", "baseline"]
    random.SystemRandom().shuffle(sides)
    return (sides[0], sides[1]), "assigned"


def _shadow_side(snapshot: Any) -> str:
    lines = []
    for key in ("world_change", "transmission", "expectation", "pricing", "regime_break"):
        state = snapshot.questions[key]
        if hasattr(state, "priced_in"):
            lines.append(
                f"- {key}: **{state.status}**（已含 {state.priced_in.status}"
                f" / 未含 {state.not_priced_in.status}"
                f" / 重定价 {state.repricing_trigger.status}）"
            )
        else:
            note = "；".join(state.missing) if state.missing else "—"
            lines.append(f"- {key}: **{state.status}**（缺口：{note}）")
    return "\n".join(lines)


def _baseline_side(payload: dict[str, Any]) -> str:
    regime = payload.get("regime") or {}
    return "\n".join(
        [
            f"- 现象：{payload.get('phenomenon') or '未覆盖'}",
            f"- 位置：{(payload.get('position') or {}).get('summary') or '未覆盖'}",
            f"- 局面：{regime.get('label') or '未覆盖'}（{regime.get('id')}，第 {regime.get('days')} 天）",
            "- 基线：" + (
                "；".join(
                    f"{item.get('cell')}（P(涨)={item.get('prob_up')}，n_eff={item.get('n_eff')}）"
                    for item in payload.get("baseline") or []
                    if isinstance(item, dict)
                )
                or "未覆盖"
            ),
            f"- 约束：{payload.get('constraint') or '未覆盖'}",
            f"- 失效：{payload.get('invalidation') or '未覆盖'}",
            f"- 降级：{payload.get('degraded') or []}",
        ]
    )


def _validate_formal_private_dir(private_dir: Path | None) -> Path:
    if private_dir is None:
        raise SystemExit("拒绝正式打包：必须显式传入 docs 目录之外的 --private-dir")
    repo_docs = (Path(__file__).resolve().parents[1] / "docs").resolve()
    resolved = private_dir.resolve()
    if resolved == repo_docs or repo_docs in resolved.parents:
        raise SystemExit("拒绝正式打包：--private-dir 不得位于仓库 docs 目录内")
    return resolved


def _question_answers(
    snapshot: Any, payload: dict[str, Any], questions: list[str]
) -> dict[str, list[str]]:
    """按问项生成两路匿名回答；缺答统一标「未覆盖」。"""
    question_keys = ("world_change", "transmission", "expectation", "pricing", "regime_break")
    shadow_answers: list[str] = []
    for key in question_keys:
        state = snapshot.questions.get(key)
        if state is None:
            shadow_answers.append("未覆盖")
            continue
        if key == "pricing" and hasattr(state, "priced_in"):
            priced_in = state.priced_in
            claims = list(getattr(priced_in, "claims", []) or [])
            status = str(getattr(priced_in, "status", ""))
            if not claims or status == "insufficient":
                shadow_answers.append("未覆盖")
            else:
                shadow_answers.append(f"{status}：{'、'.join(claims)}")
            continue
        claims = list(getattr(state, "claims", []) or [])
        status = str(getattr(state, "status", ""))
        if not claims or status == "insufficient":
            shadow_answers.append("未覆盖")
        else:
            shadow_answers.append(f"{status}：{'、'.join(claims)}")

    phenomenon = str(payload.get("phenomenon") or "").strip()
    position = payload.get("position")
    position_summary = str(position.get("summary") or "").strip() if isinstance(position, dict) else ""
    baseline_first = ""
    baseline = payload.get("baseline")
    if isinstance(baseline, list) and baseline and isinstance(baseline[0], dict):
        first = baseline[0]
        baseline_first = f"基线 {first.get('cell')}：P(涨)={first.get('prob_up')}，n_eff={first.get('n_eff')}"
    invalidation = payload.get("invalidation")
    invalidation_text = (
        "；".join(str(x) for x in invalidation if str(x).strip())
        if isinstance(invalidation, list)
        else str(invalidation or "").strip()
    )
    baseline_raw = [
        "；".join(x for x in (phenomenon, position_summary) if x),
        "未覆盖",
        "未覆盖",
        "；".join(x for x in (position_summary, baseline_first) if x),
        invalidation_text,
    ]
    baseline_answers = [text.strip() or "未覆盖" for text in baseline_raw]
    assert len(questions) >= len(question_keys)
    return {
        "v1_shadow": shadow_answers + ["未覆盖"] * (len(questions) - len(shadow_answers)),
        "baseline": baseline_answers + ["未覆盖"] * (len(questions) - len(baseline_answers)),
    }


def _emit_package(
    *,
    out: Path,
    private: Path,
    manifest: dict[str, Any],
    label: str,
    raw: dict[str, Any],
    payload: dict[str, Any],
    snapshot: Any,
    comparison: Any,
    sample_id: str,
    mode: str,
    order_mode: str,
    run: Any,
) -> dict[str, Any]:
    """写全部打包产物，**manifest 最后落盘**（成功后才发布 packaging.status=succeeded）。"""
    out.mkdir(parents=True, exist_ok=True)
    private.mkdir(parents=True, exist_ok=True)
    if mode == "formal" and (out / "manifest.json").exists():
        (out / "manifest.json").unlink()
    order, _ = _ab_order(sample_id, private)

    sides = {"v1_shadow": _shadow_side(snapshot), "baseline": _baseline_side(payload)}
    ab = [
        f"# 匿名 A/B 对照（{label}）",
        "",
        f"- 样本代号：S-{hashlib.sha1(sample_id.encode()).hexdigest()[:8]}",
        "- 说明：X / Y 顺序由抽签决定，映射单独保管，揭盲前不公开",
        "",
    ]
    for idx, side in enumerate(order, start=1):
        tag = "X" if idx == 1 else "Y"
        ab += [f"## 输出 {tag}", "", _mask(sides[side]), ""]
    (out / "ab_package.md").write_text(_mask("\n".join(ab)), encoding="utf-8")

    facts = [
        f"# 共用事实与证据卡（{label}）",
        "",
        f"- 交易日：{manifest['trade_date']}",
        "- 名义 cutoff：19:00；行情窗口终点：15:00",
        f"- computed_at：{manifest.get('computed_at', '')}",
        f"- exported_at：{manifest.get('exported_at', '')}",
        f"- 证据条数：{len(snapshot.evidence)}",
        f"- claim 条数：{len(snapshot.claim_ids)}",
        "",
        "## 关键事实",
        "",
        "| 指标 | 值 |",
        "|---|---|",
    ]
    for key, val in (
        ("traded_count", raw.get("traded_count")),
        ("breadth_up_ratio", raw.get("breadth_up_ratio")),
        ("limit_up_count", raw.get("limit_up_count")),
        ("limit_down_count", raw.get("limit_down_count")),
        ("ew_ret", raw.get("ew_ret")),
        ("bucket_breadth", raw.get("bucket_breadth")),
        ("bucket_margin", raw.get("bucket_margin")),
    ):
        facts.append(f"| {key} | {val} |")
    (out / "facts_card.md").write_text(_mask("\n".join(facts)) + "\n", encoding="utf-8")

    x_side, y_side = order[0], order[1]
    answer_maps = _question_answers(
        snapshot, payload, [row.question for row in comparison.rows]
    )
    rows = [
        f"# 评分表（{label}）",
        "",
        "> 统一 X / Y 栏：不写来源名。机械列由脚本生成，**人评列留空**；缺答标「未覆盖」。",
        "",
        "| 问题 | X 回答 | Y 回答 | 证据 | 时点 | 替代解释 | 缺口 | 一致性 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for idx, row in enumerate(comparison.rows):
        q = row.question
        x_text = _mask(str(answer_maps[x_side][idx])) or "未覆盖"
        y_text = _mask(str(answer_maps[y_side][idx])) or "未覆盖"
        if x_text.strip() in ("—", "-", ""):
            x_text = "未覆盖"
        if y_text.strip() in ("—", "-", ""):
            y_text = "未覆盖"
        is_q34 = q.startswith("Q3") or q.startswith("Q4")
        if is_q34:
            # Q3/Q4 预填判定只保存在私有 answers.json，公开评分表留待人评
            evidence = on_time = gap = consistency = "待评"
        else:
            evidence = "有支持" if row.shadow_claims else "无"
            on_time = "≤ cutoff" if row.shadow_status != "insufficient" else "待评"
            gap = _mask("；".join(row.shadow_missing)) or "未覆盖"
            consistency = CONSISTENCY_TEXT.get(row.consistency, row.consistency)
        rows.append(
            f"| {q} | {x_text[:80]} | {y_text[:80]} | {evidence} | {on_time} | 待评 | "
            f"{gap} | {consistency} |"
        )
    (out / "scoring.md").write_text(_mask("\n".join(rows)) + "\n", encoding="utf-8")

    mapping = {
        "sample_id": sample_id,
        "order": list(order),
        "X": order[0],
        "Y": order[1],
        "artifact_id": run.artifact_id,
        "mode": run.mode,
        "label": label,
    }
    (private / "ab_mapping.json").write_text(
        json.dumps(mapping, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (private / "answers.json").write_text(
        json.dumps(
            {
                "sample_id": sample_id,
                "gates": {
                    "G-Q3": snapshot.questions["expectation"].status,
                    "G-Q4": {
                        "priced_in": snapshot.questions["pricing"].priced_in.status,
                        "not_priced_in": snapshot.questions["pricing"].not_priced_in.status,
                        "repricing_trigger": snapshot.questions["pricing"].repricing_trigger.status,
                    },
                },
                "prefilled_judgments": {
                    "G-Q3": snapshot.questions["expectation"].status,
                    "G-Q4": {
                        "priced_in": snapshot.questions["pricing"].priced_in.status,
                        "not_priced_in": snapshot.questions["pricing"].not_priced_in.status,
                        "repricing_trigger": snapshot.questions["pricing"].repricing_trigger.status,
                    },
                    "rows": [
                        {
                            "question": row.question,
                            "shadow_status": row.shadow_status,
                            "shadow_claims": list(row.shadow_claims),
                            "shadow_missing": list(row.shadow_missing),
                            "consistency": row.consistency,
                            "note": row.note,
                        }
                        for row in comparison.rows
                    ],
                },
                "判定规则": "五问 × 四列；两项门禁独立，不与其它问题等权",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # 全部产物写完后再发布 succeeded manifest（中途失败不会留下成功清单）
    manifest = {**manifest}
    manifest["packaging"] = {
        "mode": mode,
        "status": "succeeded" if mode == "formal" else mode,
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"manifest": manifest, "mapping": mapping, "mode": run.mode, "order_mode": order_mode}


def build(
    fixture: Path,
    out: Path,
    label: str,
    private_dir: Path | None = None,
    *,
    mode: str = "reference",
) -> dict[str, Any]:
    raw = _load(fixture, "state_daily.json")
    payload, _row_meta = _load_market_insight(fixture)
    meta = _load(fixture, "fixture_meta.json")
    case = CaseEnvelope.model_validate(_load(fixture, "case.json"))
    slot = SlotEnvelope.model_validate(_load(fixture, "slot.json"))
    admission = assess_admission(fixture, slot)
    private = (
        _validate_formal_private_dir(private_dir)
        if mode == "formal"
        else (private_dir if private_dir is not None else out.parent / ".m4-private" / out.name)
    )
    exported_raw = meta.get("exported_at") or meta.get("read_at") or ""
    if mode == "formal":
        if not admission.ok:
            raise SystemExit(
                "拒绝正式打包：" + ", ".join(admission.reasons) + f"（label={label} 仅作文案）"
            )
        if not exported_raw:
            raise SystemExit("拒绝正式打包：缺少 exported_at / read_at，无法确定导出时刻")
        exported_at = datetime.fromisoformat(str(exported_raw).replace("Z", "+00:00"))
        run = run_shadow(
            raw,
            case=case,
            slot=slot,
            exported_at=exported_at,
            readability_proof=admission.proof,
        )
        if run.mode != "strict" or not run.admitted:
            raise SystemExit(f"拒绝正式打包：run_shadow 未进入严格准入（mode={run.mode}）")
    else:
        exported_at = (
            datetime.fromisoformat(str(exported_raw).replace("Z", "+00:00"))
            if exported_raw
            else datetime.now().astimezone()
        )
        run = run_shadow(raw, case=case, slot=slot, exported_at=exported_at)
    snapshot = run.replay.snapshot
    comparison = compare_with_market_insight(run, payload)
    sample_id = f"{meta['trade_date']}:{run.artifact_id}"
    manifest = freeze_manifest(fixture, label)
    order_mode = "reused" if (private / "ab_mapping.json").exists() else "assigned"
    return _emit_package(
        out=out,
        private=private,
        manifest=manifest,
        label=label,
        raw=raw,
        payload=payload,
        snapshot=snapshot,
        comparison=comparison,
        sample_id=sample_id,
        mode=mode,
        order_mode=order_mode,
        run=run,
    )


def build_from_archive(
    archive_dir: Path,
    out: Path,
    label: str,
    private_dir: Path | None,
    *,
    mode: str = "formal",
) -> dict[str, Any]:
    """直接消费 app-api 自动归档目录；formal 模式用共享 m4_admission 复核四份文件哈希/版本/19:00 凭证。"""
    if mode != "formal":
        raise SystemExit("archive 输入仅用于 --mode formal")
    private = _validate_formal_private_dir(private_dir)
    admission = verify_archive_dir(archive_dir)
    if not admission.ok:
        raise SystemExit("拒绝正式打包：" + ", ".join(admission.reasons) + f"（label={label} 仅作文案）")
    if (
        admission.state is None
        or admission.payload is None
        or admission.case is None
        or admission.slot is None
        or admission.read_at is None
    ):
        raise SystemExit("拒绝正式打包：归档内容不完整")
    read_at = admission.read_at
    run = run_shadow(
        admission.state,
        case=admission.case,
        slot=admission.slot,
        exported_at=read_at,
        readability_proof=ReadabilityProof(
            row_version_id=admission.state_row_version,
            readable_at=read_at,
            source=f"m4_archive:{archive_dir.name}",
        ),
    )
    if run.mode != "strict" or not run.admitted:
        raise SystemExit(f"拒绝正式打包：run_shadow 未进入严格准入（mode={run.mode}）")
    trade_date = str(admission.manifest.get("trade_date") or admission.state.get("trade_date") or "")
    manifest = {
        "label": label,
        "trade_date": trade_date,
        "nominal_cutoff": "19:00",
        "market_window_end": "15:00",
        "read_at": admission.manifest.get("read_at"),
        "state_computed_at": admission.manifest.get("state_computed_at"),
        "payload_computed_at": admission.manifest.get("payload_computed_at"),
        "computed_at": admission.manifest.get("payload_computed_at"),
        "exported_at": admission.manifest.get("read_at"),
        "state_row_version": admission.state_row_version,
        "payload_row_version": admission.payload_row_version,
        "source": admission.manifest.get("source") or "app-api 自动归档",
        "archive_dir": str(archive_dir),
        "files": dict(admission.sha256),
    }
    sample_id = f"{trade_date}:{run.artifact_id}"
    order_mode = "reused" if (private / "ab_mapping.json").exists() else "assigned"
    return _emit_package(
        out=out,
        private=private,
        manifest=manifest,
        label=label,
        raw=admission.state,
        payload=admission.payload,
        snapshot=run.replay.snapshot,
        comparison=compare_with_market_insight(run, admission.payload),
        sample_id=sample_id,
        mode="formal",
        order_mode=order_mode,
        run=run,
    )


def consume_m4_archive_root(
    archive_root: Path,
    formal_root: Path,
    private_dir: Path | None,
    *,
    label: str = "盲测",
) -> dict[str, Any]:
    """按交易日消费 app-api 自动归档：每日只冻结首对合格样本，已有正式结果不覆盖。"""
    private = _validate_formal_private_dir(private_dir)
    archive_root = Path(archive_root)
    formal_root = Path(formal_root)
    formal_root.mkdir(parents=True, exist_ok=True)
    existing_days = {
        str(p.get("trade_date") or "")
        for p in select_formal_packages_per_day(scan_formal_packages([formal_root]))
    }
    by_day: dict[str, list[Path]] = {}
    for manifest_path in sorted(archive_root.rglob("manifest.json")):
        if any(part.startswith(".tmp-") for part in manifest_path.relative_to(archive_root).parts):
            continue
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        day = str(raw.get("trade_date") or manifest_path.parent.parent.name)
        by_day.setdefault(day, []).append(manifest_path.parent)

    frozen: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for day in sorted(by_day):
        if day in existing_days:
            skipped.append({"trade_date": day, "reason": "already_frozen"})
            continue
        qualified = []
        for archive_dir in by_day[day]:
            admission = verify_archive_dir(archive_dir)
            if admission.ok and admission.read_at is not None and admission.payload_computed_at is not None:
                qualified.append((admission.read_at, admission.payload_computed_at, admission.state_row_version, archive_dir))
            else:
                skipped.append(
                    {
                        "trade_date": day,
                        "archive_dir": str(archive_dir),
                        "reason": ",".join(admission.reasons) or "not_qualified",
                    }
                )
        if not qualified:
            skipped.append({"trade_date": day, "reason": "no_qualified_sample"})
            continue
        qualified.sort(key=lambda item: (item[0], item[1], item[2], str(item[3])))
        selected = qualified[0]
        for _r, _p, _v, other in qualified[1:]:
            skipped.append(
                {
                    "trade_date": day,
                    "archive_dir": str(other),
                    "reason": "not_first_qualified_of_day",
                }
            )
        out_dir = formal_root / day
        try:
            result = build_from_archive(
                selected[3],
                out_dir,
                label,
                private,
                mode="formal",
            )
            frozen.append(
                {
                    "trade_date": day,
                    "archive_dir": str(selected[3]),
                    "state_row_version": selected[2],
                    "payload_computed_at": str(result["manifest"].get("payload_computed_at") or ""),
                    "out_dir": str(out_dir),
                    "run_mode": result["mode"],
                }
            )
        except (Exception, SystemExit) as exc:  # 中途失败不发布 succeeded，不计数
            skipped.append(
                {
                    "trade_date": day,
                    "archive_dir": str(selected[3]),
                    "reason": f"packaging_failed:{exc}",
                }
            )
    return {
        "formal_root": str(formal_root),
        "private_root": str(private),
        "frozen": frozen,
        "skipped": skipped,
    }


FORBIDDEN_TOKENS = (
    "v1_shadow", "baseline", "影子", "shadow", "现有洞见",
    "artifact_id", "m2_", "wm.v1", "reconstructed_post_hoc",
)

CONSISTENCY_TEXT = {
    "consistent": "一致",
    "partial": "部分对应",
    "shadow_stricter": "更保守",
    "not_comparable": "不可比",
}


def _mask(text: str) -> str:
    """交付包里的措辞清洗：把能指向来源的词换成中性说法。"""
    return text.replace("影子只做日链投影", "本管线只做日链投影").replace("影子", "本管线")


def check_leaks(out: Path) -> list[str]:
    """交付包内不得出现能指向来源的字符串（映射与答案只在私有目录）。"""
    hits: list[str] = []
    for path in sorted(out.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in FORBIDDEN_TOKENS:
            if token in text:
                hits.append(f"{path.relative_to(out)}: {token}")
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--fixture", type=Path, default=None)
    parser.add_argument("--archive-dir", type=Path, default=None)
    parser.add_argument("--m4-archive-root", type=Path, default=None)
    parser.add_argument("--formal-root", type=Path, default=None)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--label", default="开发回归")
    parser.add_argument("--private-dir", type=Path, default=None)
    parser.add_argument(
        "--mode",
        choices=("formal", "reference", "dev"),
        default="reference",
        help="formal 直接消费 app-api 自动归档并走共享准入；label 只控制展示文案",
    )
    args = parser.parse_args(argv)
    if args.mode == "formal" and args.m4_archive_root is not None:
        if args.formal_root is None:
            parser.error("--mode formal --m4-archive-root 需要 --formal-root")
        result = consume_m4_archive_root(
            args.m4_archive_root,
            args.formal_root,
            args.private_dir,
            label=args.label,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    if args.mode == "formal" and args.archive_dir is not None:
        if args.out is None:
            parser.error("--mode formal --archive-dir 需要 --out")
        result = build_from_archive(
            args.archive_dir,
            args.out,
            args.label,
            args.private_dir,
            mode="formal",
        )
        print(json.dumps(result["mapping"], ensure_ascii=False))
        print("order:", result["order_mode"], "| mode:", result["mode"])
        return 0
    if args.fixture is None or args.out is None:
        parser.error("需要 --fixture 与 --out（或 formal 归档参数）")
    result = build(args.fixture, args.out, args.label, args.private_dir, mode=args.mode)
    print(json.dumps(result["mapping"], ensure_ascii=False))
    print("order:", result["order_mode"], "| mode:", result["mode"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
