"""V1-M4 采集脚本：read_at 只能在查询成功并解析完成后生成。"""

from __future__ import annotations

import json
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import v1_m4_capture_pair as capture  # noqa: E402

SH = ZoneInfo("Asia/Shanghai")
DEV = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"


def _fake_rows() -> dict[str, object]:
    state = json.loads((DEV / "state_daily.json").read_text(encoding="utf-8"))
    state["computed_at"] = "2026-12-09T15:55:00+08:00"
    payload = json.loads((DEV / "market_insight_daily.json").read_text(encoding="utf-8"))
    from aistock_agent.domain.top_level.market_insight_shadow import StateFacts, row_version

    facts = StateFacts.from_payload(state)
    assert facts is not None
    payload.setdefault("provenance", {}).setdefault("state", {})["row_version_id"] = row_version(
        facts
    )
    insight = {
        "trade_date": "2026-12-09",
        "payload": payload,
        "spec_version": "v1",
        "computed_at": "2026-12-09T15:56:00+08:00",
    }
    return {"state_daily": state, "market_insight_daily": insight}


def test_read_at_generated_after_query_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    query_done: list[datetime] = []

    def fake_query(date_str: str) -> dict[str, object]:
        time.sleep(0.03)
        data = _fake_rows()
        query_done.append(datetime.now(SH))
        return data

    monkeypatch.setattr(capture, "OUT_ROOT", tmp_path)
    monkeypatch.setattr(capture, "_query", fake_query)

    code = capture.main(["--date", "2026-12-09"])
    assert code in (0, 3)
    assert len(query_done) == 1
    meta = json.loads((tmp_path / "2026-12-09" / "fixture_meta.json").read_text(encoding="utf-8"))
    read_at = datetime.fromisoformat(meta["read_at"])
    assert read_at >= query_done[0], "read_at 必须在查询返回之后生成"
    assert meta["state_computed_at"] == "2026-12-09T15:55:00+08:00"
    assert meta["payload_computed_at"] == "2026-12-09T15:56:00+08:00"
    assert meta["cutoff_readable_proof"] == meta["read_at"]
    assert meta["baseline_readable_proof"] == meta["read_at"]
    assert (tmp_path / "2026-12-09" / "state_daily.json").exists()
    assert (tmp_path / "2026-12-09" / "market_insight_daily.json").exists()


def test_missing_rows_returns_not_ready_without_writing_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capture, "OUT_ROOT", tmp_path / "fixtures")
    monkeypatch.setattr(capture, "_query", lambda date_str: {"state_daily": _fake_rows()["state_daily"]})

    code = capture.main(["--date", "2026-12-09"])
    assert code == 2
    assert not (tmp_path / "fixtures" / "2026-12-09").exists()
