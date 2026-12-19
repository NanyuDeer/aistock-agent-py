"""预见输出形状确定性归一化 + Prompt 精确形状回归。

生产问题（2026-12-18）：PREDICTION_FORESIGHT_ENABLED=true 时真实 ReAct 路径输出
``conditions[].anchor`` 为字符串、``risks[].window`` 为 "5个交易日" 字符串，导致
整份 PredictionResult 3 处校验失败 → parse_failed。这里锁定双保险：

1. 预见 Prompt 明确 conditions[].anchor 必须是对象、risks[].window 必须是整数；
2. ``_normalize_prediction_payload_shapes`` 确定性清洗：坏 condition 丢弃（不编造阈值）、
   window 数字字符串提取整数，且不修改原 payload；run_predict 在 model_validate 前调用。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from pydantic import ValidationError

from aistock_agent.config import settings
from aistock_agent.domain.prediction.prediction_service import (
    _normalize_prediction_payload_shapes,
    run_predict,
)
from aistock_agent.schemas.prediction import PredictionResult
from tests.unit.test_prediction_service import (
    _VALID_LLM_JSON,
    _make_snapshot,
    _make_trace,
)


def _base_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": "3.0",
        "prediction_status": "confirmed",
        "horizons": [
            {
                "horizon": "short",
                "remaining_estimate": "1-3 日",
                "phase": "decaying",
                "direction": "bearish",
                "target": "上证指数",
                "metric_projection": "短期弱震荡",
                "confidence": "high",
            }
        ],
        "evolution_narrative": "短线已兑现大半",
        "risks": [{"factor": "政策对冲", "invalidation": "超预期政策落地则失效"}],
        "evidence_ids": ["m1"],
        "attribution_summary": "利空影响短线衰减",
    }
    payload.update(overrides)
    return payload


# ============================================================================
# Prompt 精确形状
# ============================================================================


def test_foresight_prompt_declares_conditions_anchor_object_shape() -> None:
    from aistock_agent.prompts.workers.prediction import PREDICTION_FORESIGHT_PROMPT

    assert '"anchor"' in PREDICTION_FORESIGHT_PROMPT
    assert "必须是 JSON 对象" in PREDICTION_FORESIGHT_PROMPT
    assert "禁止写成字符串" in PREDICTION_FORESIGHT_PROMPT
    assert "无法给出可量化阈值" in PREDICTION_FORESIGHT_PROMPT
    for key in (
        "condition",
        "scenario",
        "horizon",
        "threshold",
        "metric",
        "direction",
        "label",
        "keywords",
        "scenario_keywords",
    ):
        assert key in PREDICTION_FORESIGHT_PROMPT
    for metric in (
        "close",
        "high",
        "low",
        "volume",
        "index_close",
        "amount",
        "ma20",
        "ma60",
        "prior_low",
        "prior_high",
        "today_open",
        "today_high",
        "today_low",
    ):
        assert metric in PREDICTION_FORESIGHT_PROMPT


def test_foresight_prompt_declares_risks_window_integer_shape() -> None:
    from aistock_agent.prompts.workers.prediction import PREDICTION_FORESIGHT_PROMPT

    assert "window" in PREDICTION_FORESIGHT_PROMPT
    assert "必须是整数" in PREDICTION_FORESIGHT_PROMPT
    assert "5个交易日" in PREDICTION_FORESIGHT_PROMPT
    assert "ma20" in PREDICTION_FORESIGHT_PROMPT and "ma60" in PREDICTION_FORESIGHT_PROMPT
    assert "above" in PREDICTION_FORESIGHT_PROMPT and "below" in PREDICTION_FORESIGHT_PROMPT


# ============================================================================
# 真实失败样例：risks[].window 字符串 + conditions anchor 字符串
# ============================================================================


def test_real_failure_sample_normalizes_windows_drops_bad_conditions() -> None:
    payload = _base_payload(
        risks=[
            {
                "factor": "政策对冲",
                "invalidation": "超预期政策落地则失效",
                "window": "5个交易日",
            },
            {
                "factor": "量能萎缩",
                "invalidation": "成交额持续低于 1 万亿则失效",
                "window": "10个交易日",
            },
        ],
        conditions=[
            {
                "condition": "上证指数日收盘价跌破 3250 点且成交额萎缩",
                "scenario": "恐慌下探 -3%",
                "anchor": "上证指数日收盘价...额（MAIN_FORCE_ALL）",
            }
        ],
    )

    with structlog.testing.capture_logs() as logs:
        normalized = _normalize_prediction_payload_shapes(payload)

    assert normalized["risks"][0]["window"] == 5  # type: ignore[index]
    assert normalized["risks"][1]["window"] == 10  # type: ignore[index]
    assert normalized["conditions"] == []
    # 不修改原 payload
    assert payload["risks"][0]["window"] == "5个交易日"  # type: ignore[index]
    assert isinstance(payload["conditions"][0]["anchor"], str)  # type: ignore[index]

    assert any(
        entry.get("event") == "prediction_condition_dropped"
        and entry.get("reason") == "anchor_not_object"
        for entry in logs
    )
    result = PredictionResult.model_validate(normalized)
    assert [risk.window for risk in result.risks] == [5, 10]
    assert result.conditions == []


def test_window_variants_and_non_int_fallbacks() -> None:
    payload = _base_payload(
        risks=[
            {"factor": "a", "invalidation": "x", "window": "5日"},
            {"factor": "b", "invalidation": "x", "window": "3"},
            {"factor": "c", "invalidation": "x", "window": 7},
            {"factor": "d", "invalidation": "x", "window": "约两周"},
            {"factor": "e", "invalidation": "x", "window": 3.5},
            {"factor": "f", "invalidation": "x", "window": True},
            {"factor": "g", "invalidation": "x", "window": None},
        ]
    )
    normalized = _normalize_prediction_payload_shapes(payload)
    windows = [risk["window"] for risk in normalized["risks"]]  # type: ignore[index]
    assert windows == [5, 3, 7, None, None, None, None]


def test_snapshot_value_numeric_string_safely_converted() -> None:
    payload = _base_payload(
        risks=[
            {"factor": "a", "invalidation": "x", "window": 5, "snapshot_value": "12.5"},
            {"factor": "b", "invalidation": "x", "window": 5, "snapshot_value": "n/a"},
            {"factor": "c", "invalidation": "x", "window": 5, "snapshot_value": 8},
        ]
    )
    normalized = _normalize_prediction_payload_shapes(payload)
    values = [risk["snapshot_value"] for risk in normalized["risks"]]  # type: ignore[index]
    assert values == [12.5, None, 8.0]


# ============================================================================
# conditions 合法字段保留 + 安全兜底
# ============================================================================


def test_valid_condition_anchor_preserved_and_extra_keys_stripped() -> None:
    anchor = {
        "horizon": "long",
        "threshold": "+5%",
        "metric": "volume",
        "direction": "bullish",
        "extra_anchor_key": "应被剔除",
    }
    payload = _base_payload(
        conditions=[
            {
                "condition": "成交额连续 5 日站上 2 万亿",
                "scenario": "趋势延续，中线看多 +5%",
                "label": "放量突破 · 中线延续",
                "keywords": ["量能≥2万亿"],
                "scenario_keywords": ["上探+5%"],
                "anchor": anchor,
                "unknown_condition_key": "应被剔除",
            }
        ]
    )

    normalized = _normalize_prediction_payload_shapes(payload)

    conditions = normalized["conditions"]
    assert isinstance(conditions, list) and len(conditions) == 1
    cond = conditions[0]
    assert set(cond) == {
        "condition",
        "scenario",
        "label",
        "keywords",
        "scenario_keywords",
        "anchor",
    }
    assert cond["condition"] == "成交额连续 5 日站上 2 万亿"
    assert cond["label"] == "放量突破 · 中线延续"
    assert cond["anchor"] == {
        "horizon": "long",
        "threshold": "+5%",
        "metric": "volume",
        "direction": "bullish",
    }
    result = PredictionResult.model_validate(normalized)
    assert result.conditions[0].anchor.metric == "volume"
    assert result.conditions[0].label == "放量突破 · 中线延续"


def test_anchor_safe_fallbacks_and_invalid_conditions_dropped() -> None:
    payload = _base_payload(
        conditions=[
            {
                "condition": "数字阈值",
                "scenario": "情景 A",
                "anchor": {
                    "horizon": "week",
                    "threshold": 5,
                    "metric": "open",
                    "direction": "sideways",
                    "op": "gte",
                    "level": 10,
                },
            },
            {
                "condition": "缺阈值",
                "scenario": "情景 B",
                "anchor": {"horizon": "short", "metric": "close"},
            },
            {
                "condition": "空阈值",
                "scenario": "情景 C",
                "anchor": {"horizon": "short", "threshold": "   "},
            },
            {
                "condition": "缺情景",
                "anchor": {"horizon": "short", "threshold": "+5%"},
            },
            {"condition": "非对象 anchor", "scenario": "情景 D", "anchor": "+5%"},
            "不是对象",
        ]
    )

    with structlog.testing.capture_logs() as logs:
        normalized = _normalize_prediction_payload_shapes(payload)

    conditions = normalized["conditions"]
    assert isinstance(conditions, list) and len(conditions) == 1
    cond = conditions[0]
    assert cond["condition"] == "数字阈值"
    assert cond["anchor"] == {
        "horizon": "short",
        "threshold": "5",
        "metric": "index_close",
        "direction": "neutral",
        "op": "gte",
        "level": 10.0,
    }
    dropped_reasons = {
        entry.get("reason")
        for entry in logs
        if entry.get("event") == "prediction_condition_dropped"
    }
    assert "anchor_missing_threshold" in dropped_reasons
    assert "missing_scenario" in dropped_reasons
    assert "anchor_not_object" in dropped_reasons
    assert "not_object" in dropped_reasons
    result = PredictionResult.model_validate(normalized)
    assert len(result.conditions) == 1


def test_non_list_conditions_becomes_empty_and_valid_payload_semantics_unchanged() -> None:
    broken = _base_payload(conditions="not-a-list")
    normalized = _normalize_prediction_payload_shapes(broken)
    assert normalized["conditions"] == []

    valid = _base_payload(
        conditions=[
            {
                "condition": "放量站稳前高",
                "scenario": "短线续攻 +3%",
                "anchor": {
                    "horizon": "short",
                    "threshold": "+3%",
                    "metric": "close",
                    "direction": "bullish",
                },
            }
        ],
        risks=[{"factor": "政策转向", "invalidation": "收紧则失效", "window": 5}],
    )
    normalized_valid = _normalize_prediction_payload_shapes(valid)
    assert normalized_valid == valid
    assert normalized_valid is not valid
    assert PredictionResult.model_validate(normalized_valid).risks[0].window == 5


# ============================================================================
# run_predict 集成：归一化在 model_validate 前生效（不调真实 LLM）
# ============================================================================


@pytest.mark.asyncio
async def test_run_predict_applies_normalization_before_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "prediction_foresight_enabled", True)
    raw = json.loads(_VALID_LLM_JSON)
    raw["risks"] = [
        {"factor": "政策对冲", "invalidation": "超预期政策落地则失效", "window": "5个交易日"},
        {"factor": "量能萎缩", "invalidation": "成交额持续低于 1 万亿则失效", "window": "10个交易日"},
    ]
    raw["conditions"] = [
        {
            "condition": "上证指数日收盘价跌破 3250 点且成交额萎缩",
            "scenario": "恐慌下探 -3%",
            "anchor": "上证指数日收盘价...额（MAIN_FORCE_ALL）",
        },
        {
            "condition": "成交额站上 2 万亿",
            "scenario": "短线续攻 +5%",
            "anchor": {
                "horizon": "short",
                "threshold": "+5%",
                "metric": "amount",
                "direction": "bullish",
                "unknown": 1,
            },
        },
    ]
    # 证明原始输出若不归一化确实会整份 parse_failed
    with pytest.raises(ValidationError):
        PredictionResult.model_validate(raw)

    with patch(
        "aistock_agent.domain.prediction.prediction_service._run_foresight_agent",
        new=AsyncMock(return_value=json.dumps(raw, ensure_ascii=False)),
    ):
        result = await run_predict(_make_trace(), _make_snapshot())

    assert result.status == "ok"
    assert result.prediction is not None
    assert [risk.window for risk in result.prediction.risks] == [5, 10]
    assert len(result.prediction.conditions) == 1
    assert result.prediction.conditions[0].anchor.metric == "amount"
    assert result.prediction.conditions[0].anchor.threshold == "+5%"
