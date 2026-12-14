"""影子对比信封模型 + 评测台生成器 + 落库自动刷新。

覆盖：
- ShadowComparisonEnvelope：外层强约束（extra=forbid）、content_type/slot 枚举；
- shadow_console._extract_side/_extract_envelope：宽松兼容旧 review（markdown）与
  morning（output）归档，feature_id 从 profile 兜底；
- refresh_shadow_console：扫描 runs 目录生成单文件 HTML（空目录不报错、多 profile 聚合）；
- write_run_archive：生产路径（base_dir is None）落库后自动刷新，测试路径（base_dir 传入）
  或 refresh_console=False 时不刷新。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from aistock_agent.common import shadow_console
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.research.contracts import ShadowComparisonEnvelope, ShadowSide

# ---------- 模型 ----------

def _side(content_type: str = "markdown", content: object = "正文") -> ShadowSide:
    return ShadowSide(variant="v1", content_type=content_type, content=content)


def test_shadow_model_roundtrip() -> None:
    env = ShadowComparisonEnvelope(
        feature_id="review",
        report_date="2026-11-30",
        slot=None,
        run_id="review:2026-11-30:abc",
        profile="review",
        baseline=_side(content_type="markdown", content="# 旧"),
        candidate=ShadowSide(
            variant="review_shadow_full", content_type="markdown", content="# 新", status="valid"
        ),
        token={"baseline": {"total": 11}, "candidate": {"total": 5}},
        evidence_count=3,
    )
    assert env.feature_id == "review"
    assert env.slot is None
    assert env.candidate.status == "valid"
    assert env.evidence_count == 3
    dumped = env.model_dump(mode="json")
    assert dumped["baseline"]["content_type"] == "markdown"


def test_shadow_model_forbids_unknown_field() -> None:
    with pytest.raises(Exception):  # pydantic ValidationError
        ShadowComparisonEnvelope(
            feature_id="review",
            report_date="2026-11-30",
            run_id="r",
            profile="review",
            baseline=_side(),
            candidate=_side(),
            bogus_field=1,  # type: ignore[call-arg]
        )


def test_shadow_model_rejects_bad_content_type() -> None:
    with pytest.raises(Exception):
        _side(content_type="not-a-real-type")


def test_shadow_model_rejects_bad_slot() -> None:
    with pytest.raises(Exception):
        ShadowComparisonEnvelope(
            feature_id="review",
            report_date="2026-11-30",
            slot="nope",  # type: ignore[arg-type]
            run_id="r",
            profile="review",
            baseline=_side(),
            candidate=_side(),
        )


# ---------- 宽松提取（兼容旧 review / morning） ----------

def test_extract_side_review_markdown() -> None:
    side = shadow_console._extract_side({"variant": "legacy_review", "markdown": "# 旧"})
    assert side["content_type"] == "markdown"
    assert side["content"] == "# 旧"


def test_extract_side_markdown_gets_rendered_html() -> None:
    """markdown 内容必须带渲染后的 html（标题降级到 h4，列表成 ul/li）。"""
    side = shadow_console._extract_side(
        {"variant": "legacy_review", "markdown": "# 旧复盘\n\n- 要点"}
    )
    assert "<h4>旧复盘</h4>" in side["html"]
    assert "<li>要点</li>" in side["html"]


def test_extract_side_markdown_dict_renders_markdown_field() -> None:
    """review 信封的 content 是 {markdown, trace} 字典，不能退化成 JSON 原文。"""
    side = shadow_console._extract_side(
        {
            "variant": "review_shadow_full",
            "content_type": "markdown",
            "content": {
                "markdown": "# 复盘\n\n- 要点",
                "trace": {"candidates": []},
            },
            "status": "valid",
        }
    )
    assert side["html"] is not None
    assert "<h4>复盘</h4>" in side["html"]
    assert "<li>要点</li>" in side["html"]


def test_extract_side_plain_json_has_no_html() -> None:
    side = shadow_console._extract_side(
        {"variant": "unknown", "content": {"a": 1}}
    )
    assert side["content_type"] == "json"
    assert side["html"] is None


def test_extract_side_legacy_morning_renders_readable_html() -> None:
    """旧晨报 output 的 display_report 要渲染成可读 HTML，而不是 JSON 原文。"""
    side = shadow_console._extract_side(
        {
            "variant": "legacy_morning",
            "output": {
                "display_report": {
                    "summary": "外盘科技领涨",
                    "details": "## 一、隔夜外盘\n\n- 纳指上涨",
                }
            },
        }
    )
    html = side["html"]
    assert "外盘科技领涨" in html
    assert "<h5>一、隔夜外盘</h5>" in html
    assert "<li>纳指上涨</li>" in html


def test_extract_side_morning_envelope_renders_fields() -> None:
    """契约信封要展示 headline / 情景 / 风险 / 证据不足，而不是一坨 JSON。"""
    side = shadow_console._extract_side(
        {
            "variant": "morning_contract_v1",
            "output": {
                "headline": "盘前标题",
                "summary": "盘前摘要",
                "risk_flags": ["风险甲"],
                "body": {
                    "scenarios": [
                        {
                            "label": "情景一",
                            "trigger_conditions": ["条件A"],
                            "expected_path": "路径X",
                            "invalidator": "失效Y",
                        }
                    ],
                    "insufficient_evidence": ["盘前数据不足"],
                    "key_event_ids": ["e1", "e2"],
                },
            },
        }
    )
    html = side["html"]
    assert "盘前标题" in html
    assert "情景一" in html
    assert "条件A" in html
    assert "风险甲" in html
    assert "盘前数据不足" in html
    assert "关键事件：2 条" in html


def test_extract_side_morning_output() -> None:
    side = shadow_console._extract_side(
        {"variant": "morning_contract_v1", "output": {"sections": []}}
    )
    assert side["content_type"] == "briefing_v1"
    assert side["content"] == {"sections": []}


def test_extract_envelope_feature_id_from_profile() -> None:
    raw = {
        "profile": "morning",
        "report_date": "2026-11-30",
        "run_id": "morning:x",
        "baseline": {"variant": "legacy_morning", "output": {}},
        "candidate": {"variant": "morning_contract_v1", "output": {}},
    }
    env = shadow_console._extract_envelope(raw)
    assert env is not None
    assert env["feature_id"] == "morning"  # 从 profile 兜底


def test_extract_envelope_prefers_explicit_feature_id() -> None:
    raw = {
        "feature_id": "review",
        "profile": "review",
        "report_date": "2026-11-30",
        "run_id": "review:x",
        "baseline": {"variant": "legacy_review", "markdown": "# 旧"},
        "candidate": {"variant": "review_shadow_full", "markdown": "# 新", "status": "valid"},
    }
    env = shadow_console._extract_envelope(raw)
    assert env is not None
    assert env["feature_id"] == "review"
    assert env["baseline"]["content_type"] == "markdown"
    assert env["candidate"]["status"] == "valid"


def test_extract_envelope_skips_missing_sides() -> None:
    assert shadow_console._extract_envelope({"report_date": "2026-11-30"}) is None
    assert shadow_console._extract_envelope("not a dict") is None


# ---------- refresh_shadow_console ----------

def _write(runs_dir: Path, date: str, profile: str, run_id: str, payload: dict) -> None:
    p = runs_dir / date / profile / f"{run_id}.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_refresh_empty_dir_writes_html(tmp_path: Path) -> None:
    out = shadow_console.refresh_shadow_console(runs_dir=tmp_path, out_path=tmp_path / "c.html")
    assert out.exists()
    html = out.read_text(encoding="utf-8")
    assert "统一报告对比评测台" in html


def test_refresh_aggregates_review_and_morning(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-11-30",
        "review",
        "review_x",
        {
            "feature_id": "review",
            "profile": "review",
            "report_date": "2026-11-30",
            "run_id": "review:x",
            "baseline": {"variant": "legacy_review", "markdown": "# 旧复盘"},
            "candidate": {"variant": "review_shadow_full", "markdown": "# 新复盘", "status": "valid"},
        },
    )
    _write(
        runs,
        "2026-11-30",
        "morning",
        "morning_x",
        {
            "feature_id": "morning",
            "profile": "morning",
            "report_date": "2026-11-30",
            "slot": "pre",
            "run_id": "morning:x",
            "baseline": {"variant": "legacy_morning", "output": {"summary": "旧晨报"}},
            "candidate": {"variant": "morning_contract_v1", "output": {"summary": "新晨报"}},
        },
    )
    out = shadow_console.refresh_shadow_console(runs_dir=runs, out_path=tmp_path / "c.html")
    html = out.read_text(encoding="utf-8")
    # 数据已内嵌进 HTML 的 DATA 数组
    assert "review" in html
    assert "morning" in html
    assert "旧复盘" in html
    assert "新晨报" in html
    # markdown 已预渲染成 HTML 并内嵌（评测台用 .md 样式渲染，而非 <pre> 原样输出）
    assert "<h4>旧复盘</h4>" in html
    assert '<div class="md">' in html


def test_scan_runs_sorts_by_date_then_archive_mtime(tmp_path: Path) -> None:
    """同日同 profile 按归档 mtime 倒序：最新归档排第一。

    run_id 不含时间，若按文件名排会把旧失败卡排到最前，容易被误读成
    「今天没报告」，所以排序必须以文件 mtime 为准。
    """
    runs = tmp_path / "runs"

    def _review(day: str, tag: str) -> dict:
        return {
            "feature_id": "review",
            "profile": "review",
            "report_date": day,
            "run_id": f"review:{tag}",
            "baseline": {"variant": "legacy_review", "markdown": "旧"},
            "candidate": {"variant": "review_shadow_full", "markdown": "新", "status": "valid"},
        }

    # 文件名故意 aaa 在前、zzz 在后，用 mtime 证明排序不看文件名
    _write(runs, "2026-12-01", "review", "review_aaa_old", _review("2026-12-01", "old"))
    _write(runs, "2026-12-01", "review", "review_zzz_new", _review("2026-12-01", "new"))
    _write(runs, "2026-11-30", "review", "review_zzz_prev", _review("2026-11-30", "prev"))
    old = runs / "2026-12-01" / "review" / "review_aaa_old.json"
    new = runs / "2026-12-01" / "review" / "review_zzz_new.json"
    os.utime(old, (1_700_000_000, 1_700_000_000))
    os.utime(new, (1_800_000_000, 1_800_000_000))

    envs = shadow_console._scan_runs(runs)
    assert [e["run_id"] for e in envs] == ["review:new", "review:old", "review:prev"]


# ---------- write_run_archive 挂刷新 ----------

def test_write_run_archive_skips_refresh_with_base_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """测试路径（base_dir 传入）不触发刷新，避免写生产输出。"""
    called: list[bool] = []
    monkeypatch.setattr(
        "aistock_agent.common.shadow_console.refresh_shadow_console",
        lambda **kw: called.append(True),
    )
    write_run_archive(
        profile="review",
        run_id="review:x",
        report_date="2026-11-30",
        payload={"feature_id": "review", "baseline": {}, "candidate": {}},
        base_dir=tmp_path / "runs",
    )
    assert called == []


def test_write_run_archive_refreshes_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    """生产路径（base_dir is None）落库后触发 refresh；refresh 失败不阻断。"""
    calls: list[dict] = []

    def fake_refresh(**kw: object) -> Path:
        calls.append(kw)
        return Path("/tmp/console.html")

    monkeypatch.setattr(
        "aistock_agent.common.shadow_console.refresh_shadow_console", fake_refresh
    )
    # 生产路径用真实 project_root 写 runs 目录，这里仅验证 refresh 被调用，
    # 写文件到 docs/agent-outputs/runs（gitignore），不影响代码库。
    path = write_run_archive(
        profile="review",
        run_id="review:2026-11-30:test",
        report_date="2026-11-30",
        payload={"feature_id": "review", "baseline": {}, "candidate": {}},
    )
    assert path.exists()
    assert len(calls) == 1


def test_write_run_archive_refresh_failure_does_not_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refresh 抛异常只告警，write_run_archive 仍正常返回路径。"""
    def boom(**kw: object) -> Path:
        raise RuntimeError("refresh boom")

    monkeypatch.setattr(
        "aistock_agent.common.shadow_console.refresh_shadow_console", boom
    )
    path = write_run_archive(
        profile="review",
        run_id="review:2026-11-30:fail",
        report_date="2026-11-30",
        payload={"feature_id": "review", "baseline": {}, "candidate": {}},
    )
    assert path.exists()


# ---------- CLI ----------

def test_extract_envelope_rhythm_falls_back_to_target_date() -> None:
    """rhythm_master 归档只有 target_date；不得因缺 report_date 被评测台丢弃。"""
    raw = {
        "run_id": "rhythm_master:2026-12-04:after_close:20261203T173015",
        "profile": "rhythm_master",
        "slot": "after_close",
        "target_date": "2026-12-04",
        "basis_date": "2026-12-03",
        "baseline": {
            "variant": "legacy_rhythm",
            "output": {"rhythm_card": {"score": 40}},
        },
        "candidate": {
            "variant": "rhythm_card_v1",
            "output": {"rhythm_card": {"score": 40}},
        },
    }
    env = shadow_console._extract_envelope(raw)
    assert env is not None
    assert env["feature_id"] == "rhythm_master"
    assert env["report_date"] == "2026-12-04"
    assert env["slot"] == "after_close"


def test_cli_main_writes_html(tmp_path: Path) -> None:
    """CLI 传 --runs-dir/--out 可生成页面，返回 0。"""
    from scripts.render_shadow_console import main

    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-11-30",
        "morning",
        "morning_x",
        {
            "feature_id": "morning",
            "profile": "morning",
            "report_date": "2026-11-30",
            "slot": "pre",
            "run_id": "morning:x",
            "baseline": {"variant": "legacy_morning", "output": {}},
            "candidate": {"variant": "morning_contract_v1", "output": {}},
        },
    )
    out = tmp_path / "console.html"
    code = main(["--runs-dir", str(runs), "--out", str(out)])
    assert code == 0
    assert out.exists()
    assert "统一报告对比评测台" in out.read_text(encoding="utf-8")

# ---------- M4 manifest 扫描 / 统计 / 口径徽标 ----------


def _write_m4_manifest(
    root: Path,
    *,
    date: str = "2026-12-14",
    state_rv: str = "state_daily_row:2026-12-14@v1#2026-12-14T18:24:46.600990+08:00",
    payload_at: str = "2026-12-14T18:25:19.235463+08:00",
    read_at: str = "2026-12-14T18:30:12.123456+08:00",
    capture_status: str = "captured",
    admission_status: str = "qualified",
    reasons: list[str] | None = None,
    tag: str = "v1",
) -> Path:
    d = root / date / "state" / tag
    d.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": "m4.archive.manifest.v1",
        "trade_date": date,
        "state_row_version": state_rv,
        "payload_row_version": state_rv,
        "state_computed_at": "2026-12-14T18:24:46.600990+08:00",
        "payload_computed_at": payload_at,
        "read_at": read_at,
        "write_succeeded_at": payload_at,
        "sha256": {"state_daily.json": "a" * 64, "market_insight_daily.json": "b" * 64},
        "capture_status": capture_status,
        "admission_status": admission_status,
        "failure_reason": (reasons or [None])[0] if capture_status == "failed" or admission_status == "rejected" else None,
        "reasons": reasons or [],
    }
    (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return d / "manifest.json"


def _write_formal_success(root: Path, *, date: str = "2026-12-14", state_rv: str = "rv1", payload_at: str = "2026-12-14T18:25:19.235463+08:00", status: str = "succeeded", mode: str = "formal") -> None:
    d = root / date / "pkg"
    d.mkdir(parents=True, exist_ok=True)
    manifest = {
        "label": "盲测",
        "trade_date": date,
        "state_row_version": state_rv,
        "payload_computed_at": payload_at,
        "packaging": {"mode": mode, "status": status},
    }
    (d / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def _extract_json_const(html: str, name: str) -> object:
    import re

    m = re.search(rf"const {name} = (.*?);\r?\n", html, re.S)
    assert m is not None, f"missing {name}"
    return json.loads(m.group(1))


def test_refresh_scans_m4_manifest_and_counts(tmp_path: Path) -> None:
    m4_root = tmp_path / "m4"
    _write_m4_manifest(m4_root, tag="qualified")
    _write_m4_manifest(
        m4_root,
        read_at="2026-12-14T19:00:01.000000+08:00",
        admission_status="rejected",
        reasons=["read_after_cutoff"],
        tag="rejected",
    )
    _write_m4_manifest(
        m4_root,
        date="2026-12-13",
        capture_status="failed",
        admission_status="rejected",
        reasons=["archive_write_failed"],
        tag="failed",
    )
    bad = m4_root / "2026-12-12" / "bad"
    bad.mkdir(parents=True, exist_ok=True)
    (bad / "manifest.json").write_text("{not json", encoding="utf-8")

    formal_root = tmp_path / "formal"
    _write_formal_success(
        formal_root,
        state_rv="state_daily_row:2026-12-14@v1#2026-12-14T18:24:46.600990+08:00",
    )
    # 不计入正式样本：非 formal / 非 succeeded
    _write_formal_success(
        formal_root,
        date="2026-12-13",
        state_rv="rv-other",
        payload_at="x",
        status="failed",
    )
    _write_formal_success(
        formal_root,
        date="2026-12-12",
        state_rv="rv-ref",
        payload_at="y",
        mode="reference",
    )

    out = tmp_path / "console.html"
    shadow_console.refresh_shadow_console(
        runs_dir=tmp_path / "runs",
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
    )
    html = out.read_text(encoding="utf-8")
    stats = _extract_json_const(html, "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["admissible_count"] == 1
    assert stats["formal_count"] == 1
    assert stats["manifest_count"] == 4
    assert stats["parse_error_count"] == 1
    assert stats["failed_count"] == 1
    assert stats["rejected_count"] == 2
    # 页面展示采集/准入状态、读取时刻、版本、computed_at、哈希、失败原因
    assert "可准入样本数" in html
    assert "正式样本数" in html
    assert "2026-12-14T18:30:12.123456+08:00" in html
    assert "state_daily_row:2026-12-14@v1" in html
    assert "2026-12-14T18:25:19.235463+08:00" in html
    assert "a" * 64 in html
    assert "read_after_cutoff" in html
    assert "archive_write_failed" in html
    assert "解析错误" in html
    assert "formal 打包成功结果" in html


def test_formal_count_requires_formal_packaging_success(tmp_path: Path) -> None:
    """qualified 只计可准入；未 formal 成功时正式样本数必须为 0。"""
    m4_root = tmp_path / "m4"
    _write_m4_manifest(m4_root, tag="qualified")
    out = tmp_path / "console.html"
    shadow_console.refresh_shadow_console(
        runs_dir=tmp_path / "runs", out_path=out, m4_archive_root=m4_root, formal_results_dirs=[]
    )
    stats = _extract_json_const(out.read_text(encoding="utf-8"), "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["admissible_count"] == 1
    assert stats["formal_count"] == 0


def test_sample_kind_badges_and_rhythm_highlights(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    for idx, kind in enumerate(("strict", "reconstructed_post_hoc", "synthetic"), start=1):
        _write(
            runs,
            f"2026-12-0{idx}",
            "world_market_insight",
            f"wm-{kind}",
            {
                "feature_id": "world_market_insight",
                "profile": "world_market_insight",
                "report_date": f"2026-12-0{idx}",
                "slot": None,
                "run_id": f"wm-{kind}",
                "baseline": {"variant": "匿名输出 A", "content_type": "markdown", "content": "A"},
                "candidate": {"variant": "匿名输出 B", "content_type": "markdown", "content": "B"},
                "comparison": {"sample_kind": kind, "rows": [{"question": "Q1", "shadow_status": "confirmed", "consistency": "consistent", "shadow_missing": []}]},
            },
        )
    _write(
        runs,
        "2026-08-31",
        "world_rhythm_morning",
        "rhythm-ref",
        {
            "feature_id": "world_rhythm_morning",
            "profile": "world_rhythm_morning",
            "report_date": "2026-08-31",
            "slot": "pre",
            "run_id": "rhythm-ref",
            "baseline": {"variant": "匿名输出 A", "content_type": "markdown", "content": "无引用"},
            "candidate": {"variant": "匿名输出 B", "content_type": "markdown", "content": "带引用"},
            "comparison": {
                "sample_kind": "synthetic",
                "explanation_ref": {"schema": "rhythm.explanation_ref.v1", "judgment_id": "j1"},
                "reference_status": {"status": "attached", "reason": "", "detail": ""},
                "gaps": ["缺口甲"],
            },
        },
    )
    out = tmp_path / "console.html"
    shadow_console.refresh_shadow_console(runs_dir=runs, out_path=out, m4_archive_root=None)
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list)
    kinds = {d["comparison"]["sample_kind"] for d in data if d.get("comparison")}
    assert {"strict", "reconstructed_post_hoc", "synthetic"} <= kinds
    # 页面包含三类口径标签映射
    assert "严格 PIT" in html and "事后重建" in html and "构造样本" in html
    assert "rhythm.explanation_ref.v1" in html
    assert "缺口甲" in html
    assert "reference_status" in html
    assert "解释性引用对照" in html

