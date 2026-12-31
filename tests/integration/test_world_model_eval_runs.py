"""世界模型评测生成：M4 合格归档五问对照、rhythm morning 冻结输入引用对照、私有隔离与泄漏检查。"""

from __future__ import annotations

import copy
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.common.m4_eval import check_public_leaks
from aistock_agent.domain.top_level.market_insight_shadow import (
    ReadabilityProof,
    StateFacts,
    row_version,
    run_shadow,
)
from aistock_agent.research.contracts import ShadowComparisonEnvelope
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import build_world_model_eval_runs as eval_runs  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
DEV = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"
WORKBENCH = Path(__file__).resolve().parents[2] / "docs" / "项目工作台.html"


def _json_bytes(obj: object) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _make_m4_archive(
    root: Path,
    *,
    trade_date: str = "2026-12-09",
    state_computed_at: str = "2026-12-09T15:55:00+08:00",
    payload_computed_at: str = "2026-12-09T15:56:00+08:00",
    read_at: str = "2026-12-09T18:30:00.123456+08:00",
    fixture_kind: str = "real",
    capture_status: str = "captured",
    admission_status: str = "qualified",
    version_mismatch: bool = False,
) -> Path:
    fixture = DEV
    state = json.loads((fixture / "state_daily.json").read_text(encoding="utf-8"))
    state["computed_at"] = state_computed_at
    payload = json.loads((fixture / "market_insight_daily.json").read_text(encoding="utf-8"))
    facts = StateFacts.from_payload(state)
    assert facts is not None
    state_rv = row_version(facts)
    payload.setdefault("provenance", {}).setdefault("state", {})["row_version_id"] = (
        "state_daily_row:2026-12-09@v1#2026-12-09T15:50:00+08:00"
        if version_mismatch
        else state_rv
    )
    payload["provenance"]["state"]["computed_at"] = state_computed_at
    wrapper = {
        "trade_date": trade_date,
        "payload": payload,
        "spec_version": "v1",
        "computed_at": payload_computed_at,
    }
    case = json.loads((fixture / "case.json").read_text(encoding="utf-8"))
    slot = json.loads((fixture / "slot.json").read_text(encoding="utf-8"))

    state_bytes = _json_bytes(state)
    insight_bytes = _json_bytes(wrapper)
    case_bytes = _json_bytes(case)
    slot_bytes = _json_bytes(slot)
    manifest = {
        "schema_version": "m4.archive.manifest.v1",
        "trade_date": trade_date,
        "fixture_kind": fixture_kind,
        "source": "test-m4-archive",
        "nominal_cutoff": "19:00",
        "state_row_version": state_rv,
        "payload_row_version": payload.get("provenance", {})
        .get("state", {})
        .get("row_version_id"),
        "state_computed_at": state_computed_at,
        "payload_computed_at": payload_computed_at,
        "read_at": read_at,
        "write_succeeded_at": payload_computed_at,
        "files": ["state_daily.json", "market_insight_daily.json", "case.json", "slot.json"],
        "sha256": {
            "state_daily.json": hashlib.sha256(state_bytes).hexdigest(),
            "market_insight_daily.json": hashlib.sha256(insight_bytes).hexdigest(),
        },
        "aux_sha256": {
            "case.json": hashlib.sha256(case_bytes).hexdigest(),
            "slot.json": hashlib.sha256(slot_bytes).hexdigest(),
        },
        "capture_status": capture_status,
        "admission_status": admission_status,
        "failure_reason": None if admission_status == "qualified" else "test_rejected",
        "reasons": [] if admission_status == "qualified" else ["test_rejected"],
    }
    archive_dir = (
        root
        / trade_date
        / quote(state_rv, safe="")
        / quote(payload_computed_at, safe="")
    )
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / "state_daily.json").write_bytes(state_bytes)
    (archive_dir / "market_insight_daily.json").write_bytes(insight_bytes)
    (archive_dir / "case.json").write_bytes(case_bytes)
    (archive_dir / "slot.json").write_bytes(slot_bytes)
    manifest_bytes = _json_bytes(manifest)
    (archive_dir / "manifest.json").write_bytes(manifest_bytes)
    return archive_dir


# ---------------- market_insight 五问对照 ----------------


def test_market_insight_from_qualified_m4_archive_is_reconstructed_not_strict(tmp_path: Path) -> None:
    """19:00 归档准入不等于 16:00 严格 PIT：合格归档默认按事后重建标注，不标严格 PIT。"""
    m4_root = tmp_path / "m4"
    _make_m4_archive(m4_root)
    runs_root = tmp_path / "runs"
    private_root = tmp_path / "private"

    result = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=runs_root,
        private_dir=private_root,
        mode="reference",
        workbench_path=WORKBENCH,
    )
    assert result["skipped"] == []
    assert result["public_leaks"] == []
    assert len(result["generated"]) == 1
    item = result["generated"][0]
    assert item["profile"] == "world_market_insight"
    assert item["sample_kind"] == "reconstructed_post_hoc"
    run_path = Path(item["path"])
    raw = json.loads(run_path.read_text(encoding="utf-8"))
    env = ShadowComparisonEnvelope.model_validate(raw)
    assert env.feature_id == "world_market_insight"
    assert env.slot is None
    comp = env.comparison or {}
    assert comp["sample_kind"] == "reconstructed_post_hoc"
    assert comp["admission"] == "reconstructed_post_hoc"
    assert comp["strict_pair"] is False
    assert len(comp["rows"]) == 5
    assert comp["row_version_id"].startswith("state_daily_row:2026-12-09@v1#")
    assert "事后重建" in (env.candidate.content or "")
    assert "严格 PIT" not in (env.candidate.content or "")
    # 19:00 同版本可读凭证保留；16:00 严格 PIT 验收结果单独表达
    assert comp["archive_entry_slot"] == "19:00"
    assert comp["archive_admission"]["accepted_slot"] == "19:00"
    assert comp["archive_admission"]["same_row_version"] is True
    assert comp["archive_admission"]["valid"] is True
    assert comp["readability_proof_1900"]["cutoff"] == "19:00"
    assert comp["readability_proof_1900"]["valid"] is True
    assert comp["readability_proof_1900"]["row_version_id"] == comp["row_version_id"]
    assert comp["readability_proof_1900"]["readable_at"] == "2026-12-09T18:30:00.123456+08:00"
    assert comp["strict_pit_1600"]["cutoff"] == "16:00"
    assert comp["strict_pit_1600"]["status"] == "failed"
    assert "archive_slot_is_1900" in comp["strict_pit_1600"]["reasons"]
    assert "readable_credential_after_1600_cutoff" in comp["strict_pit_1600"]["reasons"]

    # 锁分前：可识别来源的对照写在私有区，公开 runs 根不落对照
    assert result["named_comparison_visible"] is False
    assert result["comparison_visibility"] == "private"
    assert result["anonymous_package_ready"] is False
    assert Path(result["comparison_root"]) == private_root / "comparisons"
    assert run_path.is_relative_to(private_root)
    assert not list(runs_root.rglob("*.json"))
    priv_dirs = [
        p for p in private_root.iterdir() if p.is_dir() and (p / "ab_mapping.json").is_file()
    ]
    assert len(priv_dirs) == 1
    assert (priv_dirs[0] / "ab_mapping.json").is_file()
    assert (priv_dirs[0] / "answers.json").is_file()
    assert not list(runs_root.rglob("ab_mapping.json"))
    assert not list(runs_root.rglob("answers.json"))


def test_archive_strict_label_rejected_at_1900_cutoff(tmp_path: Path) -> None:
    """19:00 归档样本不得被显式标成严格 PIT（严格 PIT 必须 16:00 截面）。"""
    m4_root = tmp_path / "m4"
    _make_m4_archive(m4_root)
    manifest_path = next(m4_root.rglob("manifest.json"))
    with pytest.raises(ValueError, match="strict_requires_1600_cutoff"):
        eval_runs.build_market_insight_envelope(manifest_path, sample_kind="strict")


def test_old_manifest_missing_times_reuses_admitted_row_times_for_1900_credential(
    tmp_path: Path,
) -> None:
    """旧 manifest 缺 state/payload computed_at 时，凭证复用正式准入从原始行核定的时间。"""
    m4_root = tmp_path / "m4"
    archive_dir = _make_m4_archive(m4_root)
    manifest_path = archive_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("state_computed_at", None)
    manifest.pop("payload_computed_at", None)
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    env, answers = eval_runs.build_market_insight_envelope(manifest_path)
    comp = env["comparison"]
    assert comp["archive_entry_slot"] == "19:00"
    assert comp["archive_admission"]["valid"] is True
    assert comp["archive_admission"]["state_computed_at"] == "2026-12-09T15:55:00+08:00"
    assert comp["archive_admission"]["payload_computed_at"] == "2026-12-09T15:56:00+08:00"
    assert comp["readability_proof_1900"]["valid"] is True
    assert comp["readability_proof_1900"]["readable_at"] == "2026-12-09T18:30:00.123456+08:00"
    assert comp["strict_pit_1600"]["status"] == "failed"
    assert answers["archive_admission"]["valid"] is True


def test_qualified_manifest_but_tampered_files_are_skipped(tmp_path: Path) -> None:
    m4_root = tmp_path / "m4"
    archive_dir = _make_m4_archive(m4_root)
    state_path = archive_dir / "state_daily.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["traded_count"] = state["traded_count"] + 1
    state_path.write_bytes(_json_bytes(state))

    result = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=tmp_path / "runs",
        private_dir=tmp_path / "private",
        mode="reference",
    )
    assert result["generated"] == []
    assert any("state_file_hash_mismatch" in s["reason"] for s in result["skipped"])


def test_read_after_cutoff_and_version_mismatch_archive_skipped(tmp_path: Path) -> None:
    m4_root = tmp_path / "m4"
    _make_m4_archive(
        m4_root,
        trade_date="2026-12-09",
        read_at="2026-12-09T19:00:00.000001+08:00",
    )
    _make_m4_archive(
        m4_root,
        trade_date="2026-12-08",
        version_mismatch=True,
    )
    result = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=tmp_path / "runs",
        private_dir=tmp_path / "private",
        mode="reference",
    )
    assert result["generated"] == []
    reasons = " ".join(s["reason"] for s in result["skipped"])
    assert "read_after_cutoff" in reasons
    assert "baseline_row_version_mismatch" in reasons


def test_reference_reconstructed_and_explicit_synthetic_markers(tmp_path: Path) -> None:
    # 12-09 开发夹具无凭证 → reconstructed_post_hoc
    res_ref = eval_runs.generate_all(
        m4_archive_root=None,
        runs_root=tmp_path / "runs-ref",
        private_dir=tmp_path / "priv-ref",
        mode="reference",
        reference_fixtures=[DEV],
    )
    assert len(res_ref["generated"]) == 1
    ref_raw = json.loads(Path(res_ref["generated"][0]["path"]).read_text(encoding="utf-8"))
    ref_env = ShadowComparisonEnvelope.model_validate(ref_raw)
    assert ref_env.comparison["sample_kind"] == "reconstructed_post_hoc"
    assert ref_env.comparison["strict_pair"] is False
    assert "事后重建" in (ref_env.candidate.content or "")

    # synthetic 归档 → 即使可走 strict proof 也显式标 synthetic
    m4_root = tmp_path / "m4-syn"
    _make_m4_archive(m4_root, fixture_kind="synthetic")
    manifest_path = next(m4_root.rglob("manifest.json"))
    syn_env, _ = eval_runs.build_market_insight_envelope(manifest_path)
    assert syn_env["comparison"]["sample_kind"] == "synthetic"
    assert syn_env["comparison"]["strict_pair"] is False
    assert "构造样本" in syn_env["candidate"]["content"]


def _run_single_archive_case(tmp_path: Path, case_name: str) -> tuple[Path, Path, dict[str, object]]:
    base = tmp_path / case_name
    m4_root = base / "m4"
    archive_dir = _make_m4_archive(m4_root)
    runs_root = base / "runs"
    private_root = base / "private"
    result = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=runs_root,
        private_dir=private_root,
        mode="reference",
    )
    return archive_dir, runs_root, result


def test_case_file_tamper_is_skipped(tmp_path: Path) -> None:
    _, _, result = _run_single_archive_case(tmp_path, "case-tamper")
    assert len(result["generated"]) == 1  # sanity: untouched archive would generate

    # 重新构造并篡改 case.json 内容（不更新 manifest aux_sha256）
    base = tmp_path / "case-tamper-bad"
    m4_root = base / "m4"
    archive_dir = _make_m4_archive(m4_root)
    case_path = archive_dir / "case.json"
    case = json.loads(case_path.read_text(encoding="utf-8"))
    case["baseline"] = "被篡改的基线"
    case_path.write_text(json.dumps(case, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    res = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=base / "runs",
        private_dir=base / "private",
        mode="reference",
    )
    assert res["generated"] == []
    assert any("case_file_hash_mismatch" in s["reason"] for s in res["skipped"])
    assert not list((base / "runs").rglob("world_market_insight*.json"))


def test_slot_file_tamper_is_skipped(tmp_path: Path) -> None:
    base = tmp_path / "slot-tamper"
    m4_root = base / "m4"
    archive_dir = _make_m4_archive(m4_root)
    slot_path = archive_dir / "slot.json"
    slot = json.loads(slot_path.read_text(encoding="utf-8"))
    slot["data_cutoff"] = "2026-12-09T16:00:00+08:00"
    slot_path.write_text(json.dumps(slot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    res = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=base / "runs",
        private_dir=base / "private",
        mode="reference",
    )
    assert res["generated"] == []
    assert any("slot_file_hash_mismatch" in s["reason"] for s in res["skipped"])


@pytest.mark.parametrize(
    ("filename", "expected_reason"),
    [
        ("case.json", "case_file_missing"),
        ("slot.json", "slot_file_missing"),
    ],
)
def test_missing_aux_file_is_skipped_without_rebuild(
    tmp_path: Path, filename: str, expected_reason: str
) -> None:
    base = tmp_path / f"missing-{filename}"
    m4_root = base / "m4"
    archive_dir = _make_m4_archive(m4_root)
    (archive_dir / filename).unlink()
    res = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=base / "runs",
        private_dir=base / "private",
        mode="reference",
    )
    assert res["generated"] == []
    assert any(expected_reason in s["reason"] for s in res["skipped"])
    # 不允许自动重建缺失的辅助文件
    assert not (archive_dir / filename).exists()
    assert not list((base / "runs").rglob("*.json"))


def test_missing_aux_sha256_entry_is_skipped(tmp_path: Path) -> None:
    base = tmp_path / "aux-hash-missing"
    m4_root = base / "m4"
    archive_dir = _make_m4_archive(m4_root)
    manifest_path = archive_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["aux_sha256"].pop("case.json")
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    res = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=base / "runs",
        private_dir=base / "private",
        mode="reference",
    )
    assert res["generated"] == []
    assert any("case_file_hash_missing" in s["reason"] for s in res["skipped"])

    # 整个 aux_sha256 缺失同样拒绝
    base2 = tmp_path / "aux-map-missing"
    m4_root2 = base2 / "m4"
    archive_dir2 = _make_m4_archive(m4_root2)
    manifest_path2 = archive_dir2 / "manifest.json"
    manifest2 = json.loads(manifest_path2.read_text(encoding="utf-8"))
    manifest2.pop("aux_sha256", None)
    manifest_path2.write_text(
        json.dumps(manifest2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    res2 = eval_runs.generate_all(
        m4_archive_root=m4_root2,
        runs_root=base2 / "runs",
        private_dir=base2 / "private",
        mode="reference",
    )
    assert res2["generated"] == []
    assert any("case_file_hash_missing" in s["reason"] for s in res2["skipped"])


def test_formal_mode_requires_external_private_dir(tmp_path: Path) -> None:
    m4_root = tmp_path / "m4"
    _make_m4_archive(m4_root)
    with pytest.raises(ValueError, match="private-dir"):
        eval_runs.generate_all(
            m4_archive_root=m4_root,
            runs_root=tmp_path / "runs",
            private_dir=None,
            mode="formal",
        )
    with pytest.raises(ValueError, match="docs"):
        eval_runs.generate_all(
            m4_archive_root=m4_root,
            runs_root=tmp_path / "runs",
            private_dir=eval_runs.REPO_DOCS / "planning" / ".m4-private",
            mode="formal",
        )
    result = eval_runs.generate_all(
        m4_archive_root=m4_root,
        runs_root=tmp_path / "runs-ok",
        private_dir=tmp_path / "outside-private",
        mode="formal",
    )
    assert result["public_leaks"] == []
    assert len(result["generated"]) == 1
    # 私有映射/答案落外部 private dir，而非 runs/docs
    assert list((tmp_path / "outside-private").rglob("ab_mapping.json"))
    assert list((tmp_path / "outside-private").rglob("answers.json"))
    assert not list((tmp_path / "runs-ok").rglob("ab_mapping.json"))


# ---------------- rhythm morning 只消费 M3 冻结输入 ----------------


def _morning_ctx(target: str, anchor: str) -> dict[str, object]:
    case = {
        "case_id": f"case_{anchor.replace('-', '')}_rhythm_master_market_ALL_1d",
        "profile": "rhythm_master",
        "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
        "anchor_date": anchor,
        "horizon": "1d",
        "baseline": "前一交易日收盘",
        "trigger": "scheduled_review",
        "created_at": f"{anchor}T18:30:00+08:00",
    }
    slot = {
        "case_id": case["case_id"],
        "slot": "morning",
        "run_date": target,
        "target_date": target,
        "as_of": f"{target}T09:05:00+08:00",
        "started_at": f"{target}T09:05:30+08:00",
        "backfilled": True,
        "data_cutoff": f"{target}T09:05:00+08:00",
        "purpose": "explain_market_window",
        "market_window_end": f"{target}T09:30:00+08:00",
        "expected_judgment_refs": [],
        "available_judgments": [],
        "judgment_reads": [],
        "rerun_count": 0,
    }
    return {"case": case, "slot": slot}


def _strict_synthetic_snapshot_20260831() -> dict[str, object]:
    row = copy.deepcopy(json.loads((DEV / "state_daily.json").read_text(encoding="utf-8")))
    row.update(trade_date="2026-08-28", computed_at="2026-08-28T15:55:00+08:00")
    row.pop("observation_date", None)
    facts = StateFacts.from_payload(row)
    assert facts is not None
    proof = ReadabilityProof(
        row_version_id=row_version(facts),
        readable_at=datetime.fromisoformat("2026-08-28T15:58:00+08:00"),
        source="synthetic-archive",
    )
    case = CaseEnvelope.model_validate(
        {
            "case_id": "case_20260828_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": "2026-08-28",
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": "2026-08-28T16:00:00+08:00",
        }
    )
    slot = SlotEnvelope.model_validate(
        {
            "case_id": case.case_id,
            "slot": "daily_chain",
            "run_date": "2026-08-28",
            "target_date": "2026-08-31",
            "as_of": "2026-08-28T16:00:30+08:00",
            "started_at": "2026-08-28T16:01:00+08:00",
            "backfilled": True,
            "data_cutoff": "2026-08-28T16:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": "2026-08-28T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )
    run = run_shadow(
        row,
        case=case,
        slot=slot,
        exported_at=datetime.fromisoformat("2026-12-10T16:47:00+08:00"),
        readability_proof=proof,
        fixture_kind="synthetic",
    )
    assert run.mode == "strict"
    return json.loads(json.dumps(run.replay.snapshot.model_dump(mode="json")))


def _reconstructed_snapshot_20261209() -> dict[str, object]:
    state = json.loads((DEV / "state_daily.json").read_text(encoding="utf-8"))
    case = CaseEnvelope.model_validate(
        json.loads((DEV / "case.json").read_text(encoding="utf-8"))
    )
    slot = SlotEnvelope.model_validate(
        json.loads((DEV / "slot.json").read_text(encoding="utf-8"))
    )
    meta = json.loads((DEV / "fixture_meta.json").read_text(encoding="utf-8"))
    run = run_shadow(
        state,
        case=case,
        slot=slot,
        exported_at=datetime.fromisoformat(meta["exported_at"]),
    )
    assert run.mode == "reconstructed_post_hoc"
    return json.loads(json.dumps(run.replay.snapshot.model_dump(mode="json")))


def _setup_rhythm_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aistock_agent.agents.workers import rhythm_master as worker_mod

    senti = tmp_path / "sentiment"
    senti.mkdir(parents=True, exist_ok=True)
    (senti / "2026-08-28.json").write_text(
        json.dumps(
            {
                "date": "2026-08-28",
                "score": 40.0,
                "level": "低迷",
                "ice": {"is_ice": False, "consecutive_ice_days": 0},
                "cycle_phase": "warm_up",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (senti / "2026-12-09.json").write_text(
        json.dumps(
            {
                "date": "2026-12-09",
                "score": 45.0,
                "level": "低迷",
                "ice": {"is_ice": False, "consecutive_ice_days": 0},
                "cycle_phase": "warm_up",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(worker_mod, "sentiment_archive_dir", senti)
    monkeypatch.setattr(
        worker_mod.intraday_archive, "archive_dir", Path("__no_intraday_archive__")
    )


def test_rhythm_rejects_m4_state_or_archive_without_m3_fields(tmp_path: Path) -> None:
    bad = tmp_path / "state_only.json"
    bad.write_text(
        json.dumps({"trade_date": "2026-12-09", "traded_count": 5000}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="rhythm_source_missing_fields"):
        eval_runs.build_rhythm_morning_envelope(bad)

    result = eval_runs.generate_all(
        m4_archive_root=None,
        runs_root=tmp_path / "runs",
        private_dir=tmp_path / "priv",
        rhythm_sources=[bad],
    )
    assert result["generated"] == []
    assert any("rhythm_source_missing_fields" in s["reason"] for s in result["skipped"])


def test_rhythm_morning_from_m3_frozen_fixture_attaches_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_rhythm_env(tmp_path, monkeypatch)
    source = tmp_path / "m3_frozen.json"
    source.write_text(
        json.dumps(
            {
                "profile": "rhythm_master",
                "target_date": "2026-08-31",
                "rhythm_responses": {},
                "judgment_context": _morning_ctx(target="2026-08-31", anchor="2026-08-28"),
                "judgment_snapshot": _strict_synthetic_snapshot_20260831(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    envelope, answers = eval_runs.build_rhythm_morning_envelope(source)
    env = ShadowComparisonEnvelope.model_validate(envelope)
    assert env.feature_id == "world_rhythm_morning"
    assert env.slot == "pre"
    assert env.report_date == "2026-08-31"
    comp = env.comparison or {}
    assert comp["sample_kind"] == "synthetic"
    assert comp["reference_status"]["status"] == "attached"
    assert isinstance(comp["explanation_ref"], dict)
    assert comp["explanation_ref"]["schema"] == "rhythm.explanation_ref.v1"
    assert comp["explanation_ref"]["row_version"].startswith("state_daily_row:2026-08-28@v1#")
    assert comp["position_index_equal"] is True
    assert comp["position_text_equal"] is True
    assert comp["position_ledger_equal"] is True
    assert "解释性引用" in (env.candidate.content or "")
    assert "引用：无" in (env.baseline.content or "")
    assert answers["reference_status"]["status"] == "attached"

    result = eval_runs.generate_all(
        m4_archive_root=None,
        runs_root=tmp_path / "runs",
        private_dir=tmp_path / "priv",
        rhythm_sources=[source],
    )
    assert len(result["generated"]) == 1
    assert result["generated"][0]["profile"] == "world_rhythm_morning"
    assert result["public_leaks"] == []
    assert list((tmp_path / "priv").rglob("answers.json"))


def test_rhythm_morning_reconstructed_snapshot_shows_skipped_and_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_rhythm_env(tmp_path, monkeypatch)
    source = tmp_path / "m3_frozen_recon.json"
    source.write_text(
        json.dumps(
            {
                "profile": "rhythm_master",
                "target_date": "2026-12-10",
                "rhythm_responses": {},
                "judgment_context": _morning_ctx(target="2026-12-10", anchor="2026-12-09"),
                "judgment_snapshot": _reconstructed_snapshot_20261209(),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    envelope, _ = eval_runs.build_rhythm_morning_envelope(source)
    env = ShadowComparisonEnvelope.model_validate(envelope)
    comp = env.comparison or {}
    assert comp["sample_kind"] == "reconstructed_post_hoc"
    assert comp["explanation_ref"] is None
    assert comp["reference_status"]["status"] == "skipped"
    assert comp["reference_status"]["reason"] == "not_admitted"
    assert comp["gaps"], "事后重建必须显示引用缺口"
    assert any("not_admitted" in g or "严格准入" in g for g in comp["gaps"])
    assert "事后重建" in (env.candidate.content or "")


# ---------------- 公开产物泄漏检查 ----------------


def test_public_leak_check_detects_planted_leak_and_clean_generated(
    tmp_path: Path,
) -> None:
    private_root = tmp_path / "private"
    sample_dir = private_root / "x"
    sample_dir.mkdir(parents=True, exist_ok=True)
    answers = {"sample_kind": "strict", "private_marker": "SENTINEL_PRIVATE_ABC"}
    (sample_dir / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
    (sample_dir / "ab_mapping.json").write_text(
        json.dumps({"order": ["v1_shadow", "baseline"], "source_by_side": {"A": "v1_shadow"}}),
        encoding="utf-8",
    )

    html = tmp_path / "public.html"
    html.write_text("<div>clean output</div>", encoding="utf-8")
    runs = tmp_path / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "clean.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
    workbench = tmp_path / "workbench.html"
    workbench.write_text("<div>工作台</div>", encoding="utf-8")

    assert (
        check_public_leaks(
            html_path=html,
            runs_dir=runs,
            workbench_path=workbench,
            private_dirs=[private_root],
        )
        == []
    )

    # 植入泄漏：HTML 含 v1_shadow、RunArchive 含私有 marker、工作台含 ab_mapping
    html.write_text("<div>v1_shadow</div>", encoding="utf-8")
    (runs / "leak.json").write_text(
        json.dumps({"note": "SENTINEL_PRIVATE_ABC"}), encoding="utf-8"
    )
    workbench.write_text("<div>ab_mapping</div>", encoding="utf-8")
    hits = check_public_leaks(
        html_path=html,
        runs_dir=runs,
        workbench_path=workbench,
        private_dirs=[private_root],
    )
    joined = "\n".join(hits)
    assert "v1_shadow" in joined
    assert "SENTINEL_PRIVATE_ABC" in joined
    assert "ab_mapping" in joined
    assert any("public.html" in h for h in hits)
    assert any("leak.json" in h for h in hits)
    assert any("workbench.html" in h for h in hits)
