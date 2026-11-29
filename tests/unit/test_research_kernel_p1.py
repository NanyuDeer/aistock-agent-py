"""P1 单元测试：method_selector / problem_definer / dual_layer / resolve_report_date。"""

import json

from aistock_agent.projection.dual_layer import (
    build_dual_layer_report,
    ensure_dual_layer,
    is_degraded_report,
    report_details,
    validate_podcast_brief,
)
from aistock_agent.research.methods.method_selector import load_method_card, select_method
from aistock_agent.research.problem_definer import define_problem
from aistock_agent.utils.date import resolve_report_date


def test_select_method_static_route():
    assert select_method("review") == "market_trace"
    # B6 阶段 1：macro_overview 占位卡已删除，morning 静态路由同步移除（空串降级）
    assert select_method("morning") == ""
    assert select_method("unknown_worker") == ""


def test_load_method_card():
    card = load_method_card("market_trace")
    assert card["method_id"] == "market_trace"
    assert "research_steps" in card
    assert card.get("failure_cases")  # 失败案例必填（防幸存者偏差）
    assert load_method_card("nonexistent") == {}


def test_define_problem_deep_profile():
    p = define_problem("review")
    assert p.deep is True
    assert p.problem_type == "market_trace"
    assert p.collaboration_mode == "solo"


def test_define_problem_light_profile():
    p = define_problem("stock")
    assert p.deep is False
    assert p.problem_type == ""


def test_ensure_dual_layer_wraps_plain_text():
    report = ensure_dual_layer("纯文本内容")
    assert report["schema_version"] == "1.0"
    assert report["display_report"]["details"] == "纯文本内容"


def test_ensure_dual_layer_parses_json():
    payload = {
        "display_report": {"summary": "s", "details": "d", "stocks": [], "risks": []},
        "podcast_brief": "b",
        "schema_version": "2.0",
    }
    report = ensure_dual_layer(json.dumps(payload, ensure_ascii=False))
    assert report["schema_version"] == "2.0"
    assert report["display_report"]["summary"] == "s"


def test_report_details():
    report = ensure_dual_layer(json.dumps({"display_report": {"details": "正文"}}, ensure_ascii=False))
    assert report_details(report) == "正文"


def test_is_degraded_report_short_plain_text():
    assert is_degraded_report(ensure_dual_layer("短")) is True


def test_is_degraded_report_good_report():
    good = build_dual_layer_report(
        {"summary": "s", "details": "x" * 200, "stocks": ["600519"], "risks": []},
        "b" * 150,
        "raw",
    )
    assert is_degraded_report(good) is False


def test_validate_podcast_brief_short_falls_back():
    assert validate_podcast_brief("太短") != "太短"


def test_resolve_report_date_invalid_falls_back_to_shanghai_today():
    assert resolve_report_date("not-a-date") != "not-a-date"
