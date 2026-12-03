"""B5 flag 灰度门控：关/开两臂回放 + 不退化判定 + fail-closed。

测试口径（对应 spec §2.2/§2.3）：
- 门控只回答一个问题：同一冻结案例集上，flag 打开后是否**不劣于**关闭时；
- 任何前置缺失（无案例 / 案例或标准答案读不到 / 回放超时失败 / flag 名非法）
  都必须 fail-closed，绝不给「可开」结论；
- 两臂唯一差异是 flag 环境变量（其余环境继承父进程）。
"""

import json
from pathlib import Path

import pytest

from aistock_agent.iterate import flag_gate
from aistock_agent.iterate.flag_gate import FlagGateRun, run_flag_gate


def _write_case(
    base: Path,
    *,
    agent_id: str,
    case_id: str,
    ground_truth: dict[str, object] | None = None,
    meta: dict[str, object] | None = None,
) -> None:
    case_dir = base / "cases" / agent_id
    case_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "case_id": case_id,
        "agent_id": agent_id,
        "event_title": case_id,
        "event_time": "2026-11-20T15:10:00+08:00",
        "window_before": {"market_snapshot": {"trade_date": "2026-11-20"}},
        "ground_truth_ref": f"gt_{case_id}",
    }
    if meta is not None:
        payload["meta"] = meta
    (case_dir / f"{case_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    gt_dir = base / "ground_truths"
    gt_dir.mkdir(parents=True, exist_ok=True)
    default_gt: dict[str, object] = {
        "gt_id": f"gt_{case_id}",
        "case_id": case_id,
        "gt_version": 2,
        "confidence": "high",
        "attribution": {"direction": "bullish", "drivers": ["测试驱动"]},
        "signoff": {
            "reviewer": "测试签核人",
            "reviewed_at": "2026-11-20T18:00:00+08:00",
            "decision": "approved",
        },
    }
    (gt_dir / f"gt_{case_id}.json").write_text(
        json.dumps(
            ground_truth if ground_truth is not None else default_gt,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _arm_response(flag_value: str) -> str:
    """构造本臂回放输出（长度 >30，避开 iterate 的"降级输出"重试阈值）。"""
    return f"score={flag_value}|" + "归因正文" * 12


def _replay_echo(calls: list[tuple[str, str, dict[str, str]]]):
    """回放桩：把本臂 flag 值写进 final_response，供打分桩区分两臂。"""

    async def _replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, object]:
        calls.append((case_id, variant_hash, dict(extra_env)))
        arm_value = next(iter(extra_env.values()))
        return {
            "final_response": _arm_response(arm_value),
            "structured": {"sectors": []},
        }

    return _replay


def _score_by_response(
    mapping: dict[str, float],
):
    async def _score(gate_case: object, output: dict[str, object]) -> float:
        return mapping[str(output.get("final_response", ""))]

    return _score


@pytest.mark.asyncio
async def test_gate_promotes_when_flag_on_not_worse(tmp_path: Path) -> None:
    _write_case(tmp_path, agent_id="review", case_id="case_a")
    _write_case(tmp_path, agent_id="review", case_id="case_b")
    calls: list[tuple[str, str, dict[str, str]]] = []

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a", "case_b"],
        data_dir=tmp_path,
        replay=_replay_echo(calls),
        score=_score_by_response(
            {
                _arm_response("false"): 0.6,
                _arm_response("true"): 0.6,
            }
        ),
    )

    assert isinstance(run, FlagGateRun)
    assert run.skipped_reason == ""
    assert run.safe_to_enable is True
    assert run.off_scores == {"case_a": 0.6, "case_b": 0.6}
    assert run.on_scores == {"case_a": 0.6, "case_b": 0.6}
    # 两臂唯一差异 = flag 环境变量；每案例各跑一次
    envs = {tuple(sorted(env.items())) for _, _, env in calls}
    assert envs == {
        (("REVIEW_V4_ENHANCEMENT", "false"),),
        (("REVIEW_V4_ENHANCEMENT", "true"),),
    }
    assert len(calls) == 4
    # 证据落盘（留痕，供抽检与回滚追溯）
    assert run.evidence_path
    evidence = json.loads(Path(run.evidence_path).read_text(encoding="utf-8"))
    assert evidence["flag"] == "review_v4_enhancement"
    assert evidence["safe_to_enable"] is True
    assert evidence["comparison"]["promote"] is True


@pytest.mark.asyncio
async def test_gate_rejects_when_any_case_degrades(tmp_path: Path) -> None:
    _write_case(tmp_path, agent_id="review", case_id="case_a")
    _write_case(tmp_path, agent_id="review", case_id="case_b")

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a", "case_b"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response(
            {
                _arm_response("false"): 0.8,
                _arm_response("true"): 0.7,
            }
        ),
    )

    assert run.safe_to_enable is False
    assert run.comparison is not None
    assert run.comparison.degraded_case_ids == ["case_a", "case_b"]
    evidence = json.loads(Path(run.evidence_path).read_text(encoding="utf-8"))
    assert evidence["safe_to_enable"] is False


@pytest.mark.asyncio
async def test_gate_fail_closed_without_cases(tmp_path: Path) -> None:
    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=[],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason == "no_cases"
    assert run.evidence_path == ""


@pytest.mark.asyncio
async def test_gate_fail_closed_on_missing_case(tmp_path: Path) -> None:
    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_missing"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason.startswith("case_unavailable:case_missing")
    assert run.evidence_path == ""


@pytest.mark.asyncio
async def test_gate_fail_closed_on_unsigned_ground_truth(tmp_path: Path) -> None:
    """GT 无人工签核：不得跑两臂、不得判可开（D2 硬门槛 §9.1）。"""
    _write_case(
        tmp_path,
        agent_id="review",
        case_id="case_a",
        ground_truth={
            "gt_id": "gt_case_a",
            "case_id": "case_a",
            "gt_version": 2,
            "confidence": "high",
            "attribution": {"direction": "bullish"},
        },
    )
    calls: list[tuple[str, str, dict[str, str]]] = []

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a"],
        data_dir=tmp_path,
        replay=_replay_echo(calls),
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason.startswith("ground_truth_invalid:case_a")
    assert calls == []


@pytest.mark.asyncio
async def test_gate_fail_closed_on_low_confidence_ground_truth(tmp_path: Path) -> None:
    """低置信 GT 即使补了签核也不得放行（§18.1 第 5 条）。"""
    _write_case(
        tmp_path,
        agent_id="review",
        case_id="case_a",
        ground_truth={
            "gt_id": "gt_case_a",
            "case_id": "case_a",
            "gt_version": 2,
            "confidence": "low",
            "attribution": {"direction": "bullish"},
            "signoff": {
                "reviewer": "测试签核人",
                "reviewed_at": "2026-11-20T18:00:00+08:00",
                "decision": "approved",
            },
        },
    )

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert "confidence=low" in run.skipped_reason


@pytest.mark.asyncio
async def test_gate_fail_closed_on_replay_failure(tmp_path: Path) -> None:
    _write_case(tmp_path, agent_id="review", case_id="case_a")

    async def _broken_replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, object]:
        return {"final_response": "", "timed_out": True}

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a"],
        data_dir=tmp_path,
        replay=_broken_replay,
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason.startswith("replay_failed:case_a")
    assert run.comparison is None


@pytest.mark.asyncio
async def test_gate_verification_agent_does_not_require_gt_file(tmp_path: Path) -> None:
    """prediction 的标准答案在 case.meta；没有 ground_truths 文件也必须能跑门控。"""
    case_dir = tmp_path / "cases" / "prediction"
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / "case_p.json").write_text(
        json.dumps(
            {
                "case_id": "case_p",
                "agent_id": "prediction",
                "meta": {
                    "prediction": {"direction": "bullish"},
                    "verification": {"h1": {"result": "hit", "horizon": "1d"}},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    run = await run_flag_gate(
        agent_id="prediction",
        flag="prediction_foresight_enabled",
        case_ids=["case_p"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response(
            {_arm_response("false"): 0.5, _arm_response("true"): 0.5}
        ),
    )

    assert run.skipped_reason == ""
    assert run.safe_to_enable is True


@pytest.mark.asyncio
async def test_default_score_attribution_forwards_structured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """默认打分走 evaluate_attribution，并转发 replay 的 structured（板块/置信度）。"""
    captured: dict[str, object] = {}

    async def _fake_evaluate(
        agent_output: str,
        ground_truth: dict[str, object],
        *,
        agent_structured: dict[str, object] | None = None,
    ) -> object:
        captured["output"] = agent_output
        captured["structured"] = agent_structured
        return type("D", (), {"total": 0.75})()

    monkeypatch.setattr(flag_gate, "evaluate_attribution", _fake_evaluate)
    gate_case = flag_gate.GateCase(
        case_id="case_a", case={"case_id": "case_a"}, ground_truth={"direction": "bullish"}
    )
    score = await flag_gate._default_score(
        gate_case,
        {"final_response": "归因正文", "structured": {"sectors": [{"name": "AI芯片"}]}},
        agent_id="review",
    )

    assert score == 0.75
    assert captured["output"] == "归因正文"
    assert captured["structured"] == {"sectors": [{"name": "AI芯片"}]}


@pytest.mark.asyncio
async def test_default_score_attribution_prefers_structured_report_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """event 等归因 worker：评分文本优先取 structured.report_text，而非播报摘要。"""
    captured: dict[str, object] = {}

    async def _fake_evaluate(
        agent_output: str,
        ground_truth: dict[str, object],
        *,
        agent_structured: dict[str, object] | None = None,
    ) -> object:
        captured["output"] = agent_output
        return type("D", (), {"total": 0.8})()

    monkeypatch.setattr(flag_gate, "evaluate_attribution", _fake_evaluate)
    gate_case = flag_gate.GateCase(
        case_id="case_e", case={"case_id": "case_e"}, ground_truth={"direction": "bearish"}
    )
    score = await flag_gate._default_score(
        gate_case,
        {
            "final_response": "150 字播报摘要",
            "structured": {"report_text": "完整事件归因报告：驱动与传导链……"},
        },
        agent_id="event_analyst",
    )

    assert score == 0.8
    assert captured["output"] == "完整事件归因报告：驱动与传导链……"


@pytest.mark.asyncio
async def test_default_score_attribution_falls_back_without_report_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """structured 无 report_text / 为空时，仍用 final_response（兼容旧 worker）。"""
    captured: dict[str, object] = {}

    async def _fake_evaluate(
        agent_output: str,
        ground_truth: dict[str, object],
        *,
        agent_structured: dict[str, object] | None = None,
    ) -> object:
        captured["output"] = agent_output
        return type("D", (), {"total": 0.5})()

    monkeypatch.setattr(flag_gate, "evaluate_attribution", _fake_evaluate)
    gate_case = flag_gate.GateCase(
        case_id="case_r", case={"case_id": "case_r"}, ground_truth={"direction": "bearish"}
    )

    for structured in ({}, {"report_text": ""}, None):
        await flag_gate._default_score(
            gate_case,
            {"final_response": "归因正文", "structured": structured},
            agent_id="review",
        )
        assert captured["output"] == "归因正文"


@pytest.mark.asyncio
async def test_default_score_verification_is_deterministic(tmp_path: Path) -> None:
    """验证型 agent（prediction）走 evaluate_verification，不触发 LLM 打分。"""
    gate_case = flag_gate.GateCase(
        case_id="case_p",
        case={
            "case_id": "case_p",
            "meta": {
                "prediction": {"direction": "bullish"},
                "verification": {"h1": {"result": "hit", "horizon": "1d"}},
            },
        },
        ground_truth={},
    )
    score = await flag_gate._default_score(
        gate_case,
        {"final_response": json.dumps({"direction": "bullish"})},
        agent_id="prediction",
    )

    assert score == 1.0


@pytest.mark.asyncio
async def test_default_score_verification_rejects_unparsable_output() -> None:
    gate_case = flag_gate.GateCase(
        case_id="case_p",
        case={"case_id": "case_p", "meta": {"verification": {"h1": {"result": "hit"}}}},
        ground_truth={},
    )
    score = await flag_gate._default_score(
        gate_case, {"final_response": "不是 JSON"}, agent_id="prediction"
    )

    assert score == 0.0


@pytest.mark.asyncio
async def test_gate_fail_closed_when_replay_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回放三件套未齐的 agent → 直接 fail-closed。

    midday 已在 §5.9 波次 1 登记 REPLAY_READY_AGENTS；本测试用空集合显式
    验证 fail-closed 分支仍存在（防止误删 replay_unsupported 防线）。
    """
    monkeypatch.setattr(flag_gate, "REPLAY_READY_AGENTS", frozenset())
    _write_case(tmp_path, agent_id="midday", case_id="case_m")

    run = await run_flag_gate(
        agent_id="midday",
        flag="briefing_contract_mode",
        case_ids=["case_m"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response({}),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason == "replay_unsupported:midday"
    assert run.evidence_path == ""


@pytest.mark.asyncio
async def test_gate_fail_closed_on_degenerate_evidence(tmp_path: Path) -> None:
    """两臂全 0 分（切片未接通/全 insufficient）不得因 0==0 判可开。"""
    _write_case(tmp_path, agent_id="review", case_id="case_a")
    _write_case(tmp_path, agent_id="review", case_id="case_b")

    run = await run_flag_gate(
        agent_id="review",
        flag="review_v4_enhancement",
        case_ids=["case_a", "case_b"],
        data_dir=tmp_path,
        replay=_replay_echo([]),
        score=_score_by_response(
            {
                _arm_response("false"): 0.0,
                _arm_response("true"): 0.0,
            }
        ),
    )

    assert run.safe_to_enable is False
    assert run.skipped_reason == "degenerate_evidence"
    assert run.evidence_path == ""


@pytest.mark.asyncio
async def test_default_score_position_uses_rhythm_card_fields() -> None:
    """节奏大师（position kind）走确定性评分：档位 + 体温档 + 外力归因，不调 LLM。"""
    gate_case = flag_gate.GateCase(
        case_id="case_20261201_rhythm_master",
        case={"case_id": "case_20261201_rhythm_master"},
        ground_truth={
            "position_index": 2,
            "thermal_band": "偏冷",
            "force_attribution": "全面撤退",
            "force_score": -1,
        },
    )
    card = {
        "position_index": 2,
        "market_thermal": {"band": "偏冷", "wired_to_position": False},
        "force": {"score": -1, "attribution": "全面撤退", "wired_to_position": False},
    }
    score = await flag_gate._default_score(
        gate_case, {"structured": {"rhythm_card": card}}, agent_id="rhythm_master"
    )
    assert score == 1.0


@pytest.mark.asyncio
async def test_default_score_position_is_deterministic_no_llm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """position kind 不得落到 evaluate_attribution（LLM judge）——那会把卡当归因文评。"""
    async def _boom(*_a: object, **_k: object) -> object:
        raise AssertionError("position 评分不应调用归因 LLM 评分")

    monkeypatch.setattr(flag_gate, "evaluate_attribution", _boom)
    gate_case = flag_gate.GateCase(case_id="c", case={}, ground_truth={"position_index": 3})
    score = await flag_gate._default_score(
        gate_case, {"structured": {"rhythm_card": {"position_index": 3}}}, agent_id="rhythm_master"
    )
    assert score == 1.0
