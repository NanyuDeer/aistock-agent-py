"""A4 收口单测：注入通道自证（S2）+ LLM 诊断仅作参考（标注待核）。

覆盖两处按「业界主流 + 北极星」对齐后的收口：

1. **注入自证（S2）**：方法卡注入本身是行为变更，先跑「不注入 vs 生产卡注入」的
   配对 A/B，不劣化才允许在生产打开 `method_card_injection_enabled`。
   —— 主流：离线 eval → shadow → canary 每步都要门禁；prompt 改动不得当配置直接上线。
2. **LLM 诊断仅作参考**：`generate_diagnosis` 接进来，但产物必须标注
   「AI 猜测，待人工核实」，且失败/空返回必须 fail-open（不阻断候选生成）。
   —— 北极星 §6.4：方法改动要结构化还原 + 冻结案例回放 + 版本化发布；
   主流：rubric 后置、LLM judge 与人工一致率达标前不得单独作数。

全部测试离线、确定性、不触网、不调真 LLM（诊断以注入替身替换）。
"""

from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

_METHODS_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "aistock_agent" / "prompts" / "methods"
)


def _record(
    case_id: str,
    *,
    tags: tuple[str, ...] = ("direction_wrong",),
    axes: tuple[str, ...] | None = ("direction",),
    gap: str = "方向不一致：标准答案=bearish，agent=bullish",
    agent_output: str = "今日大盘上涨，主因是情绪修复。",
    created_at: str = "2026-11-24T17:00:00+08:00",
) -> dict[str, Any]:
    detail: dict[str, Any] = {"error_tags": list(tags), "gap_analysis": gap}
    if axes is not None:
        detail["error_axes"] = list(axes)
    return {
        "case_id": case_id,
        "round": 1,
        "agent_id": "review",
        "score": 0.3,
        "score_detail": detail,
        "gap_analysis": gap,
        "agent_output": agent_output,
        "created_at": created_at,
        "is_failure": False,
    }


def _write_case(tmp_path: Path, case_id: str) -> None:
    case_dir = tmp_path / "cases" / "review"
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / f"{case_id}.json").write_text(
        json.dumps(
            {
                "case_id": case_id,
                "agent_id": "review",
                "event_title": "测试案例",
                "ground_truth_ref": f"gt_{case_id}",
            }
        ),
        encoding="utf-8",
    )
    gt_dir = tmp_path / "ground_truths"
    gt_dir.mkdir(parents=True, exist_ok=True)
    (gt_dir / f"gt_{case_id}.json").write_text(
        json.dumps({"attribution": {"direction": "bearish"}}), encoding="utf-8"
    )


class _ReplaySpy:
    """回放替身：按 extra_env 判断是「不注入臂」还是「注入臂」。"""

    def __init__(self, *, plain_text: str = "plain", injected_text: str = "injected") -> None:
        self.calls: list[dict[str, Any]] = []
        self._plain = plain_text
        self._injected = injected_text

    async def __call__(
        self, agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, Any]:
        self.calls.append({"case_id": case_id, "variant": variant_hash, "env": dict(extra_env)})
        injected = "REPLAY_METHOD_CARD_INJECT" in extra_env or (
            "REPLAY_METHOD_CARD_PATH" in extra_env
        )
        return {
            "agent_id": agent_id,
            "case_id": case_id,
            "final_response": self._injected if injected else self._plain,
        }


class _ScoreSpy:
    def __init__(self, mapping: dict[str, float]) -> None:
        self.mapping = mapping

    async def __call__(self, final_response: str, ground_truth: dict[str, Any]) -> Any:
        from aistock_agent.iterate.evaluator import ScoreDetail

        return ScoreDetail(0.0, 0.0, 0.0, self.mapping[final_response])


def _methods_dir_digest() -> str:
    digest = hashlib.sha256()
    for path in sorted(_METHODS_DIR.glob("*.yaml")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 1. 聚合带上确定性差距文本（免费、可审计）
# ---------------------------------------------------------------------------


def test_aggregate_collects_deterministic_gap_texts() -> None:
    """聚簇带上各案例的 gap_analysis（确定性证据，供人工复核直接读）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [
        _record("c1", gap="方向不一致：标准答案=bearish，agent=bullish"),
        _record("c2", gap="方向不一致：标准答案=bearish，agent=bullish"),
        _record("c3", gap="驱动要素覆盖不足：标准答案=['政策']"),
    ]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )

    assert len(clusters) == 1
    assert "方向不一致" in "；".join(clusters[0].diagnoses)
    assert "驱动要素覆盖不足" in "；".join(clusters[0].diagnoses)
    # 去重：同样文本不重复堆叠
    assert len(clusters[0].diagnoses) == len(set(clusters[0].diagnoses))


# ---------------------------------------------------------------------------
# 2. LLM 诊断：接进来但标注「AI 猜测，待人工核实」，且 fail-open
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_diagnose_cluster_merges_and_marks_ai_guess(tmp_path: Path) -> None:
    """诊断文本合并去重，产出必须带「AI 猜测，待人工核实」标记。"""
    from aistock_agent.iterate.method_learning import (
        aggregate_error_axes,
        diagnose_cluster,
    )

    records = [_record(f"c{i}") for i in range(3)]
    for i in range(3):
        _write_case(tmp_path, f"c{i}")
    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )

    async def _fake_diagnose(
        *, axes: list[str], agent_output: str, ground_truth: dict[str, Any] | None
    ) -> str:
        del axes, agent_output, ground_truth
        return "把情绪修复当主因，忽略了资金面"

    text = await diagnose_cluster(
        clusters[0], records=records, data_dir=tmp_path, diagnose=_fake_diagnose
    )

    assert "把情绪修复当主因" in text
    assert "AI 猜测" in text
    assert "待人工核实" in text


@pytest.mark.asyncio
async def test_diagnose_cluster_fail_open_on_empty(tmp_path: Path) -> None:
    """LLM 返回空（失败降级）→ 空串，不编造、不阻断。"""
    from aistock_agent.iterate.method_learning import (
        aggregate_error_axes,
        diagnose_cluster,
    )

    records = [_record(f"c{i}") for i in range(3)]
    for i in range(3):
        _write_case(tmp_path, f"c{i}")
    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )

    async def _empty_diagnose(**kwargs: Any) -> str:
        del kwargs
        return ""

    assert (
        await diagnose_cluster(
            clusters[0], records=records, data_dir=tmp_path, diagnose=_empty_diagnose
        )
        == ""
    )


@pytest.mark.asyncio
async def test_run_method_learning_marks_llm_diagnosis_as_guess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """闭环产候选时，LLM 诊断进 change_summary 且明确标注是猜测。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate import method_learning as ml

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    monkeypatch.setattr(settings, "method_learning_min_axis_hits", 3)
    monkeypatch.setattr(settings, "method_learning_ab_case_ids", ["c0", "c1"])

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    for i in range(3):
        (exp_dir / f"c{i}_r1_baseline.json").write_text(
            json.dumps(_record(f"c{i}")), encoding="utf-8"
        )
    for case_id in ("c0", "c1"):
        _write_case(tmp_path, case_id)

    async def _fake_diagnose(**kwargs: Any) -> str:
        del kwargs
        return "忽略了资金面收缩"

    results = await ml.run_method_learning(
        data_dir=tmp_path,
        today=datetime.date(2026, 11, 24),
        replay=_ReplaySpy(),
        score=_ScoreSpy({"plain": 0.5, "injected": 0.6}),
        diagnose=_fake_diagnose,
    )

    assert len(results) == 1
    summary = results[0].candidate.change_summary
    assert "忽略了资金面收缩" in summary
    assert "AI 猜测" in summary


# ---------------------------------------------------------------------------
# 3. 注入自证（S2）：不注入 vs 生产卡注入
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_injection_selfcheck_arms_and_promote(tmp_path: Path) -> None:
    """旧臂不注入、新臂注入生产卡；不劣化 → 允许开注入。"""
    from aistock_agent.iterate.method_learning import run_injection_selfcheck

    case_ids = ["c0", "c1"]
    for case_id in case_ids:
        _write_case(tmp_path, case_id)
    replay = _ReplaySpy()
    digest_before = _methods_dir_digest()

    check = await run_injection_selfcheck(
        agent_id="review",
        method_id="market_trace",
        case_ids=case_ids,
        data_dir=tmp_path,
        replay=replay,
        score=_ScoreSpy({"plain": 0.5, "injected": 0.6}),
    )

    assert check.skipped_reason == ""
    assert check.comparison is not None and check.comparison.promote is True
    # 两臂：第一臂无注入 env，第二臂注入生产卡
    assert all("REPLAY_METHOD_CARD_INJECT" not in c["env"] for c in replay.calls[0::2])
    assert all(c["env"].get("REPLAY_METHOD_CARD_INJECT") == "1" for c in replay.calls[1::2])
    # 自证不改生产方法卡
    assert _methods_dir_digest() == digest_before
    # 证据落盘（人工可查）
    assert list((tmp_path / "method_candidates" / "_injection_selfcheck").glob("*.json"))


@pytest.mark.asyncio
async def test_injection_selfcheck_rejects_when_degraded(tmp_path: Path) -> None:
    """注入后劣化 → promote=False（不许在生产打开注入）。"""
    from aistock_agent.iterate.method_learning import run_injection_selfcheck

    _write_case(tmp_path, "c0")

    check = await run_injection_selfcheck(
        agent_id="review",
        method_id="market_trace",
        case_ids=["c0"],
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"plain": 0.7, "injected": 0.4}),
    )

    assert check.comparison is not None
    assert check.comparison.promote is False
    assert check.comparison.degraded_case_ids == ["c0"]


@pytest.mark.asyncio
async def test_injection_selfcheck_fails_closed_without_cases(tmp_path: Path) -> None:
    """固定案例集为空 → 不跑回放、不出结论（不能凭感觉开注入）。"""
    from aistock_agent.iterate.method_learning import run_injection_selfcheck

    replay = _ReplaySpy()
    check = await run_injection_selfcheck(
        agent_id="review",
        method_id="market_trace",
        case_ids=[],
        data_dir=tmp_path,
        replay=replay,
        score=_ScoreSpy({"plain": 0.5, "injected": 0.6}),
    )

    assert check.skipped_reason == "no_ab_cases"
    assert replay.calls == []


@pytest.mark.asyncio
async def test_injection_selfcheck_fails_closed_when_method_card_missing(
    tmp_path: Path,
) -> None:
    """方法卡不存在 → fail-closed（没有卡就没有注入可言）。"""
    from aistock_agent.iterate.method_learning import run_injection_selfcheck

    _write_case(tmp_path, "c0")
    check = await run_injection_selfcheck(
        agent_id="review",
        method_id="not_a_method",
        case_ids=["c0"],
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"plain": 0.5, "injected": 0.6}),
    )

    assert check.skipped_reason.startswith("method_card_missing")


# ---------------------------------------------------------------------------
# 4. 诊断开关（成本 / 模型异常时的 kill switch）
# ---------------------------------------------------------------------------


def test_diagnosis_flag_defaults_on() -> None:
    """按用户 2026-11-29 决策：AI 诊断默认开（仅作参考）。"""
    from aistock_agent.config import settings

    assert settings.method_learning_diagnosis_enabled is True


@pytest.mark.asyncio
async def test_diagnosis_disabled_skips_llm_entirely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关掉诊断开关 → 一次都不调 LLM，聚簇退化为纯确定性差距文本。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import (
        aggregate_error_axes,
        diagnose_cluster,
    )

    monkeypatch.setattr(settings, "method_learning_diagnosis_enabled", False)
    records = [_record(f"c{i}") for i in range(3)]
    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )

    def _must_not_be_called(*args: Any, **kwargs: Any) -> str:
        raise AssertionError("诊断开关关闭时不得调用 LLM")

    monkeypatch.setattr(
        "aistock_agent.research.verification.error_retrieval.generate_diagnosis",
        _must_not_be_called,
    )

    assert await diagnose_cluster(clusters[0], records=records, data_dir=tmp_path) == ""
