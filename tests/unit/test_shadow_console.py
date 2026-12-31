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


def test_console_js_keeps_newline_escape(tmp_path: Path) -> None:
    """模板里的 JS 换行必须保留为 \\n 转义，不能被 Python 展开成真实换行。

    真实换行会截断 JS 字符串字面量，导致整段 <script> 语法错误，
    页面 DATA 已内嵌但一条报告也渲染不出来。
    """
    out = shadow_console.refresh_shadow_console(runs_dir=tmp_path, out_path=tmp_path / "c.html")
    html = out.read_text(encoding="utf-8")
    script = html.split("<script>", 1)[1].split("</script>", 1)[0]
    assert "join('\\n')" in script
    assert "join('\n')" not in script


def test_locked_hides_world_reports_and_only_shows_progress(tmp_path: Path) -> None:
    """锁分前共享页只展示采集/准入/进度：不展示 X/Y 正文、来源提示、claim ID 或错误口径。"""
    import hashlib

    private = tmp_path / "private"
    date = "2026-12-18"
    artifact_id = "m2_20261218_wm.v1.0_strict_test"
    sample_dir = private / hashlib.sha1(f"{date}:{artifact_id}".encode()).hexdigest()[:12]
    sample_dir.mkdir(parents=True)
    (sample_dir / "ab_mapping.json").write_text(
        json.dumps({"order": ["v1_shadow", "baseline"], "source_by_side": {"A": "v1_shadow"}}),
        encoding="utf-8",
    )
    (sample_dir / "answers.json").write_text(
        json.dumps({"private_marker": "SECRET_MARKER_123"}), encoding="utf-8"
    )
    comp_dir = private / "comparisons" / date / "world_market_insight"
    comp_dir.mkdir(parents=True)
    (comp_dir / "x.json").write_text(
        json.dumps(
            {
                "feature_id": "world_market_insight",
                "report_date": date,
                "slot": None,
                "run_id": "world_market_insight:2026-12-18:strict:abcd+0800_v1",
                "profile": "world_market_insight",
                "baseline": {
                    "variant": "匿名输出 A",
                    "content_type": "markdown",
                    "content": "样本口径：严格 PIT。旧链正文 claim_20261218_shadow 影子",
                    "status": "valid",
                },
                "candidate": {
                    "variant": "匿名输出 B",
                    "content_type": "markdown",
                    "content": "样本口径：严格 PIT。新链正文 claim_20261218_pricing 现有洞察",
                    "status": "valid",
                },
                "comparison": {
                    "sample_kind": "strict",
                    "artifact_id": artifact_id,
                    "manifest_path": "/home/aistock/m4-data/archive/secret",
                    "rows": [{"question": "Q1", "shadow_status": "confirmed"}],
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    runs = tmp_path / "runs"
    _write(
        runs,
        date,
        "world_market_insight",
        "named",
        {
            "feature_id": "world_market_insight",
            "profile": "world_market_insight",
            "report_date": date,
            "run_id": "named",
            "baseline": {"variant": "旧链 Baseline", "content_type": "markdown", "content": "旧链具名"},
            "candidate": {"variant": "新链 Candidate", "content_type": "markdown", "content": "新链具名"},
            "comparison": {"sample_kind": "strict"},
        },
    )
    m4_root = tmp_path / "m4"
    _write_m4_manifest(m4_root, date=date, tag="qualified")
    formal_root = tmp_path / "formal"
    _write_formal_success(
        formal_root,
        date=date,
        state_rv="state_daily_row:2026-12-18@v1#2026-12-18T18:24:46.600990+08:00",
        payload_at="2026-12-18T18:25:19.235463+08:00",
    )

    out = tmp_path / "c.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=private,
    )
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list)
    assert all(
        not (isinstance(d, dict) and (
            d.get("anonymous")
            or d.get("feature_id") == "world_market_insight"
            or str(d.get("profile") or "").startswith("world_")
        ))
        for d in data
    )
    locked = _extract_json_const(html, "M4_LOCKED")
    assert locked is True
    m4_data = _extract_json_const(html, "M4_DATA")
    assert isinstance(m4_data, list) and m4_data
    assert set(m4_data[0]) == {"trade_date", "capture_status", "admission_status", "read_at"}

    # 页面明确区分 19:00 归档准入与 16:00 严格 PIT，并说明仅展示采集/准入/进度
    assert "仅展示本批采集、准入与进度" in html
    assert "19:00 归档准入" in html and "16:00 严格 PIT" in html

    # X/Y 正文、来源提示、内部 claim ID、错误口径及私有映射一律不得进入公开 HTML
    data_json = json.dumps(data, ensure_ascii=False)
    for token in (
        "旧链正文",
        "新链正文",
        "旧链具名",
        "新链具名",
        "claim_20261218",
        "影子",
        "现有洞察",
        "样本口径：",
        "匿名输出 X",
        "匿名输出 Y",
        "v1_shadow",
        "ab_mapping",
        "answers.json",
        "SECRET_MARKER_123",
        "/home/aistock/m4-data/archive/secret",
        str(private),
        "source_by_side",
    ):
        assert token not in html, token
    for token in ("严格 PIT", "claim_", "影子", "现有洞察", "样本口径："):
        assert token not in data_json, token


def test_locked_precheck_filters_legacy_world_archives_before_extraction(tmp_path: Path) -> None:
    """旧归档的匿名标记/世界模型归属在提取前被检查，锁分前原始 HTML 与渲染源均无双侧正文。"""
    runs = tmp_path / "runs"
    # 旧格式 1：缺 feature_id，仅 profile 声明世界模型归属
    _write(
        runs,
        "2026-12-15",
        "world_market_insight",
        "old_world",
        {
            "profile": "world_market_insight",
            "report_date": "2026-12-15",
            "run_id": "old_world",
            "baseline": {"variant": "旧链 Baseline", "content_type": "markdown", "content": "OLD_A_SIDE_BODY"},
            "candidate": {"variant": "新链 Candidate", "content_type": "markdown", "content": "OLD_B_SIDE_BODY"},
        },
    )
    # 旧格式 2：顶层旧匿名标记
    _write(
        runs,
        "2026-12-16",
        "legacy",
        "old_anon",
        {
            "feature_id": "legacy_insight",
            "profile": "legacy_insight",
            "report_date": "2026-12-16",
            "run_id": "old_anon",
            "anonymous": True,
            "baseline": {"variant": "匿名输出 X", "content_type": "markdown", "content": "ANON_A_SIDE_BODY"},
            "candidate": {"variant": "匿名输出 Y", "content_type": "markdown", "content": "ANON_B_SIDE_BODY"},
        },
    )
    # 旧格式 3：仅侧边带匿名输出标记
    _write(
        runs,
        "2026-12-17",
        "legacy2",
        "old_side_anon",
        {
            "feature_id": "legacy_insight",
            "profile": "legacy_insight",
            "report_date": "2026-12-17",
            "run_id": "old_side_anon",
            "baseline": {"variant": "匿名输出 X", "content_type": "markdown", "content": "SIDE_A_SIDE_BODY"},
            "candidate": {"variant": "匿名输出 Y", "content_type": "markdown", "content": "SIDE_B_SIDE_BODY"},
        },
    )
    # 普通非世界模型条目仍可展示
    _write(
        runs,
        "2026-12-15",
        "review",
        "normal",
        {
            "feature_id": "review",
            "profile": "review",
            "report_date": "2026-12-15",
            "run_id": "normal",
            "baseline": {"variant": "legacy_review", "markdown": "NORMAL_A_BODY"},
            "candidate": {"variant": "review_shadow_full", "markdown": "NORMAL_B_BODY"},
        },
    )

    # 提取前过滤：exclude_world=True 只剩普通条目
    scanned = shadow_console._scan_runs(runs, exclude_world=True)
    assert [e["feature_id"] for e in scanned] == ["review"]

    out = tmp_path / "locked.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=tmp_path / "m4" / "archive",
        m4_private_root=tmp_path / "private",
    )
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list)
    assert [d["feature_id"] for d in data] == ["review"]
    for token in (
        "OLD_A_SIDE_BODY",
        "OLD_B_SIDE_BODY",
        "ANON_A_SIDE_BODY",
        "ANON_B_SIDE_BODY",
        "SIDE_A_SIDE_BODY",
        "SIDE_B_SIDE_BODY",
        "匿名输出 X",
        "匿名输出 Y",
        "d.anonymous",
        "side_x",
        "side_y",
    ):
        assert token not in html, token
    assert "NORMAL_A_BODY" in html


def test_release_gate_does_not_restore_legacy_strict_labels_and_keeps_frozen_file(
    tmp_path: Path,
) -> None:
    """发布门禁打开后旧 19:00 归档的 strict 徽标/正文标签不重现，冻结原件不被改写。"""
    import hashlib

    m4_root = tmp_path / "m4"
    formal_root = tmp_path / "formal"
    dates = [
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ]
    for date in dates:
        _write_m4_manifest(m4_root, date=date, tag="qualified")
        _write_formal_success(
            formal_root,
            date=date,
            state_rv=f"state_daily_row:{date}@v1#{date}T18:24:46.600990+08:00",
            payload_at=f"{date}T18:25:19.235463+08:00",
        )

    # 冻结旧私有区文件：误标 strict 的 19:00 对照（原件必须保持不变）
    private = tmp_path / "private"
    frozen = private / "comparisons" / "2026-12-15" / "world_market_insight" / "old.json"
    frozen.parent.mkdir(parents=True)
    frozen.write_text(
        json.dumps(
            {
                "feature_id": "world_market_insight",
                "report_date": "2026-12-15",
                "profile": "world_market_insight",
                "baseline": {"variant": "匿名输出 A", "content_type": "markdown", "content": "样本口径：严格 PIT。FROZEN_A_BODY"},
                "candidate": {"variant": "匿名输出 B", "content_type": "markdown", "content": "样本口径：严格 PIT。FROZEN_B_BODY"},
                "comparison": {"sample_kind": "strict", "data_cutoff": "2026-12-15T19:00:00+08:00"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    frozen_before = hashlib.sha256(frozen.read_bytes()).hexdigest()

    # 旧格式公开发布条目也误标 strict（模拟历史错误产物）
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-12-15",
        "world_market_insight",
        "legacy_strict",
        {
            "feature_id": "world_market_insight",
            "profile": "world_market_insight",
            "report_date": "2026-12-15",
            "run_id": "legacy_strict",
            "baseline": {
                "variant": "旧链 Baseline",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。OLD_STRICT_A_BODY",
            },
            "candidate": {
                "variant": "新链 Candidate",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。OLD_STRICT_B_BODY",
            },
            "comparison": {
                "sample_kind": "strict",
                "strict_pair": True,
                "data_cutoff": "2026-12-15T19:00:00+08:00",
            },
        },
    )

    out = tmp_path / "released.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=private,
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = out.read_text(encoding="utf-8")
    stats = _extract_json_const(html, "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["locked"] is False
    assert stats["named_comparison_visible"] is True
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list)
    world = [d for d in data if d["feature_id"] == "world_market_insight"]
    assert len(world) == 1
    comp = world[0]["comparison"]
    assert comp["sample_kind"] == "reconstructed_post_hoc"
    assert comp["strict_pair"] is False
    for side_key in ("baseline", "candidate"):
        content = world[0][side_key]["content"]
        assert "样本口径：事后重建。" in content
        assert "严格 PIT" not in content
        assert "事后重建" in (world[0][side_key].get("html") or "")
    assert "样本口径：严格 PIT。" not in html
    assert "OLD_STRICT_A_BODY" in html and "OLD_STRICT_B_BODY" in html
    # 私有冻结原件未被读取入页，也未被改写
    assert "FROZEN_A_BODY" not in html and "FROZEN_B_BODY" not in html
    assert hashlib.sha256(frozen.read_bytes()).hexdigest() == frozen_before


def _write_six_formal_days(formal_root: Path) -> None:
    dates = [
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ]
    for date in dates:
        _write_formal_success(
            formal_root,
            date=date,
            state_rv=f"state_daily_row:{date}@v1#{date}T18:24:46.600990+08:00",
            payload_at=f"{date}T18:25:19.235463+08:00",
        )


def test_directory_only_legacy_world_archive_filtered_locked_and_corrected_unlocked(
    tmp_path: Path,
) -> None:
    """仅靠归档目录归属识别的旧档：锁分前过滤，解锁后校正标签。"""
    m4_root = tmp_path / "m4"
    formal_root = tmp_path / "formal"
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-12-15",
        "world_market_insight",
        "dir_only",
        {
            "baseline": {
                "variant": "旧链 Baseline",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。DIR_ONLY_A_BODY",
            },
            "candidate": {
                "variant": "新链 Candidate",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。DIR_ONLY_B_BODY",
            },
            "comparison": {
                "sample_kind": "strict",
                "strict_pair": True,
                "data_cutoff": "2026-12-15T19:00:00+08:00",
            },
        },
    )
    # 锁分前：目录归属在提取前命中，原始 HTML/DATA 无双侧正文
    locked_out = tmp_path / "dir-locked.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=locked_out,
        m4_archive_root=tmp_path / "m4-empty" / "archive",
        m4_private_root=tmp_path / "private",
    )
    locked_html = locked_out.read_text(encoding="utf-8")
    locked_data = _extract_json_const(locked_html, "DATA")
    assert isinstance(locked_data, list) and locked_data == []
    assert "DIR_ONLY_A_BODY" not in locked_html
    assert "DIR_ONLY_B_BODY" not in locked_html

    # 解锁后：目录归属补全 world_market_insight，旧 strict 降级为事后重建
    _write_six_formal_days(formal_root)
    for date in (
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ):
        _write_m4_manifest(m4_root, date=date, tag="qualified")
    unlocked_out = tmp_path / "dir-unlocked.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=unlocked_out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=tmp_path / "private",
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = unlocked_out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list) and len(data) == 1
    entry = data[0]
    assert entry["feature_id"] == "world_market_insight"
    assert entry["archive_profile"] == "world_market_insight"
    assert entry["comparison"]["sample_kind"] == "reconstructed_post_hoc"
    assert entry["comparison"]["strict_pair"] is False
    assert "样本口径：事后重建。DIR_ONLY_A_BODY" in entry["baseline"]["content"]
    assert "样本口径：事后重建。DIR_ONLY_B_BODY" in entry["candidate"]["content"]
    assert "样本口径：严格 PIT。" not in html


def test_release_gate_preserves_legit_rhythm_morning_strict_label(tmp_path: Path) -> None:
    """合法节奏盘前回放 strict 标签不被 M4 市场洞见 16:00 校正误降级。"""
    m4_root = tmp_path / "m4"
    formal_root = tmp_path / "formal"
    _write_six_formal_days(formal_root)
    for date in (
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ):
        _write_m4_manifest(m4_root, date=date, tag="qualified")
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-12-15",
        "world_rhythm_morning",
        "rhythm-legit",
        {
            "feature_id": "world_rhythm_morning",
            "profile": "world_rhythm_morning",
            "report_date": "2026-12-15",
            "slot": "pre",
            "run_id": "rhythm-legit",
            "baseline": {
                "variant": "匿名输出 A",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。同输入无引用。",
            },
            "candidate": {
                "variant": "匿名输出 B",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。同输入带引用。",
            },
            "comparison": {
                "sample_kind": "strict",
                "explanation_ref": {"schema": "rhythm.explanation_ref.v1", "judgment_id": "j1"},
                "reference_status": {"status": "attached", "reason": "", "detail": ""},
                "gaps": [],
            },
        },
    )
    out = tmp_path / "rhythm.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=tmp_path / "private",
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list) and len(data) == 1
    entry = data[0]
    assert entry["feature_id"] == "world_rhythm_morning"
    assert entry["comparison"]["sample_kind"] == "strict"
    assert "样本口径：严格 PIT。同输入带引用。" in entry["candidate"]["content"]
    assert "事后重建" not in entry["candidate"]["content"]


def test_m4_market_insight_strict_requires_same_date_tz_version_and_pre_cutoff_proof() -> None:
    """M4 市场洞见仅在四项条件同时满足时保留 strict 标签。"""
    rv = "state_daily_row:2026-12-15@v1#2026-12-15T15:50:00+08:00"
    base: dict[str, object] = {
        "feature_id": "world_market_insight",
        "profile": "world_market_insight",
        "report_date": "2026-12-15",
        "baseline": {
            "variant": "旧链 Baseline",
            "content_type": "markdown",
            "content": "样本口径：严格 PIT。A",
        },
        "candidate": {
            "variant": "新链 Candidate",
            "content_type": "markdown",
            "content": "样本口径：严格 PIT。B",
        },
        "comparison": {
            "sample_kind": "strict",
            "strict_pair": True,
            "data_cutoff": "2026-12-15T16:00:00+08:00",
            "row_version_id": rv,
            "payload_row_version_id": rv,
            "state_computed_at": "2026-12-15T15:50:00+08:00",
            "payload_computed_at": "2026-12-15T15:52:00+08:00",
            "archive_admission": {"same_row_version": True, "row_version_id": rv},
            "readability_proof_1600": {
                "cutoff": "16:00",
                "row_version_id": rv,
                "readable_at": "2026-12-15T15:55:00+08:00",
                "valid": True,
            },
        },
    }
    good = json.loads(json.dumps(base))
    shadow_console._sanitize_legacy_world_entry(good)
    assert good["comparison"]["sample_kind"] == "strict"
    assert "样本口径：严格 PIT。" in good["candidate"]["content"]

    bad_cases: list[tuple[str, dict[str, object]]] = []
    c = json.loads(json.dumps(base))
    c["report_date"] = "2026-12-16"
    bad_cases.append(("other_day", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["data_cutoff"] = "2026-12-15T16:00:00"
    bad_cases.append(("naive_no_tz", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["payload_row_version_id"] = "state_daily_row:2026-12-15@v1#other"
    c["comparison"]["archive_admission"] = {"same_row_version": False}
    bad_cases.append(("version_mismatch", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["readable_at"] = "2026-12-15T16:01:00+08:00"
    bad_cases.append(("proof_after_cutoff", c))
    c = json.loads(json.dumps(base))
    c["comparison"].pop("readability_proof_1600")
    bad_cases.append(("proof_missing", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["data_cutoff"] = "2026-12-15T19:00:00+08:00"
    bad_cases.append(("cutoff_1900", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["strict_pit_1600"] = {
        "cutoff": "16:00",
        "status": "failed",
        "reasons": ["acceptance_failed"],
    }
    bad_cases.append(("acceptance_failed", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["readable_at"] = "2026-12-15T15:51:00+08:00"
    bad_cases.append(("credential_before_payload_computed", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["readable_at"] = "2026-12-16T15:55:00+08:00"
    bad_cases.append(("credential_cross_day", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["data_cutoff"] = "not-a-time"
    bad_cases.append(("invalid_cutoff_time", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["readable_at"] = "2026-12-15T25:00:00+08:00"
    bad_cases.append(("invalid_readable_time", c))
    c = json.loads(json.dumps(base))
    c["comparison"].pop("payload_computed_at")
    bad_cases.append(("missing_payload_computed", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["state_computed_at"] = "2026-12-16T15:50:00+08:00"
    bad_cases.append(("computed_cross_day", c))
    late_version = "state_daily_row:2026-12-15@v1#2026-12-15T18:24:39+08:00"
    c = json.loads(json.dumps(base).replace(rv, late_version))
    bad_cases.append(("late_recomputation_with_old_read_time", c))
    for cutoff in ("16:00:01", "16:00:bad", "16:00:00.000001", 1600):
        c = json.loads(json.dumps(base))
        c["comparison"]["readability_proof_1600"]["cutoff"] = cutoff
        bad_cases.append((f"bad_cutoff_{cutoff}", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["valid"] = 0
    bad_cases.append(("non_boolean_validity", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["archive_admission"]["payload_row_version_id"] = late_version
    bad_cases.append(("nested_conflict", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["state_computed_at"] = "2026-12-15T15:51:00+08:00"
    bad_cases.append(("state_time_conflict", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["archive_admission"]["same_row_version"] = False
    bad_cases.append(("explicit_version_conflict", c))
    c = json.loads(json.dumps(base))
    c["comparison"]["readability_proof_1600"]["cutoff"] = "16:00:00"
    assert shadow_console._m4_strict_pit_verified(c, c["comparison"])
    for name, entry in bad_cases:
        comparison = entry["comparison"]
        candidate = entry["candidate"]
        assert isinstance(comparison, dict) and isinstance(candidate, dict)
        comparison["admission"] = "strict"
        shadow_console._sanitize_legacy_world_entry(entry)
        assert comparison["sample_kind"] == "reconstructed_post_hoc", name
        assert comparison["strict_pair"] is False, name
        assert "admission" not in comparison, name
        assert comparison["archive_admission_mode"] == "strict", name
        assert "样本口径：事后重建。" in candidate["content"], name


def test_unlocked_legacy_m4_entry_without_comparison_strips_strict_labels_and_renders(
    tmp_path: Path,
) -> None:
    """旧条目缺 comparison 时仍清理错误正文标签、补安全 comparison，页面继续渲染。"""
    m4_root = tmp_path / "m4"
    formal_root = tmp_path / "formal"
    _write_six_formal_days(formal_root)
    for date in (
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ):
        _write_m4_manifest(m4_root, date=date, tag="qualified")
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-12-15",
        "world_market_insight",
        "no-comparison",
        {
            "feature_id": "world_market_insight",
            "profile": "world_market_insight",
            "report_date": "2026-12-15",
            "run_id": "no-comparison",
            "baseline": {
                "variant": "旧链 Baseline",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。NO_CMP_A_BODY",
            },
            "candidate": {
                "variant": "新链 Candidate",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。NO_CMP_B_BODY",
            },
        },
    )
    _write(
        runs,
        "2026-12-15",
        "review",
        "normal-review",
        {
            "feature_id": "review",
            "profile": "review",
            "report_date": "2026-12-15",
            "run_id": "normal-review",
            "baseline": {"variant": "legacy_review", "markdown": "NORMAL_A_BODY"},
            "candidate": {"variant": "review_shadow_full", "markdown": "NORMAL_B_BODY"},
        },
    )
    out = tmp_path / "no-comparison.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=tmp_path / "private",
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list) and len(data) == 2
    world = [d for d in data if d["feature_id"] == "world_market_insight"][0]
    assert world["comparison"]["sample_kind"] == "reconstructed_post_hoc"
    assert world["comparison"]["strict_pair"] is False
    assert "样本口径：事后重建。NO_CMP_A_BODY" in world["baseline"]["content"]
    assert "样本口径：事后重建。NO_CMP_B_BODY" in world["candidate"]["content"]
    assert "样本口径：严格 PIT。" not in html
    assert "NORMAL_A_BODY" in html and "NORMAL_B_BODY" in html


def test_unlocked_m4_invalid_proof_cutoff_degrades_and_normal_card_renders(
    tmp_path: Path,
) -> None:
    """proof.cutoff 越界（25:00）应进入异常分支：该卡降级清旧标签，普通卡继续渲染。"""
    m4_root = tmp_path / "m4"
    formal_root = tmp_path / "formal"
    _write_six_formal_days(formal_root)
    for date in (
        "2026-12-15",
        "2026-12-16",
        "2026-12-17",
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
    ):
        _write_m4_manifest(m4_root, date=date, tag="qualified")
    rv = "state_daily_row:2026-12-15@v1#2026-12-15T15:50:00+08:00"
    runs = tmp_path / "runs"
    _write(
        runs,
        "2026-12-15",
        "world_market_insight",
        "bad-proof-cutoff",
        {
            "feature_id": "world_market_insight",
            "profile": "world_market_insight",
            "report_date": "2026-12-15",
            "run_id": "bad-proof-cutoff",
            "baseline": {
                "variant": "旧链 Baseline",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。BAD_CUTOFF_A_BODY",
            },
            "candidate": {
                "variant": "新链 Candidate",
                "content_type": "markdown",
                "content": "样本口径：严格 PIT。BAD_CUTOFF_B_BODY",
            },
            "comparison": {
                "sample_kind": "strict",
                "strict_pair": True,
                "data_cutoff": "2026-12-15T16:00:00+08:00",
                "row_version_id": rv,
                "payload_row_version_id": rv,
                "state_computed_at": "2026-12-15T15:50:00+08:00",
                "payload_computed_at": "2026-12-15T15:52:00+08:00",
                "readability_proof_1600": {
                    "cutoff": "25:00",
                    "row_version_id": rv,
                    "readable_at": "2026-12-15T15:55:00+08:00",
                    "valid": True,
                },
            },
        },
    )
    _write(
        runs,
        "2026-12-15",
        "review",
        "normal-card",
        {
            "feature_id": "review",
            "profile": "review",
            "report_date": "2026-12-15",
            "run_id": "normal-card",
            "baseline": {"variant": "legacy_review", "markdown": "NORMAL_CARD_A_BODY"},
            "candidate": {"variant": "review_shadow_full", "markdown": "NORMAL_CARD_B_BODY"},
        },
    )
    out = tmp_path / "bad-proof-cutoff.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
        m4_private_root=tmp_path / "private",
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = out.read_text(encoding="utf-8")
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list) and len(data) == 2
    world = [d for d in data if d["feature_id"] == "world_market_insight"][0]
    assert world["comparison"]["sample_kind"] == "reconstructed_post_hoc"
    assert world["comparison"]["strict_pair"] is False
    assert "样本口径：事后重建。BAD_CUTOFF_A_BODY" in world["baseline"]["content"]
    assert "样本口径：事后重建。BAD_CUTOFF_B_BODY" in world["candidate"]["content"]
    assert "样本口径：严格 PIT。" not in html
    assert "NORMAL_CARD_A_BODY" in html and "NORMAL_CARD_B_BODY" in html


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


def test_refresh_locked_shows_only_formal_status(tmp_path: Path) -> None:
    """锁分前共享页只显示正式样本的采集/准入状态，不暴露 rejected/哈希/路径等细节。"""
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
    assert stats["locked"] is True
    assert stats["formal_count"] == 1
    assert "formal_day_count" in stats
    display = _extract_json_const(html, "M4_DATA")
    assert isinstance(display, list)
    assert display == [
        {
            "trade_date": "2026-12-14",
            "capture_status": "captured",
            "admission_status": "qualified",
            "read_at": "2026-12-14T18:30:12.123456+08:00",
        }
    ]
    assert "锁分前" in html
    # 非正式样本细节/哈希/拒绝原因不进入公开 HTML
    assert "2026-12-14T19:00:01.000000+08:00" not in html
    assert "read_after_cutoff" not in html
    assert "archive_write_failed" not in html
    assert "a" * 64 not in html
    assert "state_daily_row:2026-12-14@v1" not in html


def test_formal_count_by_independent_trading_day(tmp_path: Path) -> None:
    """qualified 不计正式；formal 进度按独立交易日计数，同日多份 formal 只算 1 天并只取首对。"""
    m4_root = tmp_path / "m4"
    _write_m4_manifest(m4_root, tag="qualified")
    formal_root = tmp_path / "formal"
    _write_formal_success(
        formal_root,
        state_rv="state_daily_row:2026-12-14@v1#2026-12-14T18:24:46.600990+08:00",
    )
    # 同日第二份 formal 成功：不计第二天
    _write_formal_success(
        formal_root,
        date="2026-12-14",
        state_rv="rv-later",
        payload_at="2026-12-14T18:40:00.000000+08:00",
    )
    out = tmp_path / "console.html"
    shadow_console.refresh_shadow_console(
        runs_dir=tmp_path / "runs",
        out_path=out,
        m4_archive_root=m4_root,
        formal_results_dirs=[formal_root],
    )
    stats = _extract_json_const(out.read_text(encoding="utf-8"), "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["formal_count"] == 1
    display = _extract_json_const(out.read_text(encoding="utf-8"), "M4_DATA")
    assert isinstance(display, list) and len(display) == 1

    # 未 formal 成功时正式样本为 0；qualified 只作可准入
    out2 = tmp_path / "console2.html"
    shadow_console.refresh_shadow_console(
        runs_dir=tmp_path / "runs",
        out_path=out2,
        m4_archive_root=m4_root,
        formal_results_dirs=[],
    )
    stats2 = _extract_json_const(out2.read_text(encoding="utf-8"), "M4_STATS")
    assert isinstance(stats2, dict)
    assert stats2["formal_count"] == 0


def _write_six_formal_days(formal_root: Path) -> None:
    for i in range(1, 7):
        date = f"2026-12-0{i}"
        _write_formal_success(
            formal_root,
            date=date,
            state_rv=f"state_daily_row:{date}@v1#{date}T18:24:46+08:00",
            payload_at=f"{date}T18:25:19.235463+08:00",
        )


def _write_world_model_runs(runs: Path) -> None:
    for idx, kind in enumerate(("strict", "reconstructed_post_hoc", "synthetic"), start=1):
        version = f"state_daily_row:2026-12-0{idx}@v1#2026-12-0{idx}T15:50:00+08:00"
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
                "comparison": {
                    "sample_kind": kind,
                    **(
                        {
                            "data_cutoff": f"2026-12-0{idx}T16:00:00+08:00",
                            "row_version_id": version,
                            "payload_row_version_id": version,
                            "state_computed_at": f"2026-12-0{idx}T15:50:00+08:00",
                            "payload_computed_at": f"2026-12-0{idx}T15:52:00+08:00",
                            "readability_proof_1600": {
                                "cutoff": "16:00",
                                "row_version_id": version,
                                "readable_at": f"2026-12-0{idx}T15:55:00+08:00",
                                "valid": True,
                            },
                        }
                        if kind == "strict"
                        else {}
                    ),
                    "rows": [
                        {
                            "question": "Q1",
                            "shadow_status": "confirmed",
                            "consistency": "consistent",
                            "shadow_missing": [],
                        }
                    ],
                },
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


def test_named_comparison_requires_six_days_scoring_locked_and_unblind(tmp_path: Path) -> None:
    runs = tmp_path / "runs"
    _write_world_model_runs(runs)
    formal_root = tmp_path / "formal"
    # 仅 5 个交易日：即使锁分+揭盲确认也无具名对照
    for i in range(1, 6):
        date = f"2026-12-0{i}"
        _write_formal_success(
            formal_root,
            date=date,
            state_rv=f"state_daily_row:{date}@v1#{date}T18:24:46+08:00",
            payload_at=f"{date}T18:25:19.235463+08:00",
        )
    out_locked = tmp_path / "console-locked.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out_locked,
        formal_results_dirs=[formal_root],
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html_locked = out_locked.read_text(encoding="utf-8")
    data_locked = _extract_json_const(html_locked, "DATA")
    assert isinstance(data_locked, list) and data_locked == []
    assert "缺口甲" not in html_locked
    assert "rhythm-ref" not in html_locked
    stats_locked = _extract_json_const(html_locked, "M4_STATS")
    assert isinstance(stats_locked, dict)
    assert stats_locked["locked"] is True
    assert stats_locked["formal_count"] == 5
    assert stats_locked["anonymous_package_ready"] is False
    assert stats_locked["named_comparison_visible"] is False

    # 补足第 6 个独立交易日：满六日可发匿名包，但未标锁分 / 未确认揭盲仍无具名对照
    _write_formal_success(
        formal_root,
        date="2026-12-06",
        state_rv="state_daily_row:2026-12-06@v1#2026-12-06T18:24:46+08:00",
        payload_at="2026-12-06T18:25:19.235463+08:00",
    )
    for label, locked_flag, unblind_flag in (
        ("not-locked", False, True),
        ("not-unblinded", True, False),
        ("default", False, False),
    ):
        out_phase = tmp_path / f"console-{label}.html"
        shadow_console.refresh_shadow_console(
            runs_dir=runs,
            out_path=out_phase,
            formal_results_dirs=[formal_root],
            scoring_locked=locked_flag,
            unblind_confirmed=unblind_flag,
        )
        html_phase = out_phase.read_text(encoding="utf-8")
        data_phase = _extract_json_const(html_phase, "DATA")
        assert isinstance(data_phase, list) and data_phase == []
        assert "缺口甲" not in html_phase
        stats_phase = _extract_json_const(html_phase, "M4_STATS")
        assert isinstance(stats_phase, dict)
        assert stats_phase["anonymous_package_ready"] is True
        assert stats_phase["locked"] is True
        assert stats_phase["named_comparison_visible"] is False

    # 满六日 + 评分锁定 + 组长确认揭盲 → 才发布具名对照
    out_unlocked = tmp_path / "console-unlocked.html"
    shadow_console.refresh_shadow_console(
        runs_dir=runs,
        out_path=out_unlocked,
        formal_results_dirs=[formal_root],
        scoring_locked=True,
        unblind_confirmed=True,
    )
    html = out_unlocked.read_text(encoding="utf-8")
    stats = _extract_json_const(html, "M4_STATS")
    assert isinstance(stats, dict)
    assert stats["locked"] is False
    assert stats["formal_count"] == 6
    assert stats["anonymous_package_ready"] is True
    assert stats["named_comparison_visible"] is True
    data = _extract_json_const(html, "DATA")
    assert isinstance(data, list)
    kinds = {d["comparison"]["sample_kind"] for d in data if d.get("comparison")}
    assert {"strict", "reconstructed_post_hoc", "synthetic"} <= kinds
    assert "严格 PIT" in html and "事后重建" in html and "构造样本" in html
    assert "rhythm.explanation_ref.v1" in html
    assert "缺口甲" in html
    assert "reference_status" in html
    assert "解释性引用对照" in html
    assert "可准入样本数" in html
