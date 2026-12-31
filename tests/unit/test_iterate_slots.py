"""iterate 三时段（晨报/午报/晚报）迭代分析单测（任务 3，2026-12-14）。

覆盖：
- 三时段就绪：by_slot 三项齐全（status/scorecard/analysis/suggestions），
  cross_slot.hit_rate_trend 三个点，建议 target 按时段归属；
- 任一时段未就绪：该时段仅 status=not_ready（不带 scorecard，未就绪 ≠ 0 分），
  其余时段照常出结果，cross_slot 只含就绪时段；
- 全部未就绪：返回 skip，不归档；
- TF-7：晨报沿用既有快照，hit_rate / new_coverage_rate 与改前一致（0.25 / 0.9）；
- 午/晚报复用同一套板块匹配与四维阈值判据；
- 无快照时晨报回退 DB 成品同口径现算；
- trigger_iterate.load_env_files 加载 .env / .env.production 且不覆盖已有变量。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from aistock_agent.utils.brief_contract import build_iterate_brief_summary
from aistock_agent.verification import iterate_analyzer as analyzer

REPORT_DATE = "2026-12-10"
_MORNING_FILE = "docs/agent-outputs/morning/2026-12-10-0820-morning.md"
_REVIEW_FILE = "docs/agent-outputs/review/2026-12-10-1530-review.md"

MORNING_MD = (
    "## 焦点板块\n"
    "<!--SECTOR_LIST_START-->\n"
    "- 半导体设备\n"
    "- 存储芯片\n"
    "<!--SECTOR_LIST_END-->\n"
)

REVIEW_MD = (
    "## 复盘\n"
    "<!--SECTOR_LIST_START-->\n"
    "- 半导体设备\n"
    "- 存储芯片\n"
    "- 乳业\n"
    "<!--SECTOR_LIST_END-->\n"
)

SNAPSHOT_1210: dict[str, object] = {
    "date": REPORT_DATE,
    "morning_file": _MORNING_FILE,
    "review_file": _REVIEW_FILE,
    "dimension_1_coverage": {
        "overlap_hits": ["半导体设备"],
        "missing_in_morning": ["乳业", "白酒", "免税店"],
        "over_focused": ["大消费"],
        "hit_rate": 0.25,
        "new_coverage_rate": 0.9,
    },
    "dimension_2_direction": {
        "sectors": {},
        "direction_accuracy": 0.7,
        "mean_deviation": 1.0,
        "abs_mean_deviation": 1.0,
    },
    "dimension_3_attribution": {"sectors": {}, "attribution_match_rate": 0.6},
    "dimension_4_sentiment": {"morning_sentiment": 0.1, "review_sentiment": 0.1, "bias": 0.05},
}

ROLLING: dict[str, object] = {
    "ma5": {},
    "ma10": {"mean_deviation": 0.9, "sentiment_bias": 0.05},
    "ma20": {"mean_deviation": 0.5, "sentiment_bias": 0.10},
}

# 午/晚报 LLM 四维评估桩：维度 2/3/4 均不触发阈值
DIM234: dict[str, object] = {
    "dimension_2": {
        "sectors": {},
        "direction_accuracy": 0.7,
        "mean_deviation": 0.5,
        "abs_mean_deviation": 0.5,
    },
    "dimension_3": {"sectors": {}, "attribution_match_rate": 0.6},
    "dimension_4": {"morning_sentiment": 0.1, "review_sentiment": 0.1, "bias": 0.05},
    "new_aliases": {},
}

MIDDAY_CONTENT: dict[str, object] = {
    "display_report": {
        "summary": "上午半导体设备走强，存储芯片活跃",
        "details": "## 上午回顾\n半导体设备领涨，存储芯片活跃，光伏反弹。",
        "stocks": [],
        "risks": [],
    },
    "podcast_brief": "",
    "schema_version": "2.1",
}

EVENING_CONTENT: dict[str, object] = {
    "schema_version": "brief.v1",
    "brief_type": "evening",
    "as_of": f"{REPORT_DATE}T00:00:00+08:00",
    "items": [
        {
            "title": "归因结论",
            "conclusion": "今日市场主因是半导体设备走强，存储芯片活跃，光伏反弹",
        }
    ],
    "degraded": False,
    "missing_sources": [],
}

REVIEW_CONTENT: dict[str, object] = {
    "market_trace": {
        "trace": {"attribution_summary": "今日市场主因是半导体设备走强"},
        "snapshot": {
            "a_share": {
                "sectors": {
                    "top_gainers": [
                        {"name": "半导体设备", "pct_change": 3.1},
                        {"name": "存储芯片", "pct_change": 2.2},
                    ],
                    "top_losers": [{"name": "乳业", "pct_change": -1.0}],
                }
            }
        },
    }
}

MORNING_LLM_PAYLOAD: dict[str, object] = {
    "date": REPORT_DATE,
    "status": "alert",
    "triggered_dimensions": ["dimension_1"],
    "analysis": {"dimension_1": {"summary": "板块覆盖偏差", "root_cause": "粒度错配"}},
    "optimization_suggestions": [
        {
            "target": "morning_prompt",
            "suggestion": "主题下沉到子板块",
            "priority": "high",
            "dimension": "dimension_1",
        }
    ],
}


def _report(report_type: str, report_id: int, content: dict[str, object]) -> dict[str, object]:
    return {
        "id": report_id,
        "report_type": report_type,
        "status": "completed",
        "data_source": f"{report_type}_source",
        "created_at": "2026-12-10T17:00:00+08:00",
        "content": content,
    }


def _node_api(responses: dict[str, dict[str, object] | None]) -> MagicMock:
    async def _get(report_type: str, report_date: str, user_id: str | None = None):
        return responses.get(report_type)

    api = MagicMock()
    api.get_analysis_report_quiet = AsyncMock(side_effect=_get)
    return api


def _excerpt(path: str) -> str:
    if not isinstance(path, str):
        return ""
    if "review" in path:
        return REVIEW_MD
    if "morning" in path:
        return MORNING_MD
    return ""


@pytest.mark.asyncio
async def test_analyze_three_slots_ready() -> None:
    node = _node_api(
        {
            "morning": _report("morning", 101, MIDDAY_CONTENT),
            "midday": _report("midday", 102, MIDDAY_CONTENT),
            "brief_evening": _report("brief_evening", 103, EVENING_CONTENT),
            "review": None,
        }
    )
    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=json.dumps(MORNING_LLM_PAYLOAD))
    with (
        patch.object(analyzer, "_load_snapshot", return_value=SNAPSHOT_1210),
        patch.object(analyzer, "_load_rolling_stats", return_value=ROLLING),
        patch.object(analyzer, "_read_report_excerpt", side_effect=_excerpt),
        patch.object(analyzer, "node_api", node),
        patch.object(
            analyzer, "llm_evaluate_dimensions", return_value=DIM234
        ) as eval_dims,
        patch.object(analyzer, "get_deep_think", return_value=llm),
        patch.object(analyzer, "_archive_iterate") as archive,
    ):
        result = await analyzer.analyze(REPORT_DATE)

    assert result["date"] == REPORT_DATE
    assert result["status"] == "alert"
    assert result["triggered_dimensions"] == ["dimension_1"]
    assert set(result["by_slot"]) == {"morning", "midday", "evening"}
    archive.assert_called_once()

    morning = result["by_slot"]["morning"]
    assert morning["status"] == "alert"
    assert morning["report_type"] == "morning"
    assert morning["report_id"] == 101
    assert morning["target"] == "morning_prompt"
    # TF-7：晨报沿用既有快照，评分口径与改前一致
    assert morning["scorecard"]["dimension_1"]["metrics"] == {
        "hit_rate": 0.25,
        "new_coverage_rate": 0.9,
    }
    assert morning["triggered_dimensions"] == ["dimension_1"]
    assert morning["analysis"]["dimension_1"]["summary"] == "板块覆盖偏差"
    assert [s["target"] for s in morning["suggestions"]] == ["morning_prompt"]

    midday = result["by_slot"]["midday"]
    assert midday["status"] == "normal"
    assert midday["report_type"] == "midday"
    assert midday["report_id"] == 102
    assert midday["target"] == "midday_prompt"
    assert midday["analysis"] == {}
    assert midday["suggestions"] == []
    assert midday["scorecard"]["dimension_1"]["metrics"]["hit_rate"] == 0.6667
    assert midday["scorecard"]["dimension_1"]["metrics"]["new_coverage_rate"] == 0.3333
    # 午报现算快照时已调用四维评估 LLM（即便未触发）→ llm_called 如实为 True
    assert midday["llm_called"] is True

    evening = result["by_slot"]["evening"]
    assert evening["status"] == "normal"
    assert evening["report_type"] == "brief_evening"
    assert evening["report_id"] == 103
    assert evening["target"] == "evening_prompt"
    assert evening["scorecard"]["dimension_1"]["metrics"]["hit_rate"] == 0.6667
    assert evening["llm_called"] is True

    cross = result["cross_slot"]
    assert cross["hit_rate_trend"] == {"morning": 0.25, "midday": 0.6667, "evening": 0.6667}
    assert cross["new_coverage_rate_trend"] == {
        "morning": 0.9,
        "midday": 0.3333,
        "evening": 0.3333,
    }
    assert cross["mean_deviation_trend"] == {"morning": 1.0, "midday": 0.5, "evening": 0.5}
    assert "午报" in cross["summary"] and "晨报" in cross["summary"]

    # 午/晚报各一次四维评估；晨报走快照不重复评估
    labels = [call.kwargs.get("report_label") for call in eval_dims.call_args_list]
    assert labels == ["午报", "晚报"]

    # 顶层 status + triggered_dimensions 仍满足受控 brief_summary 契约
    assert build_iterate_brief_summary(result) is not None


@pytest.mark.asyncio
async def test_analyze_partial_not_ready_keeps_others() -> None:
    node = _node_api(
        {
            "morning": _report("morning", 101, MIDDAY_CONTENT),
            "midday": None,
            "brief_evening": _report("brief_evening", 103, EVENING_CONTENT),
            "review": None,
        }
    )
    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=json.dumps(MORNING_LLM_PAYLOAD))
    with (
        patch.object(analyzer, "_load_snapshot", return_value=SNAPSHOT_1210),
        patch.object(analyzer, "_load_rolling_stats", return_value=ROLLING),
        patch.object(analyzer, "_read_report_excerpt", side_effect=_excerpt),
        patch.object(analyzer, "node_api", node),
        patch.object(
            analyzer, "llm_evaluate_dimensions", return_value=DIM234
        ) as eval_dims,
        patch.object(analyzer, "get_deep_think", return_value=llm),
        patch.object(analyzer, "_archive_iterate"),
    ):
        result = await analyzer.analyze(REPORT_DATE)

    # 未就绪的午报只有状态与元信息，绝不给 0 分 scorecard
    assert result["by_slot"]["midday"] == {
        "status": "not_ready",
        "report_type": "midday",
        "target": "midday_prompt",
    }
    assert result["by_slot"]["morning"]["status"] == "alert"
    assert result["by_slot"]["evening"]["status"] == "normal"

    cross = result["cross_slot"]
    assert set(cross["hit_rate_trend"]) == {"morning", "evening"}
    assert "未就绪" in cross["summary"] and "午报" in cross["summary"]
    # 只有晚报做了四维评估
    assert [call.kwargs.get("report_label") for call in eval_dims.call_args_list] == ["晚报"]


@pytest.mark.asyncio
async def test_analyze_all_not_ready_returns_skip() -> None:
    node = _node_api({})
    with (
        patch.object(analyzer, "_load_snapshot", return_value=None),
        patch.object(analyzer, "node_api", node),
        patch.object(analyzer, "_archive_iterate") as archive,
    ):
        result = await analyzer.analyze(REPORT_DATE)

    assert result["status"] == "skip"
    assert result["date"] == REPORT_DATE
    assert "by_slot" not in result
    archive.assert_not_called()


@pytest.mark.asyncio
async def test_analyze_morning_without_snapshot_falls_back_to_db() -> None:
    morning_content = {
        "display_report": {"summary": "晨报", "details": MORNING_MD},
        "podcast_brief": "",
        "schema_version": "2.0",
    }
    node = _node_api(
        {
            "morning": _report("morning", 201, morning_content),
            "midday": None,
            "brief_evening": None,
            "review": _report("review", 202, REVIEW_CONTENT),
        }
    )
    llm = MagicMock()
    with (
        patch.object(analyzer, "_load_snapshot", return_value=None),
        patch.object(analyzer, "_load_rolling_stats", return_value=ROLLING),
        patch.object(analyzer, "node_api", node),
        patch.object(
            analyzer, "llm_evaluate_dimensions", return_value=DIM234
        ) as eval_dims,
        patch.object(analyzer, "get_deep_think", return_value=llm),
        patch.object(analyzer, "_archive_iterate"),
    ):
        result = await analyzer.analyze(REPORT_DATE)

    morning = result["by_slot"]["morning"]
    assert morning["status"] == "normal"
    assert morning["report_id"] == 201
    assert morning["scorecard"]["dimension_1"]["metrics"]["hit_rate"] == 1.0
    assert morning["scorecard"]["dimension_1"]["metrics"]["new_coverage_rate"] == 0.3333
    assert morning["triggered_dimensions"] == []
    # 无非触发维度不调“偏差分析”LLM，但快照是现算的 → 四维评估已调 LLM
    assert morning["llm_called"] is True
    assert result["status"] == "normal"
    assert result["triggered_dimensions"] == []
    # 无触发维度 → 不调分析 LLM（只有该时段一次四维评估）
    llm.invoke.assert_not_called()
    assert [call.kwargs.get("report_label") for call in eval_dims.call_args_list] == ["晨报"]


def test_render_report_text_handles_dual_layer_brief_and_review() -> None:
    text = analyzer.render_report_text(MIDDAY_CONTENT)
    assert "上午半导体设备走强" in text and "领涨" in text
    evening = analyzer.render_report_text(EVENING_CONTENT)
    assert "归因结论：今日市场主因是半导体设备走强" in evening
    review_text = analyzer.render_report_text(REVIEW_CONTENT)
    assert "今日市场主因是半导体设备走强" in review_text
    assert "- 乳业" in review_text
    assert analyzer.render_report_text(None) == ""
    assert analyzer.render_report_text({}) == ""


def test_scan_sectors_in_text_prefers_longest_name() -> None:
    hits = analyzer.scan_sectors_in_text(
        "上午半导体设备走强，存储芯片活跃，光伏反弹", ["存储芯片"]
    )
    assert "半导体设备" in hits
    assert "存储芯片" in hits
    assert "光伏" in hits
    # 更长的“半导体设备”已命中，不再重复计“半导体”
    assert "半导体" not in hits
    assert len(hits) == len(set(hits))


def test_sanitize_forces_slot_prompt_target() -> None:
    llm_result = {
        "triggered_dimensions": ["dimension_1"],
        "analysis": {"dimension_1": {"summary": "偏差"}},
        "optimization_suggestions": [
            {
                "target": "morning_prompt",
                "suggestion": "改午报",
                "priority": "high",
                "dimension": "dimension_1",
            }
        ],
    }
    cleaned = analyzer._sanitize_llm_output(
        llm_result, ["dimension_1"], REPORT_DATE, prompt_target="midday_prompt"
    )
    assert cleaned["optimization_suggestions"][0]["target"] == "midday_prompt"
    # 不传 prompt_target 时保持旧行为（不改写 LLM 原值）
    legacy = analyzer._sanitize_llm_output(llm_result, ["dimension_1"], REPORT_DATE)
    assert legacy["optimization_suggestions"][0]["target"] == "morning_prompt"


async def _persist_via_jobs(payload: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    """把 analyze 真实输出喂给 jobs.run_iterate_report，返回 (result, saved_content)。"""
    from aistock_agent.domain import jobs

    saved: dict[str, object] = {}

    async def _save(**kwargs: object) -> dict[str, object]:
        saved.update(kwargs)
        return {
            "id": 9,
            "report_type": "iterate",
            "status": "completed",
            "data_source": "iterate_analyzer",
            "created_at": "2026-12-10T17:00:00+08:00",
            "content": kwargs["content"],
        }

    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value=None)
    api.save_analysis_report = AsyncMock(side_effect=_save)
    with (
        patch.object(jobs, "node_api", api),
        patch(
            "aistock_agent.agents.workers.iterate.run",
            new=AsyncMock(return_value={"final_response": json.dumps(payload, ensure_ascii=False)}),
        ),
    ):
        result = await jobs.run_iterate_report(REPORT_DATE)
    content = saved.get("content")
    return result, content if isinstance(content, dict) else {}


@pytest.mark.asyncio
async def test_run_iterate_report_persists_analyze_payload() -> None:
    """真实 analyze → jobs 落库：content 带 by_slot / cross_slot，brief_summary 仍受控。"""
    node = _node_api(
        {
            "morning": _report("morning", 101, MIDDAY_CONTENT),
            "midday": _report("midday", 102, MIDDAY_CONTENT),
            "brief_evening": _report("brief_evening", 103, EVENING_CONTENT),
            "review": None,
        }
    )
    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=json.dumps(MORNING_LLM_PAYLOAD))
    with (
        patch.object(analyzer, "_load_snapshot", return_value=SNAPSHOT_1210),
        patch.object(analyzer, "_load_rolling_stats", return_value=ROLLING),
        patch.object(analyzer, "_read_report_excerpt", side_effect=_excerpt),
        patch.object(analyzer, "node_api", node),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value=DIM234),
        patch.object(analyzer, "get_deep_think", return_value=llm),
        patch.object(analyzer, "_archive_iterate"),
    ):
        payload = await analyzer.analyze(REPORT_DATE)

    result, content = await _persist_via_jobs(payload)

    assert result["status"] == "ok"
    assert result["llm_called"] is True
    iterate_payload = content["iterate_payload"]
    assert set(iterate_payload["by_slot"]) == {"morning", "midday", "evening"}
    assert iterate_payload["by_slot"]["morning"]["status"] == "alert"
    assert iterate_payload["cross_slot"]["hit_rate_trend"] == {
        "morning": 0.25,
        "midday": 0.6667,
        "evening": 0.6667,
    }
    assert content["brief_summary"]["summary"] == "检测到异常维度：dimension_1"


@pytest.mark.asyncio
async def test_run_iterate_report_normal_with_evaluated_slot_marks_llm_called() -> None:
    """全 normal 但时段评估调过 LLM（晨报现算）→ jobs 聚合出 llm_called=True。"""
    morning_content = {
        "display_report": {"summary": "晨报", "details": MORNING_MD},
        "podcast_brief": "",
        "schema_version": "2.0",
    }
    node = _node_api(
        {
            "morning": _report("morning", 201, morning_content),
            "midday": None,
            "brief_evening": None,
            "review": _report("review", 202, REVIEW_CONTENT),
        }
    )
    llm = MagicMock()
    with (
        patch.object(analyzer, "_load_snapshot", return_value=None),
        patch.object(analyzer, "_load_rolling_stats", return_value=ROLLING),
        patch.object(analyzer, "node_api", node),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value=DIM234),
        patch.object(analyzer, "get_deep_think", return_value=llm),
        patch.object(analyzer, "_archive_iterate"),
    ):
        payload = await analyzer.analyze(REPORT_DATE)

    assert payload["status"] == "normal"
    assert payload["by_slot"]["morning"]["llm_called"] is True

    result, content = await _persist_via_jobs(payload)

    assert result["status"] == "ok"
    # 顶层 normal 但晨报四维评估调过 LLM → 聚合后 llm_called 为 True（非死代码分支）
    assert result["llm_called"] is True
    assert payload["by_slot"]["midday"] == {
        "status": "not_ready",
        "report_type": "midday",
        "target": "midday_prompt",
    }
    assert content["brief_summary"]["summary"] == "今日无显著异常"


def test_run_slot_analysis_tolerates_raw_newline_in_llm_json() -> None:
    """LLM 在 JSON 字符串里输出裸换行（2026-12-25 午报实测）时仍能解析出分析与建议。"""
    # 注意：字符串中间是真实的换行符（不是 JSON 的 \n 转义）——严格 json.loads 会报
    # Invalid control character，strict=False 才可解析
    payload_text = (
        '{"date":"2026-12-10","status":"alert",'
        '"analysis":{"dimension_1":{"summary":"覆盖偏差'
        + "\n"
        + '第二行"}},'
        '"optimization_suggestions":[{"target":"morning_prompt","suggestion":"下沉子板块",'
        '"priority":"high","dimension":"dimension_1"}]}'
    )
    llm = MagicMock()
    llm.invoke.return_value = MagicMock(content=payload_text)
    with patch.object(analyzer, "get_deep_think", return_value=llm):
        entry = analyzer._run_slot_analysis(
            slot="morning",
            date_str=REPORT_DATE,
            snapshot=SNAPSHOT_1210,
            rolling=ROLLING,
            slot_excerpt="晨报摘录",
            review_excerpt="复盘摘录",
            report_type="morning",
            report_id=101,
        )

    assert entry["status"] == "alert"
    assert "dimension_1" in entry["analysis"]
    assert entry["suggestions"][0]["target"] == "morning_prompt"
    # 解析成功 → 不再落入 raw_text 降级
    assert "raw_text" not in entry


def test_trigger_iterate_load_env_files(monkeypatch: pytest.MonkeyPatch) -> None:
    import dotenv

    from scripts import trigger_iterate

    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(
        dotenv,
        "load_dotenv",
        lambda path, override=False: calls.append((str(path), override)),
    )
    trigger_iterate.load_env_files()
    assert calls == [
        (str(trigger_iterate.ROOT / ".env"), False),
        (str(trigger_iterate.ROOT / ".env.production"), False),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "content"), [
    ("completed", {**EVENING_CONTENT, "provisional": True}),
    ("completed", {**EVENING_CONTENT, "degraded": True, "items": []}),
    ("completed", {**EVENING_CONTENT, "items": []}),
    ("failed", EVENING_CONTENT),
    ("completed", {"schema_version": "2.1", "display_report": {"summary": "", "details": ""}}),
])
async def test_unusable_reports_do_not_cost_tokens(status: str, content: dict[str, object]) -> None:
    row = {**_report("brief_evening", 91, content), "status": status}
    with (
        patch.object(analyzer, "node_api", _node_api({"brief_evening": row})),
        patch.object(analyzer, "_read_excerpt_from_snapshot", return_value=REVIEW_MD),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value=DIM234) as evaluate,
        patch.object(analyzer, "get_deep_think") as analyze,
    ):
        entry = await analyzer._analyze_slot("evening", REPORT_DATE, SNAPSHOT_1210, ROLLING)
    assert entry["status"] == "not_ready" and "scorecard" not in entry
    evaluate.assert_not_called()
    analyze.assert_not_called()


@pytest.mark.asyncio
async def test_scoring_error_is_not_a_zero_or_a_second_call() -> None:
    with (
        patch.object(analyzer, "node_api", _node_api({"midday": _report("midday", 1, MIDDAY_CONTENT)})),
        patch.object(analyzer, "_read_excerpt_from_snapshot", return_value=REVIEW_MD),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value={**DIM234, "error": "timeout"}),
        patch.object(analyzer, "get_deep_think") as deep,
    ):
        row = await analyzer._analyze_slot("midday", REPORT_DATE, SNAPSHOT_1210, ROLLING)
    assert row["status"] == "not_ready" and row["llm_called"] is True
    assert row["error"] == "evaluation_failed" and "scorecard" not in row
    deep.assert_not_called()


@pytest.mark.asyncio
async def test_morning_window_does_not_alert_midday(tmp_path) -> None:
    bad = {"ma10": {"mean_deviation": 8}, "ma20": {"sentiment_bias": 1}}
    with (
        patch.object(analyzer, "ITERATE_OUTPUT_DIR", tmp_path),
        patch.object(analyzer, "node_api", _node_api({"midday": _report("midday", 1, MIDDAY_CONTENT)})),
        patch.object(analyzer, "_read_excerpt_from_snapshot", return_value=REVIEW_MD),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value=DIM234),
        patch.object(analyzer, "get_deep_think") as deep,
    ):
        row = await analyzer._analyze_slot("midday", REPORT_DATE, SNAPSHOT_1210, bad)
        assert row["status"] == "normal"
        deep.assert_not_called()
        previous = {"rolling_observation": {"mean_deviation": 5, "sentiment_bias": 0.4},
                    "status": "alert"}
        for date, slot in (("2026-12-08", "evening"), ("2026-12-09", "midday"), ("2026-12-11", "midday")):
            (tmp_path / f"{date}.json").write_text(
                json.dumps({"date": date, "by_slot": {slot: previous}}), encoding="utf-8",
            )
        deep.return_value.invoke.side_effect = TimeoutError
        row = await analyzer._analyze_slot("midday", REPORT_DATE, SNAPSHOT_1210, {})
        assert row["status"] == "alert" and row["error"] == "analysis_failed"
        assert row["triggered_dimensions"] == ["dimension_2", "dimension_4"]
        assert row["scorecard"]["dimension_2"]["metrics"]["ma10_mean_deviation"] == 2.75


def test_sector_short_name_can_recur_independently() -> None:
    hits = analyzer.scan_sectors_in_text("半导体设备走强，半导体走弱", ["半导体", "半导体设备"])
    assert "半导体设备" in hits and "半导体" in hits


@pytest.mark.asyncio
async def test_failed_morning_evaluation_does_not_contaminate_other_slots(tmp_path) -> None:
    snapshot = {**SNAPSHOT_1210, "evaluation_error": "evaluation_failed"}
    with (
        patch.object(analyzer, "_load_snapshot", return_value=snapshot),
        patch.object(analyzer, "ITERATE_OUTPUT_DIR", tmp_path),
        patch.object(analyzer, "_read_excerpt_from_snapshot", return_value=REVIEW_MD),
        patch.object(analyzer, "node_api", _node_api({"midday": _report("midday", 1, MIDDAY_CONTENT)})),
        patch.object(analyzer, "llm_evaluate_dimensions", return_value=DIM234) as evaluate,
        patch.object(analyzer, "get_deep_think") as deep,
    ):
        result = await analyzer.analyze(REPORT_DATE)
    rows = result["by_slot"]
    assert rows["morning"]["status"] == "not_ready" and "scorecard" not in rows["morning"]
    assert rows["midday"]["status"] == "normal"
    assert rows["evening"]["status"] == "not_ready"
    evaluate.assert_called_once()
    deep.assert_not_called()
