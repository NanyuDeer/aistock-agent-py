"""P2 门控：capability 枚举（非 bool）flag 的两臂取值与环境变量。

背景（spec §6.3/§9.1）：worker 接入用 capability 枚举（off/shadow/active）而不是
一堆布尔开关；D2 门控必须能对这类 flag 跑「基线臂 vs 开启臂」，且默认只推进到
shadow（不是直接 active）。本文件只测取值推导与门控接线，评分器见
``test_artifact_scorers.py``。
"""

import json
from pathlib import Path

import pytest

from aistock_agent.iterate.flag_gate import (
    default_arm_values,
    mode_env_name,
    run_flag_gate,
)


def _write_case(
    base: Path,
    *,
    agent_id: str,
    case_id: str,
    ground_truth: dict[str, object],
) -> None:
    # D2 硬门槛：GT 必须人工签核且非低置信（§9.1/§18.1）。
    ground_truth = {
        "gt_id": f"gt_{case_id}",
        "case_id": case_id,
        "gt_version": 2,
        "confidence": "high",
        "signoff": {
            "reviewer": "测试签核人",
            "reviewed_at": "2026-11-20T18:00:00+08:00",
            "decision": "approved",
        },
        **ground_truth,
    }
    case_dir = base / "cases" / agent_id
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / f"{case_id}.json").write_text(
        json.dumps(
            {
                "case_id": case_id,
                "agent_id": agent_id,
                "event_title": case_id,
                "event_time": "2026-11-20T11:30:00+08:00",
                "window_before": {"market_snapshot": {"trade_date": "2026-11-20"}},
                "ground_truth_ref": f"gt_{case_id}",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    gt_dir = base / "ground_truths"
    gt_dir.mkdir(parents=True, exist_ok=True)
    (gt_dir / f"gt_{case_id}.json").write_text(
        json.dumps(ground_truth, ensure_ascii=False), encoding="utf-8"
    )


def _replay_structured(
    payload: dict[str, object], envs: list[dict[str, str]]
):
    """回放桩：两臂都返回同一份结构化输出，只记录本臂环境变量。"""

    async def _replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, object]:
        envs.append(dict(extra_env))
        return {"final_response": "x" * 40, "structured": payload}

    return _replay


def test_mode_env_name_accepts_bool_setting() -> None:
    assert mode_env_name("review_v4_enhancement") == "REVIEW_V4_ENHANCEMENT"


def test_mode_env_name_rejects_unknown_flag() -> None:
    with pytest.raises(ValueError, match="未知 flag"):
        mode_env_name("not_a_real_flag")


def test_mode_env_name_accepts_literal_setting() -> None:
    assert mode_env_name("briefing_contract_mode") == "BRIEFING_CONTRACT_MODE"


def test_mode_env_name_rejects_plain_str_setting() -> None:
    # iterate_data_dir 是 str，既不是 bool 也不是枚举——误传必须尽早拒绝
    with pytest.raises(ValueError, match="不是 bool/Literal"):
        mode_env_name("iterate_data_dir")


def test_default_arm_values_for_literal_prefers_off_then_shadow() -> None:
    # 枚举门控默认只推进到 shadow，绝不默认直接 active
    assert default_arm_values("briefing_contract_mode") == ("off", "shadow")
    assert default_arm_values("shadow_archive_mode") == ("off", "on")
    # 没有 off/shadow 的枚举：基线=首值，开启臂=第二个值
    assert default_arm_values("insight_mode") == ("fast", "fast_shadow_deep")


def test_default_arm_values_for_bool_unchanged() -> None:
    assert default_arm_values("review_v4_enhancement") == ("false", "true")


@pytest.mark.asyncio
async def test_gate_uses_enum_arms_for_wind_leader(tmp_path: Path) -> None:
    """wind_leader 的 interactive_analysis_mode：两臂环境变量为 off/shadow。"""
    _write_case(
        tmp_path,
        agent_id="wind_leader",
        case_id="case_w",
        ground_truth={"items": [{"symbol": "600000"}]},
    )
    envs: list[dict[str, str]] = []

    run = await run_flag_gate(
        agent_id="wind_leader",
        flag="interactive_analysis_mode",
        case_ids=["case_w"],
        data_dir=tmp_path,
        replay=_replay_structured({"items": [{"symbol": "600000"}]}, envs),
    )

    assert run.skipped_reason == ""
    assert run.safe_to_enable is True
    assert run.off_scores == {"case_w": 1.0}
    assert run.on_scores == {"case_w": 1.0}
    assert envs == [
        {"INTERACTIVE_ANALYSIS_MODE": "off"},
        {"INTERACTIVE_ANALYSIS_MODE": "shadow"},
    ]


@pytest.mark.asyncio
async def test_gate_rejects_arm_value_outside_enum(tmp_path: Path) -> None:
    """把枚举 flag 当 bool 传 true 必须 fail-closed，不能悄悄回放。"""
    _write_case(
        tmp_path,
        agent_id="midday",
        case_id="case_m",
        ground_truth={"headline": "AI芯片反弹"},
    )

    run = await run_flag_gate(
        agent_id="midday",
        flag="briefing_contract_mode",
        case_ids=["case_m"],
        data_dir=tmp_path,
        on_value="true",
        replay=_replay_structured({}, []),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason.startswith("invalid_target:")
    assert run.evidence_path == ""


@pytest.mark.asyncio
async def test_default_score_ranking_for_wind_leader(tmp_path: Path) -> None:
    """wind_leader 走 ranking 评分：同序 top-k 应为满分。"""
    _write_case(
        tmp_path,
        agent_id="wind_leader",
        case_id="case_w",
        ground_truth={"items": [{"symbol": "600000"}, {"symbol": "000001"}]},
    )

    run = await run_flag_gate(
        agent_id="wind_leader",
        flag="attribution_mode",
        case_ids=["case_w"],
        data_dir=tmp_path,
        replay=_replay_structured(
            {"items": [{"symbol": "600000"}, {"symbol": "000001"}]}, []
        ),
    )

    assert run.skipped_reason == ""
    assert run.safe_to_enable is True
    assert run.on_scores == {"case_w": 1.0}


@pytest.mark.asyncio
async def test_default_score_dual_layer_for_broadcast_evening() -> None:
    """晚报走 dual-layer 评分：两层文本都在且关键词命中。

    broadcast_evening 已在 §5.9 波次 1 接入回放；这里只测评分分派，
    不回放真实 worker（D2 案例/GT 另补）。
    """
    from aistock_agent.iterate import flag_gate

    score = await flag_gate._default_score(
        flag_gate.GateCase(
            case_id="case_e",
            case={"case_id": "case_e"},
            ground_truth={"keywords": ["缩量", "修复"]},
        ),
        {
            "structured": {
                "display_report": "缩量修复，指数窄幅震荡。",
                "podcast_brief": "今晚聊缩量修复。",
            }
        },
        agent_id="broadcast_evening",
    )

    assert score == 1.0
