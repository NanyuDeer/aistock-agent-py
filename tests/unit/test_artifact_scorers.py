"""P2：ranking / briefing / dual-layer 确定性评分器。"""

from aistock_agent.iterate.artifact_scorers import (
    evaluate_briefing,
    evaluate_dual_layer,
    evaluate_position,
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


# ---------------------------------------------------------------- position（节奏卡）


def _position_output(card: dict[str, object]) -> dict[str, object]:
    return {"structured": {"rhythm_card": card}}


def test_position_full_match_is_one() -> None:
    card = {
        "position_index": 2,
        "market_thermal": {"band": "偏冷", "wired_to_position": False},
        "force": {"score": -1, "attribution": "全面撤退", "wired_to_position": False},
    }
    gt = {
        "position_index": 2,
        "thermal_band": "偏冷",
        "force_attribution": "全面撤退",
        "force_score": -1,
    }
    assert evaluate_position(_position_output(card), gt) == 1.0


def test_position_adjacent_index_gets_half_of_its_weight() -> None:
    """差一档只拿一半：0.5*0.5 + 0.2 + 0.2 + 0.1 = 0.75（不能与差三档同分）。"""
    card = {
        "position_index": 3,
        "market_thermal": {"band": "偏冷"},
        "force": {"score": -1, "attribution": "全面撤退"},
    }
    gt = {
        "position_index": 2,
        "thermal_band": "偏冷",
        "force_attribution": "全面撤退",
        "force_score": -1,
    }
    assert evaluate_position(_position_output(card), gt) == 0.75


def test_position_two_steps_off_scores_zero_for_index() -> None:
    card = {"position_index": 4}
    assert evaluate_position(_position_output(card), {"position_index": 2}) == 0.0


def test_position_wired_to_position_is_hard_zero() -> None:
    """D1 红线：体温/外力一旦接进档位，这张卡与 GT 不可比，直接 0 分。"""
    card = {
        "position_index": 2,
        "market_thermal": {"band": "偏冷", "wired_to_position": True},
        "force": {"score": -1, "attribution": "全面撤退", "wired_to_position": False},
    }
    gt = {"position_index": 2, "thermal_band": "偏冷"}
    assert evaluate_position(_position_output(card), gt) == 0.0


def test_position_skips_absent_gt_fields_and_renormalizes() -> None:
    """人工只签了档位的那天，不要把缺项算成 0 分。"""
    card = {"position_index": 2, "market_thermal": {}, "force": {}}
    assert evaluate_position(_position_output(card), {"position_index": 2}) == 1.0


def test_position_missing_output_is_zero_not_skipped() -> None:
    assert evaluate_position({"final_response": "{}"}, {"position_index": 2}) == 0.0


def test_position_reads_final_response_json() -> None:
    """回放产物两种形状都出现过：final_response 里塞整段 JSON。"""
    output = {"final_response": '{"rhythm_card": {"position_index": 1}}'}
    assert evaluate_position(output, {"position_index": 1}) == 1.0


def test_position_band_mismatch_costs_its_weight() -> None:
    card = {
        "position_index": 2,
        "market_thermal": {"band": "偏热"},
        "force": {"score": -1, "attribution": "全面撤退"},
    }
    gt = {
        "position_index": 2,
        "thermal_band": "偏冷",
        "force_attribution": "全面撤退",
        "force_score": -1,
    }
    # 0.5 + 0 + 0.2 + 0.1 = 0.8 / 1.0
    assert evaluate_position(_position_output(card), gt) == 0.8


def test_position_empty_gt_is_zero() -> None:
    assert evaluate_position(_position_output({"position_index": 2}), {}) == 0.0
