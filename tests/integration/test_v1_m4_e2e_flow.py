"""本地端到端：app-api 自动落档 → formal 直接消费 → 评测台正式进度计数。

覆盖：跨 19:00、同日双版本、同版本晚到重试保留首次合格、中途打包失败不计数、
每日只冻结首对合格样本、正式进度按独立交易日计数、锁分前公开页仅展示正式样本采集/准入状态。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from aistock_agent.common import shadow_console
from aistock_agent.common.m4_eval import check_public_leaks, compute_m4_stats, scan_formal_packages
from aistock_agent.domain.top_level.market_insight_shadow import StateFacts, row_version

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import v1_m4_review_package as pkg  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[3]
APP_API = REPO_ROOT / "aistock-app-api"
DRIVER = APP_API / "tests" / "helpers" / "m4ArchiveDriver.ts"
DEV = Path(__file__).resolve().parents[1] / "fixtures" / "brain_v4" / "v1_m2" / "2026-12-09"
WORKBENCH = Path(__file__).resolve().parents[2] / "docs" / "项目工作台.html"


def _scenario(
    *,
    trade_date: str,
    state_computed_at: str,
    payload_computed_at: str,
    read_at: str,
    query_started_at: str | None = None,
) -> dict[str, Any]:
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
    return {
        "trade_date": trade_date,
        "upsert_computed_at": payload_computed_at,
        "read_payload": {
            "state_daily": state,
            "market_insight_daily": insight_row,
            "state_computed_at": state_computed_at,
            "payload_computed_at": payload_computed_at,
            # 数据库 statement 时间（查询发起时刻）；正式 read_at 由 app-api 解析后现场记录
            "read_at": query_started_at or read_at,
        },
        "read_at_clock": read_at,
        "payload_for_upsert": payload,
    }


def _run_app_api_driver(tmp_path: Path, archive_root: Path, scenarios: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not APP_API.is_dir() or not DRIVER.is_file():
        pytest.skip("本地端到端用例需要同工作区的 aistock-app-api")
    node = shutil.which("node")
    if node is None:
        pytest.skip("本地端到端用例需要 node")
    input_path = tmp_path / "m4_e2e_scenarios.json"
    input_path.write_text(
        json.dumps({"archive_root": str(archive_root), "scenarios": scenarios}, ensure_ascii=False),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, "--import", "tsx", str(DRIVER), str(input_path)],
        cwd=str(APP_API),
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "TSX_DISABLE_CACHE": "1"},
    )
    if proc.returncode != 0:
        pytest.fail(f"app-api driver failed: {proc.stderr[:1000]}")
    # 忽略 node/tsx 可能输出的非 JSON 前置日志，取最后一行 JSON
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def _extract_json_const(html: str, name: str) -> object:
    import re

    m = re.search(rf"const {name} = (.*?);\r?\n", html, re.S)
    assert m is not None, f"missing {name}"
    return json.loads(m.group(1))


def test_e2e_archive_to_formal_to_progress(tmp_path: Path) -> None:
    archive_root = tmp_path / "m4-archive"
    scenarios = [
        # 同一天两个版本（均合格）
        _scenario(
            trade_date="2026-12-15",
            state_computed_at="2026-12-15T18:24:46.600990+08:00",
            payload_computed_at="2026-12-15T18:25:19.235463+08:00",
            read_at="2026-12-15T18:30:12.123456+08:00",
        ),
        _scenario(
            trade_date="2026-12-15",
            state_computed_at="2026-12-15T18:40:46.600990+08:00",
            payload_computed_at="2026-12-15T18:41:19.235463+08:00",
            read_at="2026-12-15T18:45:12.123456+08:00",
        ),
        # 同版本晚到重试（相同 state/payload computed_at，read_at 过 19:00）→ 保留首次合格归档
        _scenario(
            trade_date="2026-12-15",
            state_computed_at="2026-12-15T18:24:46.600990+08:00",
            payload_computed_at="2026-12-15T18:25:19.235463+08:00",
            read_at="2026-12-15T19:05:00.123456+08:00",
        ),
        # 查询 19:00 前发起（statement 时间 18:59:59）、19:00 后完成解析 → rejected
        _scenario(
            trade_date="2026-12-16",
            state_computed_at="2026-12-16T18:24:46.600990+08:00",
            payload_computed_at="2026-12-16T18:25:19.235463+08:00",
            read_at="2026-12-16T19:00:00.000001+08:00",
            query_started_at="2026-12-16T18:59:59.000000+08:00",
        ),
        # 第三个交易日用于中途打包失败后重试
        _scenario(
            trade_date="2026-12-17",
            state_computed_at="2026-12-17T18:24:46.600990+08:00",
            payload_computed_at="2026-12-17T18:25:19.235463+08:00",
            read_at="2026-12-17T18:30:12.123456+08:00",
        ),
    ]
    results = _run_app_api_driver(tmp_path, archive_root, scenarios)
    assert len(results) == 5
    first, second, late_retry, cross_19, third_day = results
    assert first["captureStatus"] == "captured" and first["admissionStatus"] == "qualified"
    assert second["captureStatus"] == "captured" and second["admissionStatus"] == "qualified"
    assert late_retry["duplicateKept"] is True
    assert late_retry["admissionStatus"] == "qualified"
    assert late_retry["archiveDir"] == first["archiveDir"]
    assert late_retry["readAt"] == "2026-12-15T18:30:12.123456+08:00"
    assert cross_19["admissionStatus"] == "rejected"
    assert "read_after_cutoff" in cross_19["reasons"]
    assert third_day["admissionStatus"] == "qualified"

    # 同版本目录只有一份且保持首次合格 read_at；同日另一版本独立保留
    first_manifest = json.loads(
        (Path(first["archiveDir"]) / "manifest.json").read_text(encoding="utf-8")
    )
    assert first_manifest["read_at"] == "2026-12-15T18:30:12.123456+08:00"
    assert first_manifest["admission_status"] == "qualified"
    day15_dirs = list((archive_root / "2026-12-15").iterdir())
    assert len(day15_dirs) == 2

    formal_root = tmp_path / "formal-results"
    private_root = tmp_path / "private"
    # 中途打包失败：2026-12-17 的 scoring.md 被目录占用
    obstacle = formal_root / "2026-12-17" / "scoring.md"
    obstacle.mkdir(parents=True)

    summary = pkg.consume_m4_archive_root(archive_root, formal_root, private_root, label="盲测")
    assert [item["trade_date"] for item in summary["frozen"]] == ["2026-12-15"]
    assert summary["frozen"][0]["payload_computed_at"] == "2026-12-15T18:25:19.235463+08:00"
    assert any(
        s.get("reason") == "not_first_qualified_of_day" for s in summary["skipped"]
    )
    assert any("read_after_cutoff" in str(s.get("reason")) for s in summary["skipped"])
    assert any(
        s.get("trade_date") == "2026-12-17" and "packaging_failed" in str(s.get("reason"))
        for s in summary["skipped"]
    )
    assert not (formal_root / "2026-12-17" / "manifest.json").exists()
    assert not (formal_root / "2026-12-16").exists()
    packages = scan_formal_packages([formal_root])
    assert compute_m4_stats([], packages)["formal_count"] == 1

    # 清理障碍后重试：12-15 已冻结跳过，12-17 成功；正式进度按独立交易日 = 2
    obstacle.rmdir()
    summary2 = pkg.consume_m4_archive_root(archive_root, formal_root, private_root, label="盲测")
    assert [item["trade_date"] for item in summary2["frozen"]] == ["2026-12-17"]
    assert any(s.get("reason") == "already_frozen" for s in summary2["skipped"])
    packages2 = scan_formal_packages([formal_root])
    stats_pkg = compute_m4_stats([], packages2)
    assert stats_pkg["formal_package_count"] == 2
    assert stats_pkg["formal_count"] == 2
    for day in ("2026-12-15", "2026-12-17"):
        manifest = json.loads(
            (formal_root / day / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["packaging"] == {"mode": "formal", "status": "succeeded"}
    # 私有区映射/答案存在；formal 交付目录只有公开匿名产物
    assert list(private_root.rglob("ab_mapping.json"))
    assert list(private_root.rglob("answers.json"))
    assert not list(formal_root.rglob("ab_mapping.json"))
    assert not list(formal_root.rglob("answers.json"))

    # 锁分前共享评测台：只显示两个正式样本的采集/准入状态
    console = tmp_path / "console.html"
    shadow_console.refresh_shadow_console(
        runs_dir=tmp_path / "public-runs",
        out_path=console,
        m4_archive_root=archive_root,
        formal_results_dirs=[formal_root],
    )
    html = console.read_text(encoding="utf-8")
    stats = _extract_json_const(html, "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["locked"] is True
    assert stats["formal_count"] == 2
    display = _extract_json_const(html, "M4_DATA")
    assert isinstance(display, list)
    assert [row["trade_date"] for row in display] == ["2026-12-15", "2026-12-17"]
    assert all(row["capture_status"] == "captured" for row in display)
    assert all(row["admission_status"] == "qualified" for row in display)
    # 跨 19:00 拒绝样本/映射答案不进入公开页
    assert "read_after_cutoff" not in html
    assert "ab_mapping" not in html
    assert "answers.json" not in html
    leaks = check_public_leaks(
        html_path=console,
        runs_dir=tmp_path / "public-runs",
        workbench_path=WORKBENCH,
        private_dirs=[private_root],
    )
    assert leaks == []
