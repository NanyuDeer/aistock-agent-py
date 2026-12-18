"""V1-M4 formal 直接消费 app-api 自动归档：共享准入、四份哈希、manifest 最后发布、每日首对。"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from aistock_agent.common.m4_eval import compute_m4_stats, scan_formal_packages
from aistock_agent.domain.top_level.market_insight_shadow import StateFacts, row_version
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import v1_m4_review_package as pkg  # noqa: E402

DEV = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"


def _json_bytes(obj: object) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _make_archive(
    root: Path,
    *,
    trade_date: str = "2026-12-15",
    state_computed_at: str = "2026-12-15T18:24:46.600990+08:00",
    payload_computed_at: str = "2026-12-15T18:25:19.235463+08:00",
    read_at: str = "2026-12-15T18:30:12.123456+08:00",
) -> Path:
    state = json.loads((DEV / "state_daily.json").read_text(encoding="utf-8"))
    state["trade_date"] = trade_date
    state["computed_at"] = state_computed_at
    state.pop("observation_date", None)
    facts = StateFacts.from_payload(state)
    assert facts is not None
    state_rv = row_version(facts)

    payload = json.loads((DEV / "market_insight_daily.json").read_text(encoding="utf-8"))
    payload["date"] = trade_date
    payload["snapshot_id"] = f"state_daily:{trade_date}@v1"
    payload.setdefault("provenance", {}).setdefault("state", {})["row_version_id"] = state_rv
    payload["provenance"]["state"]["computed_at"] = state_computed_at
    insight_row = {
        "trade_date": trade_date,
        "payload": payload,
        "spec_version": "v1",
        "computed_at": payload_computed_at,
    }
    day = date.fromisoformat(trade_date)
    case = CaseEnvelope.model_validate(
        {
            "case_id": f"case_{day:%Y%m%d}_market_insight_market_ALL_1d",
            "profile": "market_insight",
            "subject": {"type": "market", "code": "ALL", "name": "A股市场"},
            "anchor_date": trade_date,
            "horizon": "1d",
            "baseline": "前一交易日收盘与近20日状态",
            "trigger": "scheduled_review",
            "created_at": f"{trade_date}T19:00:00+08:00",
        }
    )
    next_day = (day + timedelta(days=1)).isoformat()
    slot = SlotEnvelope.model_validate(
        {
            "case_id": case.case_id,
            "slot": "daily_chain",
            "run_date": trade_date,
            "target_date": next_day,
            "as_of": f"{trade_date}T19:00:00+08:00",
            "started_at": f"{trade_date}T19:00:30+08:00",
            "backfilled": True,
            "data_cutoff": f"{trade_date}T19:00:00+08:00",
            "purpose": "explain_market_window",
            "market_window_end": f"{trade_date}T15:00:00+08:00",
            "expected_judgment_refs": [],
            "available_judgments": [],
            "judgment_reads": [],
            "rerun_count": 0,
        }
    )
    case_obj = case.model_dump(mode="json")
    slot_obj = slot.model_dump(mode="json")
    files = {
        "state_daily.json": _json_bytes(state),
        "market_insight_daily.json": _json_bytes(insight_row),
        "case.json": _json_bytes(case_obj),
        "slot.json": _json_bytes(slot_obj),
    }
    manifest = {
        "schema_version": "m4.archive.manifest.v1",
        "trade_date": trade_date,
        "fixture_kind": "real",
        "source": "test-app-api-archive",
        "nominal_cutoff": "19:00",
        "state_row_version": state_rv,
        "payload_row_version": state_rv,
        "state_computed_at": state_computed_at,
        "payload_computed_at": payload_computed_at,
        "read_at": read_at,
        "write_succeeded_at": payload_computed_at,
        "files": list(files),
        "sha256": {
            "state_daily.json": hashlib.sha256(files["state_daily.json"]).hexdigest(),
            "market_insight_daily.json": hashlib.sha256(
                files["market_insight_daily.json"]
            ).hexdigest(),
        },
        "aux_sha256": {
            "case.json": hashlib.sha256(files["case.json"]).hexdigest(),
            "slot.json": hashlib.sha256(files["slot.json"]).hexdigest(),
        },
        "capture_status": "captured",
        "admission_status": "qualified",
        "failure_reason": None,
        "reasons": [],
    }
    # 测试路径取短哈希，避免 Windows 临时目录 + 编码版本身份超长；准入不依赖目录名
    archive_dir = (
        root
        / trade_date
        / hashlib.sha1(state_rv.encode()).hexdigest()[:12]
        / hashlib.sha1(payload_computed_at.encode()).hexdigest()[:12]
    )
    archive_dir.mkdir(parents=True, exist_ok=True)
    for name, data in {**files, "manifest.json": _json_bytes(manifest)}.items():
        (archive_dir / name).write_bytes(data)
    return archive_dir


def test_formal_consumes_archive_with_shared_admission(tmp_path: Path) -> None:
    archive_dir = _make_archive(tmp_path / "archive")
    out = tmp_path / "formal" / "2026-12-15"
    private = tmp_path / "private"
    result = pkg.build_from_archive(
        archive_dir,
        out,
        "盲测",
        private,
        mode="formal",
    )
    assert result["mode"] == "strict"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["packaging"] == {"mode": "formal", "status": "succeeded"}
    assert manifest["state_row_version"].startswith("state_daily_row:2026-12-15@v1#")
    assert manifest["read_at"] == "2026-12-15T18:30:12.123456+08:00"
    assert set(manifest["files"]) == {
        "state_daily.json",
        "market_insight_daily.json",
        "case.json",
        "slot.json",
    }
    for name in ("ab_package.md", "facts_card.md", "scoring.md", "manifest.json"):
        assert (out / name).is_file()
    assert (private / "ab_mapping.json").is_file()
    assert (private / "answers.json").is_file()
    assert not list(out.rglob("ab_mapping.json"))
    assert pkg.check_leaks(out) == []


def test_anonymous_scoring_table_missing_answers_and_q34_judgments_private(tmp_path: Path) -> None:
    archive_dir = _make_archive(tmp_path / "archive")
    out = tmp_path / "formal" / "2026-12-15"
    private = tmp_path / "private"
    result = pkg.build_from_archive(archive_dir, out, "盲测", private, mode="formal")
    assert result["mode"] == "strict"

    scoring = (out / "scoring.md").read_text(encoding="utf-8")
    # 按问项生成五行匿名评分表
    for q in (
        "Q1 世界发生什么",
        "Q2 如何传导",
        "Q3 预期差",
        "Q4 价格反应 / 隐含条件",
        "Q5 局面是否破",
    ):
        assert q in scoring
    # 缺答统一标「未覆盖」
    assert "未覆盖" in scoring
    lines = [line for line in scoring.splitlines() if line.startswith("| Q")]
    assert len(lines) == 5
    assert any("未覆盖" in line for line in lines)
    # Q3/Q4 预填判定只在私有答案里，公开评分表不得出现门禁/预填状态
    q3_line = next(line for line in lines if line.startswith("| Q3"))
    q4_line = next(line for line in lines if line.startswith("| Q4"))
    for line in (q3_line, q4_line):
        cells = [c.strip() for c in line.strip("|").split("|")]
        assert cells[3:8] == ["待评", "待评", "待评", "待评", "待评"]
    public_text = scoring + (out / "ab_package.md").read_text(encoding="utf-8") + (
        out / "facts_card.md"
    ).read_text(encoding="utf-8")
    assert "G-Q3" not in public_text and "G-Q4" not in public_text
    assert "prefilled_judgments" not in public_text
    assert pkg.check_leaks(out) == []

    answers = json.loads((private / "answers.json").read_text(encoding="utf-8"))
    assert "G-Q3" in answers["gates"] and "G-Q4" in answers["gates"]
    prefilled = answers["prefilled_judgments"]
    assert prefilled["G-Q3"] == "insufficient"
    for key in ("priced_in", "not_priced_in", "repricing_trigger"):
        assert prefilled["G-Q4"][key] in {"hypothesis", "confirmed", "insufficient"}
    assert len(prefilled["rows"]) == 5
    assert any(row["question"].startswith("Q3") for row in prefilled["rows"])
    assert any(row["question"].startswith("Q4") for row in prefilled["rows"])


def test_formal_archive_rejects_aux_tamper_and_missing(tmp_path: Path) -> None:
    archive_dir = _make_archive(tmp_path / "archive")
    case_path = archive_dir / "case.json"
    original_case = case_path.read_bytes()
    case = json.loads(original_case.decode("utf-8"))
    case["baseline"] = "被篡改的基线"
    case_path.write_bytes(_json_bytes(case))
    with pytest.raises(SystemExit) as exc:
        pkg.build_from_archive(archive_dir, tmp_path / "out1", "盲测", tmp_path / "priv1")
    assert "case_file_hash_mismatch" in str(exc.value)
    assert not (tmp_path / "out1" / "manifest.json").exists()

    case_path.write_bytes(original_case)
    slot_path = archive_dir / "slot.json"
    original_slot = slot_path.read_bytes()
    slot_path.write_bytes(original_slot + b" ")
    with pytest.raises(SystemExit) as exc2:
        pkg.build_from_archive(archive_dir, tmp_path / "out2", "盲测", tmp_path / "priv2")
    assert "slot_file_hash_mismatch" in str(exc2.value)
    assert not (tmp_path / "out2" / "manifest.json").exists()

    slot_path.write_bytes(original_slot)
    case_path.unlink()
    with pytest.raises(SystemExit) as exc3:
        pkg.build_from_archive(archive_dir, tmp_path / "out3", "盲测", tmp_path / "priv3")
    assert "case_file_missing" in str(exc3.value)
    assert not case_path.exists(), "不得自动重建缺失的 case.json"


def test_formal_archive_rejects_version_and_cutoff(tmp_path: Path) -> None:
    archive_dir = _make_archive(
        tmp_path / "archive-late",
        read_at="2026-12-15T19:00:00.000001+08:00",
    )
    with pytest.raises(SystemExit) as exc:
        pkg.build_from_archive(archive_dir, tmp_path / "out-late", "盲测", tmp_path / "priv-late")
    assert "read_after_cutoff" in str(exc.value)
    assert not (tmp_path / "out-late" / "manifest.json").exists()

    archive_dir2 = _make_archive(tmp_path / "archive-ok")
    payload_path = archive_dir2 / "market_insight_daily.json"
    row = json.loads(payload_path.read_text(encoding="utf-8"))
    row["payload"]["provenance"]["state"]["row_version_id"] = (
        "state_daily_row:2026-12-15@v1#2026-12-15T18:24:40+08:00"
    )
    payload_path.write_bytes(_json_bytes(row))
    manifest_path = archive_dir2 / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sha256"]["market_insight_daily.json"] = hashlib.sha256(
        payload_path.read_bytes()
    ).hexdigest()
    manifest["payload_row_version"] = row["payload"]["provenance"]["state"]["row_version_id"]
    manifest_path.write_bytes(_json_bytes(manifest))
    with pytest.raises(SystemExit) as exc2:
        pkg.build_from_archive(
            archive_dir2, tmp_path / "out-mismatch", "盲测", tmp_path / "priv-mismatch"
        )
    assert "baseline_row_version_mismatch" in str(exc2.value)


def test_manifest_published_last_and_mid_package_failure_not_counted(tmp_path: Path) -> None:
    archive_dir = _make_archive(tmp_path / "archive")
    out = tmp_path / "formal" / "2026-12-15"
    private = tmp_path / "private"
    # 制造中途打包失败：scoring.md 位置被目录占用（manifest 尚未写）
    out.mkdir(parents=True, exist_ok=True)
    (out / "scoring.md").mkdir()
    with pytest.raises(OSError):
        pkg.build_from_archive(archive_dir, out, "盲测", private)
    assert not (out / "manifest.json").exists(), "中途失败不得发布 succeeded manifest"
    packages = scan_formal_packages([tmp_path / "formal"])
    assert compute_m4_stats([], packages)["formal_count"] == 0

    (out / "scoring.md").rmdir()
    result = pkg.build_from_archive(archive_dir, out, "盲测", private)
    assert result["mode"] == "strict"
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["packaging"]["status"] == "succeeded"
    packages2 = scan_formal_packages([tmp_path / "formal"])
    assert compute_m4_stats([], packages2)["formal_count"] == 1


def test_consume_archive_root_freezes_first_qualified_per_day(tmp_path: Path) -> None:
    archive_root = tmp_path / "archive"
    # 同日两个合格版本：18:30 读到的 v1 必须优先冻结，v2 跳过
    _make_archive(
        archive_root,
        state_computed_at="2026-12-15T18:24:46.600990+08:00",
        payload_computed_at="2026-12-15T18:25:19.235463+08:00",
        read_at="2026-12-15T18:30:12.123456+08:00",
    )
    _make_archive(
        archive_root,
        state_computed_at="2026-12-15T18:40:46.600990+08:00",
        payload_computed_at="2026-12-15T18:41:19.235463+08:00",
        read_at="2026-12-15T18:45:12.123456+08:00",
    )
    # 跨 19:00 的次日样本：不可冻结
    _make_archive(
        archive_root,
        trade_date="2026-12-16",
        state_computed_at="2026-12-16T18:24:46.600990+08:00",
        payload_computed_at="2026-12-16T18:25:19.235463+08:00",
        read_at="2026-12-16T19:00:00.000001+08:00",
    )
    formal_root = tmp_path / "formal"
    private = tmp_path / "private"

    summary = pkg.consume_m4_archive_root(archive_root, formal_root, private, label="盲测")
    assert [item["trade_date"] for item in summary["frozen"]] == ["2026-12-15"]
    frozen = summary["frozen"][0]
    assert frozen["payload_computed_at"] == "2026-12-15T18:25:19.235463+08:00"
    assert frozen["run_mode"] == "strict"
    skipped_reasons = " ".join(str(s.get("reason")) for s in summary["skipped"])
    assert "not_first_qualified_of_day" in skipped_reasons
    assert "read_after_cutoff" in skipped_reasons
    assert "no_qualified_sample" in skipped_reasons
    # 正式目录只有 12-15；manifest 在最后
    manifests = list(formal_root.rglob("manifest.json"))
    assert len(manifests) == 1
    assert manifests[0].parent.name == "2026-12-15"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["packaging"] == {"mode": "formal", "status": "succeeded"}
    assert (manifest["label"]) == "盲测"

    # 第二次消费：已冻结交易日不重复冻结/不覆盖
    first_manifest_bytes = manifests[0].read_bytes()
    summary2 = pkg.consume_m4_archive_root(archive_root, formal_root, private, label="盲测")
    assert summary2["frozen"] == []
    assert any(s.get("reason") == "already_frozen" for s in summary2["skipped"])
    assert manifests[0].read_bytes() == first_manifest_bytes
    packages = scan_formal_packages([formal_root])
    stats = compute_m4_stats([], packages)
    assert stats["formal_count"] == 1
    assert stats["formal_package_count"] == 1
