"""P2：ranking / briefing / dual-layer 确定性评分器。"""

from aistock_agent.iterate.artifact_scorers import (
    evaluate_briefing,
    evaluate_dual_layer,
    evaluate_ranking,
)


def test_ranking_weighted_hit() -> None:
    output = {"structured": {"items": [{"symbol": "B"}, {"symbol": "X"}]}}
    gt = {"items": [{"symbol": "A"}, {"symbol": "B"}]}
    # B 命中第 2 名，权重 1/2；总分权重 1 + 1/2
    assert evaluate_ranking(output, gt) == 0.3333


def test_ranking_empty_is_zero() -> None:
    assert evaluate_ranking({"structured": {"items": []}}, {"items": [{"symbol": "A"}]}) == 0.0
    assert evaluate_ranking({"structured": {"items": [{"symbol": "A"}]}}, {}) == 0.0


def test_ranking_reads_final_response_json() -> None:
    output = {"final_response": '{"items":[{"name":"A"}]}'}
    assert evaluate_ranking(output, {"items": [{"name": "A"}]}) == 1.0


def test_briefing_matches_headline_and_labels() -> None:
    output = {
        "structured": {
            "headline": "缩量反弹",
            "scenario_labels": ["延续", "回落"],
            "invalidators": ["放量下跌"],
        }
    }
    gt = {
        "headline": "缩量反弹",
        "scenario_labels": ["延续"],
        "invalidators": ["放量下跌"],
    }
    assert evaluate_briefing(output, gt) == 1.0


def test_briefing_mismatch_lowers_score() -> None:
    output = {"structured": {"headline": "其他", "scenario_labels": [], "invalidators": []}}
    gt = {"headline": "缩量反弹", "scenario_labels": ["延续"], "invalidators": ["放量下跌"]}
    assert evaluate_briefing(output, gt) == 0.0


def test_dual_layer_requires_both_texts() -> None:
    gt = {"keywords": ["缩量", "反弹"]}
    assert evaluate_dual_layer({"structured": {"display_report": "缩量", "podcast_brief": ""}}, gt) == 0.0
    assert (
        evaluate_dual_layer(
            {"structured": {"display_report": "缩量反弹", "podcast_brief": "缩量"}}, gt
        )
        == 1.0
    )


def test_dual_layer_no_keywords_requires_texts() -> None:
    output = {"structured": {"display_report": "复盘", "podcast_brief": "播报"}}
    assert evaluate_dual_layer(output, {}) == 1.0
