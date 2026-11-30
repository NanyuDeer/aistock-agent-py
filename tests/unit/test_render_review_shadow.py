"""P1-6b：review shadow 归档的静态双栏 HTML 渲染器。

覆盖：
- valid archive：双栏 markdown、证据 source_id、内部评测提示、valid badge；
- invalid candidate：红色 badge + error 文本，baseline 仍完整呈现；
- 无归档：FileNotFoundError；
- HTML 转义：markdown/title 中的 ``<script>`` 不得原样输出；
- 多归档：按 mtime 选最新一份。
"""

import json
import os
from pathlib import Path

import pytest

from scripts.render_review_shadow import render_review_shadow

REPORT_DATE = "2026-11-30"


def _payload(
    *,
    run_id: str = "review:2026-11-30:ab12cd34",
    baseline_md: str = "# 基线报告\n主因：降准落地",
    candidate_status: str = "valid",
    candidate_error: str | None = None,
    candidate_md: str = "# 影子报告\n主因：降准落地",
    evidence_title: str = "降准落地",
) -> dict[str, object]:
    return {
        "run_id": run_id,
        "profile": "review",
        "report_date": REPORT_DATE,
        "snapshot_id": "snap-20261130",
        "role": "shadow",
        "flags": {
            "review_research_shadow": True,
            "review_shadow_full_report": True,
            "review_on_demand_search": False,
            "review_v4_enhancement": False,
        },
        "token": {
            "baseline": {"prompt": 100, "completion": 50, "total": 150},
            "shadow": {"prompt": 10, "completion": 20, "total": 30},
        },
        "timings": {
            "research_ms": 1200,
            "baseline_synthesis_ms": 800,
            "candidate_synthesis_ms": 900,
        },
        "baseline": {
            "variant": "legacy_review",
            "trace": {},
            "markdown": baseline_md,
        },
        "candidate": {
            "variant": "review_shadow_full",
            "status": candidate_status,
            "error_type": candidate_error,
            "trace": {},
            "markdown": candidate_md,
        },
        "evidence_ledger": [
            {
                "source_id": "SEARCH_01_01",
                "title": evidence_title,
                "url": "https://example.com/a",
                "captured_at": "2026-11-30T15:30:00+08:00",
                "quality": "fresh",
                "used_in": "candidate",
            }
        ],
        "comparison": {
            "comparable": True,
            "primary_cause_same": True,
            "status_same": False,
            "confidence_delta": -0.1,
            "candidate_evidence_count": 3,
        },
    }


def _write_archive(
    runs_dir: Path,
    payload: dict[str, object],
    *,
    filename: str | None = None,
) -> Path:
    review_dir = runs_dir / REPORT_DATE / "review"
    review_dir.mkdir(parents=True, exist_ok=True)
    name = filename or f"{str(payload['run_id']).replace(':', '_')}.json"
    path = review_dir / name
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def test_valid_archive_renders_columns_evidence_and_badge(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    out_dir = tmp_path / "shadow"
    _write_archive(runs_dir, _payload())

    out_path = render_review_shadow(
        report_date=REPORT_DATE, runs_dir=runs_dir, out_dir=out_dir
    )

    assert out_path == out_dir / REPORT_DATE / "review.html"
    html = out_path.read_text(encoding="utf-8")
    assert "基线报告" in html
    assert "影子报告" in html
    assert "SEARCH_01_01" in html
    assert "内部评测页，不是用户报告" in html
    assert "badge-valid" in html
    assert "total=150" in html
    assert "total=30" in html
    assert "@media (max-width: 900px)" in html


def test_invalid_candidate_renders_red_badge_and_error(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    out_dir = tmp_path / "shadow"
    _write_archive(
        runs_dir,
        _payload(
            candidate_status="invalid",
            candidate_error="ValueError",
            candidate_md="",
        ),
    )

    html = render_review_shadow(
        report_date=REPORT_DATE, runs_dir=runs_dir, out_dir=out_dir
    ).read_text(encoding="utf-8")

    assert "badge-invalid" in html
    assert "ValueError" in html
    assert "基线报告" in html


def test_missing_archive_raises_file_not_found(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    (runs_dir / REPORT_DATE / "review").mkdir(parents=True)

    with pytest.raises(FileNotFoundError):
        render_review_shadow(report_date=REPORT_DATE, runs_dir=runs_dir, out_dir=tmp_path / "o")

    with pytest.raises(FileNotFoundError):
        render_review_shadow(
            report_date="2026-01-01", runs_dir=runs_dir, out_dir=tmp_path / "o"
        )


def test_html_escapes_markdown_and_evidence(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    out_dir = tmp_path / "shadow"
    _write_archive(
        runs_dir,
        _payload(
            baseline_md="<script>alert('baseline')</script>",
            candidate_md="<script>alert('candidate')</script>",
            evidence_title="<script>alert('evidence')</script>",
        ),
    )

    html = render_review_shadow(
        report_date=REPORT_DATE, runs_dir=runs_dir, out_dir=out_dir
    ).read_text(encoding="utf-8")

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_latest_archive_by_mtime_is_used(tmp_path: Path) -> None:
    runs_dir = tmp_path / "runs"
    out_dir = tmp_path / "shadow"
    old_path = _write_archive(
        runs_dir,
        _payload(run_id="review:2026-11-30:old00000", baseline_md="旧档案内容"),
        filename="old.json",
    )
    new_path = _write_archive(
        runs_dir,
        _payload(run_id="review:2026-11-30:new00000", baseline_md="新档案内容"),
        filename="new.json",
    )
    os.utime(old_path, (1_000_000, 1_000_000))
    os.utime(new_path, (2_000_000, 2_000_000))

    html = render_review_shadow(
        report_date=REPORT_DATE, runs_dir=runs_dir, out_dir=out_dir
    ).read_text(encoding="utf-8")

    assert "新档案内容" in html
    assert "旧档案内容" not in html
