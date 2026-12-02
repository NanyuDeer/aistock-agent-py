"""T01：D2 标准答案人工签核（GT signoff）。

规范 §9.1/§18.1：D2 的 GT 必须人工签核，机器猜的/低置信 GT 不得用于放行。
"""

import json
from pathlib import Path

from aistock_agent.iterate.gt_signoff import (
    d2_ground_truth_blockers,
    is_signed_off,
    sign_ground_truth,
    validate_signoff,
)


def _gt(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "gt_id": "gt_case_a",
        "case_id": "case_a",
        "gt_version": 2,
        "confidence": "high",
        "attribution": {"direction": "bullish"},
        "signoff": {
            "reviewer": "尹辰",
            "reviewed_at": "2026-12-02T18:00:00+08:00",
            "decision": "approved",
        },
    }
    payload.update(overrides)
    return payload


def test_validate_signoff_accepts_approved() -> None:
    assert validate_signoff(_gt()) == []
    assert is_signed_off(_gt()) is True


def test_validate_signoff_rejects_missing_or_invalid_fields() -> None:
    assert validate_signoff({}) == ["缺少 signoff"]
    assert validate_signoff({"signoff": "ok"}) == ["缺少 signoff"]

    for bad in (
        {"reviewer": "", "reviewed_at": "2026-12-02T18:00:00+08:00", "decision": "approved"},
        {"reviewer": "尹辰", "reviewed_at": "not-a-time", "decision": "approved"},
        {"reviewer": "尹辰", "reviewed_at": "2026-12-02T18:00:00+08:00", "decision": "maybe"},
    ):
        assert validate_signoff(_gt(signoff=bad))


def test_is_signed_off_requires_approved_decision() -> None:
    rejected = _gt(
        signoff={
            "reviewer": "尹辰",
            "reviewed_at": "2026-12-02T18:00:00+08:00",
            "decision": "rejected",
        }
    )
    assert validate_signoff(rejected) == []
    assert is_signed_off(rejected) is False


def test_d2_blockers_reject_low_confidence_or_unsigned() -> None:
    assert d2_ground_truth_blockers(_gt(confidence="low"))
    assert d2_ground_truth_blockers({"attribution": {}})

    blockers = d2_ground_truth_blockers(_gt(confidence="low"))
    assert any("confidence=low" in item for item in blockers)


def test_sign_ground_truth_writes_signoff_atomically(tmp_path: Path) -> None:
    path = tmp_path / "gt_case_a.json"
    path.write_text(json.dumps(_gt(signoff=None), ensure_ascii=False), encoding="utf-8")

    signed = sign_ground_truth(
        path,
        reviewer="尹辰",
        decision="approved",
        reviewed_at="2026-12-02T19:00:00+08:00",
        notes="人工核对快照与语料",
    )

    assert signed["signoff"]["reviewer"] == "尹辰"
    assert signed["signoff"]["decision"] == "approved"
    assert signed["signoff"]["notes"] == "人工核对快照与语料"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["signoff"] == signed["signoff"]
    # 其它字段保持不变
    assert on_disk["attribution"] == {"direction": "bullish"}


def test_sign_ground_truth_rejects_unknown_decision(tmp_path: Path) -> None:
    path = tmp_path / "gt_case_a.json"
    path.write_text(json.dumps(_gt(signoff=None), ensure_ascii=False), encoding="utf-8")

    try:
        sign_ground_truth(path, reviewer="尹辰", decision="maybe")
    except ValueError as exc:
        assert "decision" in str(exc)
    else:  # pragma: no cover - 必须抛错
        raise AssertionError("非法 decision 必须拒绝")
