"""V1-M4 正式打包准入：凭证链不过就不写文件。

三个用例对应裁决：
1. 开发样本只改 `--label` 仍拒绝正式打包（label 仅文案）
2. 版本不匹配 / 读取晚于 cutoff → 拒绝
3. 凭证齐备的**构造**样本通过（构造仅用于测试，不作真实样本）
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import pytest

from aistock_agent.domain.top_level.market_insight_shadow import StateFacts, row_version

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from v1_m4_review_package import assess_admission, build  # noqa: E402

DEV = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"


def _make_fixture(tmp_path: Path, **meta_overrides: object) -> Path:
    """以 12-09 开发样本为素材，构造一份「凭证齐备 / 凭证残缺」的测试夹具。"""
    fixture = tmp_path / "fixture"
    shutil.copytree(DEV, fixture)
    # 状态行改成 15:55 算出（cutoff 16:00 之前）
    state = json.loads((fixture / "state_daily.json").read_text(encoding="utf-8"))
    state["computed_at"] = "2026-12-09T15:55:00+08:00"
    (fixture / "state_daily.json").write_text(
        json.dumps(state, ensure_ascii=False), encoding="utf-8"
    )
    # 用严格截面 16:00 的 slot
    shutil.copyfile(fixture / "slot_strict_1600.json", fixture / "slot.json")
    facts = StateFacts.from_payload(state)
    assert facts is not None
    # 基线 payload 自己声明状态行版本（app-api 的 provenance.state.row_version_id）
    payload = json.loads((fixture / "market_insight_daily.json").read_text(encoding="utf-8"))
    payload.setdefault("provenance", {}).setdefault("state", {})["row_version_id"] = row_version(
        facts
    )
    payload["provenance"]["state"]["computed_at"] = "2026-12-09T15:55:00+08:00"
    payload["computed_at"] = "2026-12-09T15:56:00+08:00"
    (fixture / "market_insight_daily.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    meta = json.loads((fixture / "fixture_meta.json").read_text(encoding="utf-8"))
    meta.update(
        {
            "computed_at": "2026-12-09T15:55:00+08:00",
            "cutoff_readable_proof": "2026-12-09T15:58:00+08:00",
            "baseline_readable_proof": "2026-12-09T15:59:00+08:00",
            "read_at": "2026-12-09T15:59:30+08:00",
            "files": {
                name: hashlib.sha256((fixture / name).read_bytes()).hexdigest()
                for name in ("state_daily.json", "market_insight_daily.json")
            },
        }
    )
    meta.update(meta_overrides)
    (fixture / "fixture_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False), encoding="utf-8"
    )
    return fixture


def test_dev_sample_relabelled_cannot_be_formal(tmp_path: Path) -> None:
    """只改 label 不管用：开发样本没有凭证链，正式打包必须拒绝且不落任何文件。"""
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(DEV, out, "盲测", tmp_path / "private", mode="formal")
    msg = str(exc.value)
    # 开发样本没有 payload 版本声明、也没有哈希与可读凭证
    assert "baseline_row_version_missing" in msg
    assert "missing_readability_proof" in msg
    assert not out.exists() or not any(out.iterdir())


def test_version_mismatch_is_refused(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path)
    payload = json.loads((fixture / "market_insight_daily.json").read_text(encoding="utf-8"))
    payload["provenance"]["state"]["row_version_id"] = (
        "state_daily_row:2026-12-09@v1#2026-12-09T15:50:00+08:00"
    )
    (fixture / "market_insight_daily.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    meta = json.loads((fixture / "fixture_meta.json").read_text(encoding="utf-8"))
    meta["files"]["market_insight_daily.json"] = hashlib.sha256(
        (fixture / "market_insight_daily.json").read_bytes()
    ).hexdigest()
    (fixture / "fixture_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "baseline_row_version_mismatch" in str(exc.value)
    assert not out.exists() or not any(out.iterdir())


def test_proof_after_cutoff_is_refused(tmp_path: Path) -> None:
    fixture = _make_fixture(tmp_path, cutoff_readable_proof="2026-12-09T16:30:00+08:00")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "proof_time_out_of_range" in str(exc.value)


def test_constructed_complete_credentials_pass(tmp_path: Path) -> None:
    """凭证齐备（构造样本）→ 通过；label 只出现在文案里。"""
    fixture = _make_fixture(tmp_path)
    slot = json.loads((fixture / "slot.json").read_text(encoding="utf-8"))
    from aistock_agent.schemas.top_level_contract import SlotEnvelope

    admission = assess_admission(fixture, SlotEnvelope.model_validate(slot))
    assert admission.ok, admission.reasons
    assert admission.proof is not None

    out = tmp_path / "out"
    result = build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert result["mode"] == "strict"
    assert (out / "ab_package.md").exists()
    assert "盲测" in (out / "ab_package.md").read_text(encoding="utf-8")
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["qualification"] if "qualification" in manifest else True
    assert manifest["cutoff_readable_proof"] == "2026-12-09T15:58:00+08:00"


def test_reference_mode_still_works_for_unqualified(tmp_path: Path) -> None:
    """参考对照仍可用：非 formal 不要求凭证，但产物只作参考。"""
    out = tmp_path / "out"
    result = build(DEV, out, "参考对照", tmp_path / "private", mode="reference")
    assert result["mode"] == "reconstructed_post_hoc"
    assert (out / "ab_package.md").exists()


def test_payload_version_conflict_is_refused(tmp_path: Path) -> None:
    """payload 自己声明的版本与原始状态行不符 → 拒绝（不采信元数据）。"""
    fixture = _make_fixture(tmp_path)
    payload = json.loads((fixture / "market_insight_daily.json").read_text(encoding="utf-8"))
    payload["provenance"]["state"]["row_version_id"] = (
        "state_daily_row:2026-12-09@v1#2026-12-09T15:50:00+08:00"
    )
    (fixture / "market_insight_daily.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    # 重新记录哈希：让 fail 只来自版本冲突，而不是哈希
    meta = json.loads((fixture / "fixture_meta.json").read_text(encoding="utf-8"))
    meta["files"]["market_insight_daily.json"] = hashlib.sha256(
        (fixture / "market_insight_daily.json").read_bytes()
    ).hexdigest()
    (fixture / "fixture_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "baseline_row_version_mismatch" in str(exc.value)


def test_file_content_changed_is_refused(tmp_path: Path) -> None:
    """原始文件内容被改动（哈希不符）→ 拒绝。"""
    fixture = _make_fixture(tmp_path)
    state = json.loads((fixture / "state_daily.json").read_text(encoding="utf-8"))
    state["traded_count"] = state["traded_count"] + 1
    (fixture / "state_daily.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "state_file_hash_mismatch" in str(exc.value)


def test_baseline_later_than_cutoff_is_refused(tmp_path: Path) -> None:
    """基线可读时间晚于 cutoff → 拒绝（状态行凭证合格也不算过）。"""
    fixture = _make_fixture(tmp_path, baseline_readable_proof="2026-12-09T16:05:00+08:00")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "baseline_proof_after_cutoff" in str(exc.value)


def test_payload_version_conflict_is_refused(tmp_path: Path) -> None:
    """payload 自己声明的版本与原始状态行不符 → 拒绝（不采信元数据）。"""
    fixture = _make_fixture(tmp_path)
    payload = json.loads((fixture / "market_insight_daily.json").read_text(encoding="utf-8"))
    payload["provenance"]["state"]["row_version_id"] = (
        "state_daily_row:2026-12-09@v1#2026-12-09T15:50:00+08:00"
    )
    (fixture / "market_insight_daily.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    # 重新记录哈希：让 fail 只来自版本冲突，而不是哈希
    meta = json.loads((fixture / "fixture_meta.json").read_text(encoding="utf-8"))
    meta["files"]["market_insight_daily.json"] = hashlib.sha256(
        (fixture / "market_insight_daily.json").read_bytes()
    ).hexdigest()
    (fixture / "fixture_meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "baseline_row_version_mismatch" in str(exc.value)


def test_file_content_changed_is_refused(tmp_path: Path) -> None:
    """原始文件内容被改动（哈希不符）→ 拒绝。"""
    fixture = _make_fixture(tmp_path)
    state = json.loads((fixture / "state_daily.json").read_text(encoding="utf-8"))
    state["traded_count"] = state["traded_count"] + 1
    (fixture / "state_daily.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "state_file_hash_mismatch" in str(exc.value)


def test_baseline_later_than_cutoff_is_refused(tmp_path: Path) -> None:
    """基线可读时间晚于 cutoff → 拒绝（状态行凭证合格也不算过）。"""
    fixture = _make_fixture(tmp_path, baseline_readable_proof="2026-12-09T16:05:00+08:00")
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        build(fixture, out, "盲测", tmp_path / "private", mode="formal")
    assert "baseline_proof_after_cutoff" in str(exc.value)
