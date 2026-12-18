"""任务 7 Task 5：历史回放脚本与服务器全链回放脚本单测。

覆盖：
- ``scripts/replay_review_chain.py``：日期配对/跳过、深度分布统计（fact/mechanism/flow）、
  TB-1/2/4/5 校验、Markdown/JSON/节点证据/sample 生成、违规非零退出码；
- ``scripts/replay_review_full_chain.py``：``load_snapshot`` / ``check_five_questions`` /
  ``assert_five_questions`` / ``main`` 注入 stub runner 落盘（不触发真实 LLM/网络）。

fixtures 位于 ``tests/fixtures/task7/``（3 个构造日期 + 1 个缺 facts 日期，最小 JSON）。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts import replay_review_chain as replay_chain
from scripts import replay_review_full_chain as full_chain

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "task7"
RUNS_DIR = FIXTURES / "runs"
FACTS_DIR = FIXTURES / "facts"


# ============================================================================
# replay_review_chain.py
# ============================================================================


def test_discover_run_dates_and_select_archive() -> None:
    discovered = replay_chain.discover_run_dates(RUNS_DIR)
    assert sorted(discovered) == ["2026-07-14", "2026-07-15", "2026-07-16", "2026-07-17"]
    selected = replay_chain.select_run_archive(discovered["2026-07-17"])
    assert selected is not None
    assert selected.candidate_status == "valid"
    assert selected.candidate_trace is not None
    assert len(selected.ledger_rows) == 2
    assert selected.baseline_trace.primary_chain_id == "domestic_macro_policy"


def test_run_replay_pairs_dates_computes_depth_distribution_and_skips_missing_facts() -> None:
    outcome = replay_chain.run_replay(
        runs_dir=RUNS_DIR,
        facts_dir=FACTS_DIR,
        limit=12,
        min_samples=3,
    )

    assert outcome.sample_count == 3
    assert [sample.date for sample in outcome.samples] == [
        "2026-07-15",
        "2026-07-16",
        "2026-07-17",
    ]
    assert outcome.distribution == {"fact": 1, "mechanism": 1, "flow": 1}
    assert outcome.candidate_distribution["flow"] == 1
    assert outcome.candidate_distribution["mechanism"] == 1
    assert outcome.violations == []

    # 缺 facts 的 07-14 被跳过并记录原因，不拿别日顶替
    assert len(outcome.skipped) == 1
    skipped = outcome.skipped[0]
    assert skipped["date"] == "2026-07-14"
    assert "facts" in str(skipped["reason"])

    by_date = {sample.date: sample for sample in outcome.samples}
    fact_summary = by_date["2026-07-16"].summary
    assert fact_summary["depth"] == "fact"
    assert fact_summary["chain_length"] < 3
    assert fact_summary["self_assessed"] is False
    mechanism_summary = by_date["2026-07-17"].summary
    assert mechanism_summary["depth"] == "mechanism"
    assert mechanism_summary["self_assessed"] is False
    flow_summary = by_date["2026-07-15"].summary
    assert flow_summary["depth"] == "flow"
    assert flow_summary["self_assessed"] is True
    assert flow_summary["keyword_hit"] is True

    # 每个样本都通过 TB-1/2/4/5 + V1–V19
    for sample in outcome.samples:
        validation = sample.summary["validation"]
        assert validation["ok"] is True, validation
        assert validation["tb1"] and validation["tb2"] and validation["tb4"] and validation["tb5"]
        assert validation["v1_v19"] is True

    # 跨期溯源：3 个日期始终可算（同序列 insufficient 样本不足时 unclear 也算产出）
    assert outcome.sample is not None
    assert outcome.sample.summary["cross_period_label"] in {"unclear", "temporary", "trend"}


def test_run_replay_violations_for_insufficient_samples_and_all_fact(tmp_path: Path) -> None:
    outcome = replay_chain.run_replay(
        runs_dir=RUNS_DIR,
        facts_dir=FACTS_DIR,
        limit=12,
        min_samples=10,
    )
    assert outcome.sample_count == 3
    assert any("有效样本数 3 < 要求的最小样本数 10" in v for v in outcome.violations)

    # 只有 fact 样本（用 limit=1 取到 07-17? 日期升序最近 1 个是 07-17 mechanism）；
    # 直接构造全 fact：只放 07-16 单日 runs 目录
    only_fact_runs = tmp_path / "runs"
    src = RUNS_DIR / "2026-07-16" / "review" / "review_2026-07-16_fixture.json"
    dst_dir = only_fact_runs / "2026-07-16" / "review"
    dst_dir.mkdir(parents=True)
    (dst_dir / src.name).write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    all_fact = replay_chain.run_replay(
        runs_dir=only_fact_runs,
        facts_dir=FACTS_DIR,
        limit=12,
        min_samples=1,
    )
    assert all_fact.distribution == {"fact": 1, "mechanism": 0, "flow": 0}
    assert any("全部 1 个样本均为 fact" in v for v in all_fact.violations)


def test_validate_five_questions_detects_tb_violations() -> None:
    outcome = replay_chain.run_replay(
        runs_dir=RUNS_DIR, facts_dir=FACTS_DIR, limit=12, min_samples=3
    )
    assert outcome.sample is not None
    payload = copy.deepcopy(outcome.sample.payload)

    # TB-2：Q3 missing 缺机器码
    broken = copy.deepcopy(payload)
    for item in broken["questions_view"]:
        if item["key"] == "expectation":
            item["missing"] = []
    result = replay_chain.validate_five_questions(broken, str(broken["date"]))
    assert result["ok"] is False
    assert result["tb2"] is False
    assert any("official_release_proof_unavailable" in f for f in result["failures"])

    # TB-5：Q4 精确百分比
    broken_price = copy.deepcopy(payload)
    for item in broken_price["questions_view"]:
        if item["key"] == "pricing":
            item["pricing"]["priced_in"] = "价格已反映 70% 的降息预期"
    result = replay_chain.validate_five_questions(broken_price, str(broken_price["date"]))
    assert result["ok"] is False
    assert result["tb5"] is False

    # TB-4：flow 链不足 3 环
    broken_chain = copy.deepcopy(payload)
    for item in broken_chain["questions_view"]:
        if item["key"] == "transmission":
            item["transmission_depth"] = {
                "depth": "flow",
                "self_assessed": True,
                "chain": ["环1", "环2"],
            }
    result = replay_chain.validate_five_questions(broken_chain, str(broken_chain["date"]))
    assert result["ok"] is False
    assert result["tb4"] is False


def test_main_generates_md_json_node_evidence_and_sample(tmp_path: Path) -> None:
    md_out = tmp_path / "report.md"
    node_out = tmp_path / "nodes.json"
    sample_out = tmp_path / "sample.json"
    json_out = tmp_path / "report.json"
    code = replay_chain.main(
        [
            "--runs-dir",
            str(RUNS_DIR),
            "--facts-dir",
            str(FACTS_DIR),
            "--limit",
            "12",
            "--min-samples",
            "3",
            "--md-out",
            str(md_out),
            "--node-evidence-out",
            str(node_out),
            "--sample-out",
            str(sample_out),
            "--json-out",
            str(json_out),
        ]
    )
    assert code == 0
    assert md_out.exists() and node_out.exists() and sample_out.exists() and json_out.exists()

    md = md_out.read_text(encoding="utf-8")
    assert "历史研判深度分布报告" in md
    assert "| fact |" in md and "| mechanism |" in md and "| flow |" in md
    assert "TB-1" in md and "TB-2" in md and "TB-4" in md and "TB-5" in md
    assert "2026-07-14" in md  # 跳过原因
    assert "诚实说明" in md
    # 措辞不得把「非全 fact / 非全 flow」说成满足 TB-6 分布要求
    assert "机械通过" in md
    assert "人工复核" in md
    assert "满足 TB-6 分布要求" not in md

    report = json.loads(json_out.read_text(encoding="utf-8"))
    assert report["sample_count"] == 3
    assert report["distribution"] == {"fact": 1, "mechanism": 1, "flow": 1}
    assert {sample["date"] for sample in report["samples"]} == {
        "2026-07-15",
        "2026-07-16",
        "2026-07-17",
    }

    nodes = json.loads(node_out.read_text(encoding="utf-8"))
    assert len(nodes["nodes"]) == 15
    assert [node["id"] for node in nodes["nodes"]] == [f"{i:02d}" for i in range(1, 16)]
    by_id = {node["id"]: node for node in nodes["nodes"]}
    assert by_id["01"]["status"] == "verified"
    assert by_id["02"]["status"] == "verified"
    assert by_id["04"]["status"] == "partial"
    assert by_id["06"]["status"] == "partial"
    assert by_id["07"]["status"] == "partial"
    assert by_id["09"]["status"] == "partial"
    assert by_id["13"]["status"] == "not_verified"
    assert by_id["15"]["status"] == "verified"
    for node in nodes["nodes"]:
        assert {"id", "name", "status", "evidence", "notes"} <= set(node)

    sample = json.loads(sample_out.read_text(encoding="utf-8"))
    assert sample["schema_version"] == "five_questions.v1"
    assert [item["key"] for item in sample["questions_view"]] == [
        "world_change",
        "transmission",
        "expectation",
        "pricing",
        "regime_break",
    ]
    assert "judgment" in sample and "claims" in sample and "sources" in sample
    assert "conflicts" in sample and "cross_period" in sample


def test_markdown_report_flow_zero_wording_is_honest() -> None:
    outcome = replay_chain.run_replay(
        runs_dir=RUNS_DIR, facts_dir=FACTS_DIR, limit=12, min_samples=3
    )
    outcome.distribution = {"fact": 0, "mechanism": outcome.sample_count, "flow": 0}
    md = replay_chain.build_markdown_report(outcome, generated_at="2026-12-19")
    assert "满足 TB-6 分布要求" not in md
    assert "机械通过" in md
    assert "人工复核" in md
    assert "flow=0 因历史 baseline 无模型自评字段" in md
    assert "真实 LLM 日验证" in md


def test_main_default_fail_on_violation_returns_nonzero(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = replay_chain.main(
        [
            "--runs-dir",
            str(RUNS_DIR),
            "--facts-dir",
            str(FACTS_DIR),
            "--limit",
            "12",
            "--md-out",
            str(out / "md.md"),
            "--node-evidence-out",
            str(out / "nodes.json"),
            "--sample-out",
            str(out / "sample.json"),
        ]
    )
    assert code == 1
    # 报告仍落盘，写明违规根因
    md = (out / "md.md").read_text(encoding="utf-8")
    assert "有效样本数 3 < 要求的最小样本数 10" in md


def test_main_tb_violation_returns_nonzero_and_no_fail_flag_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_build = replay_chain.build_five_questions_payload

    def broken_build(*args: object, **kwargs: object) -> dict[str, object]:
        payload = real_build(*args, **kwargs)  # type: ignore[arg-type]
        for item in payload["questions_view"]:
            if isinstance(item, dict) and item.get("key") == "expectation":
                item["missing"] = []
        return payload

    monkeypatch.setattr(replay_chain, "build_five_questions_payload", broken_build)
    out = tmp_path / "tb_fail"
    code = replay_chain.main(
        [
            "--runs-dir",
            str(RUNS_DIR),
            "--facts-dir",
            str(FACTS_DIR),
            "--min-samples",
            "3",
            "--md-out",
            str(out / "md.md"),
            "--node-evidence-out",
            str(out / "nodes.json"),
            "--sample-out",
            str(out / "sample.json"),
        ]
    )
    assert code == 1
    md = (out / "md.md").read_text(encoding="utf-8")
    assert "TB-2" in md
    assert "official_release_proof_unavailable" in md

    out2 = tmp_path / "no_fail"
    code2 = replay_chain.main(
        [
            "--runs-dir",
            str(RUNS_DIR),
            "--facts-dir",
            str(FACTS_DIR),
            "--min-samples",
            "3",
            "--no-fail-on-violation",
            "--md-out",
            str(out2 / "md.md"),
            "--node-evidence-out",
            str(out2 / "nodes.json"),
            "--sample-out",
            str(out2 / "sample.json"),
        ]
    )
    assert code2 == 0


# ============================================================================
# replay_review_full_chain.py
# ============================================================================


def _fixture_payload_and_trace() -> tuple[dict[str, object], dict[str, object]]:
    from aistock_agent.domain.top_level.review_adapter import build_five_questions_payload
    from aistock_agent.schemas.market_trace import MarketTraceResult

    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    run_path = RUNS_DIR / "2026-07-17" / "review" / "review_2026-07-17_fixture.json"
    archive = json.loads(run_path.read_text(encoding="utf-8"))
    trace_dict = archive["baseline"]["content"]["trace"]
    trace = MarketTraceResult.model_validate(trace_dict)
    payload = build_five_questions_payload(
        trace, snapshot, report_date="2026-07-17", parent_judgment_ids=[]
    )
    return payload, trace_dict


def test_forced_env_keeps_main_chain_flags_off() -> None:
    assert full_chain.FORCED_ENV == {
        "REVIEW_SHADOW_FULL_CHAIN": "true",
        "REVIEW_RESEARCH_SHADOW": "true",
        "REVIEW_SHADOW_FULL_REPORT": "true",
        "REVIEW_ON_DEMAND_SEARCH": "false",
        "REVIEW_SUFFICIENCY_GATE_ENABLED": "false",
        "REVIEW_V4_ENHANCEMENT": "false",
        "REVIEW_LOCAL_REVISION": "false",
        "REVIEW_COLLABORATION_ENABLED": "false",
    }
    assert "PREDICTION_FORESIGHT_ENABLED" not in full_chain.FORCED_ENV


def test_load_snapshot_picks_same_day_detected_and_rejects_mismatch(tmp_path: Path) -> None:
    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    assert snapshot.trade_date == "2026-07-17"
    assert snapshot.phenomenon_discovery.status == "detected"

    with pytest.raises(FileNotFoundError):
        full_chain.load_snapshot("2026-07-14", facts_dir=FACTS_DIR)

    wrong_date_file = FACTS_DIR / "trace-quick-20260717-20260717T073000000000Z-facts.json"
    with pytest.raises(ValueError, match="不一致"):
        full_chain.load_snapshot(
            "2026-07-16", facts_file=wrong_date_file, facts_dir=FACTS_DIR
        )


def test_check_and_assert_five_questions() -> None:
    payload, _trace = _fixture_payload_and_trace()
    checks = full_chain.check_five_questions(payload, expect_date="2026-07-17")
    assert checks["ok"] is True, checks["failures"]
    assert checks["q3_missing_has_code"] is True
    assert checks["q4_statements_non_empty"] is True
    assert checks["q4_no_precise_percentage"] is True
    assert checks["q_status"] == {
        "world_change": "hypothesis",
        "transmission": "hypothesis",
        "expectation": "insufficient",
        "pricing": "hypothesis",
        "regime_break": "insufficient",
    }
    assert checks["transmission_depth"]["depth"] in {"fact", "mechanism", "flow"}
    assert full_chain.assert_five_questions(payload, expect_date="2026-07-17")["ok"] is True

    broken = copy.deepcopy(payload)
    for item in broken["questions_view"]:
        if item["key"] == "expectation":
            item["missing"] = []
    broken_checks = full_chain.check_five_questions(broken, expect_date="2026-07-17")
    assert broken_checks["ok"] is False
    assert broken_checks["q3_missing_has_code"] is False
    with pytest.raises(AssertionError, match="TB-2"):
        full_chain.assert_five_questions(broken, expect_date="2026-07-17")

    missing_checks = full_chain.check_five_questions(None, expect_date="2026-07-17")
    assert missing_checks["ok"] is False


@pytest.mark.asyncio
async def test_run_replay_with_review_initializes_and_closes_http_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回放默认执行器必须在 run_review(persist=False) 前 init HttpClientPool，结束后 close。"""
    from aistock_agent.agents.workers import review as review_module
    from aistock_agent.common.http_client import HttpClientPool
    from aistock_agent.config import settings

    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    events: list[str] = []
    fake_result = object()

    async def fake_run_review(**kwargs: object) -> object:
        events.append("run_review")
        assert kwargs["persist"] is False
        assert kwargs["snapshot_override"] is snapshot
        return fake_result

    async def fake_init(*, timeout: float = 10.0) -> None:
        events.append("init")
        assert timeout == settings.http_timeout_seconds

    async def fake_close() -> None:
        events.append("close")

    monkeypatch.setattr(review_module, "run_review", fake_run_review)
    monkeypatch.setattr(HttpClientPool, "init", fake_init)
    monkeypatch.setattr(HttpClientPool, "close", fake_close)

    result = await full_chain.run_replay_with_review("2026-07-17", snapshot)

    assert result is fake_result
    assert events == ["init", "run_review", "close"]


@pytest.mark.asyncio
async def test_run_replay_with_review_closes_http_pool_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from aistock_agent.agents.workers import review as review_module
    from aistock_agent.common.http_client import HttpClientPool

    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    events: list[str] = []

    async def broken_run_review(**kwargs: object) -> object:
        events.append("run_review")
        raise RuntimeError("replay boom")

    async def fake_init(*, timeout: float = 10.0) -> None:
        events.append("init")

    async def fake_close() -> None:
        events.append("close")

    monkeypatch.setattr(review_module, "run_review", broken_run_review)
    monkeypatch.setattr(HttpClientPool, "init", fake_init)
    monkeypatch.setattr(HttpClientPool, "close", fake_close)

    with pytest.raises(RuntimeError, match="replay boom"):
        await full_chain.run_replay_with_review("2026-07-17", snapshot)

    assert events == ["init", "run_review", "close"]


def test_main_with_injected_runner_writes_outputs_without_network(tmp_path: Path) -> None:
    from aistock_agent.agents.workers.review import ReviewRunResult

    payload, trace_dict = _fixture_payload_and_trace()
    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    stub_result = ReviewRunResult(
        status="ok",
        report_date="2026-07-17",
        snapshot_kind="quick",
        trace_id="stub-001",
        markdown="# A股收盘溯源｜2026-07-17\n",
        five_questions=payload,
        trace=trace_dict,
        snapshot=snapshot.model_dump(mode="json"),
        shadow_audit={
            "shadow_status": "valid",
            "gap_rounds": 1,
            "sufficiency_passed": True,
            "stop_check": {"passed": True, "checked": 1, "failures": [], "downgrade_hint": ""},
            "stop_check_passed": True,
            "writer_applied": True,
            "revision_events": 2,
            "refutation_overall": "upheld",
            "collaboration": "tier1",
        },
        refutation={"overall_verdict": "upheld", "coverage": {"admitted": 2}},
        ledger_entries=3,
        tokens={"baseline": {"prompt": 10, "completion": 20, "total": 30}},
    )
    runner = AsyncMock(return_value=stub_result)
    out_dir = tmp_path / "rerun"
    code = full_chain.main(
        [
            "--date",
            "2026-07-17",
            "--facts-dir",
            str(FACTS_DIR),
            "--out-dir",
            str(out_dir),
        ],
        runner=runner,
        configure=False,
    )
    assert code == 0
    runner.assert_awaited_once()

    for name in (
        "baseline_markdown.md",
        "snapshot.json",
        "trace.json",
        "five_questions.json",
        "shadow_audit.json",
        "refutation.json",
        "summary.json",
    ):
        assert (out_dir / name).exists(), name

    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["date"] == "2026-07-17"
    assert summary["status"] == "ok"
    assert summary["five_questions_check"]["ok"] is True
    assert summary["q3_missing_has_official_code"] is True
    assert summary["q4_statements_non_empty"] is True
    assert summary["q4_no_precise_percentage"] is True
    assert summary["candidate_valid"] is True
    assert summary["gap_rounds"] == 1
    assert summary["stop_check"] == {
        "passed": True,
        "checked": 1,
        "failures": [],
        "downgrade_hint": "",
    }
    assert summary["writer_applied"] is True
    assert summary["revision_events"] == 2
    assert summary["refutation_present"] is True
    assert "未写生产" in str(summary["note"])
    assert summary["tokens"] == {"baseline": {"prompt": 10, "completion": 20, "total": 30}}

    written_five = json.loads((out_dir / "five_questions.json").read_text(encoding="utf-8"))
    assert written_five["schema_version"] == "five_questions.v1"


def test_main_fails_when_five_questions_invalid(tmp_path: Path) -> None:
    from aistock_agent.agents.workers.review import ReviewRunResult

    payload, trace_dict = _fixture_payload_and_trace()
    broken = copy.deepcopy(payload)
    for item in broken["questions_view"]:
        if item["key"] == "expectation":
            item["missing"] = []
    snapshot = full_chain.load_snapshot("2026-07-17", facts_dir=FACTS_DIR)
    stub_result = ReviewRunResult(
        status="ok",
        report_date="2026-07-17",
        snapshot_kind="quick",
        trace_id="stub-002",
        markdown="# md",
        five_questions=broken,
        trace=trace_dict,
        snapshot=snapshot.model_dump(mode="json"),
        shadow_audit=None,
        refutation=None,
        ledger_entries=0,
        tokens=None,
    )
    out_dir = tmp_path / "rerun-bad"
    code = full_chain.main(
        [
            "--date",
            "2026-07-17",
            "--facts-dir",
            str(FACTS_DIR),
            "--out-dir",
            str(out_dir),
        ],
        runner=AsyncMock(return_value=stub_result),
        configure=False,
    )
    assert code == 1
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["five_questions_check"]["ok"] is False
    assert summary["candidate_valid"] is False
    assert not (out_dir / "refutation.json").exists()
