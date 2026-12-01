"""A4 方法学习闭环单测：error_tags/轴 按周聚合 → draft 候选 → 离线 A/B → 晋级门禁。

覆盖 spec（`docs/archive/2026-11/specs/2026-11-28-a4-method-learning-loop-spec.md`）§4 验收：

1. flag 开启时按「方向轴 + 周窗口」聚合，某轴 ≥3 次才触发候选；
2. 候选恒为 draft（``draft=True`` / 不写生产方法卡），change_summary 复用
   ``candidate_from_error_axes``；
3. 离线 A/B 用**固定案例集**回放，``compare_method_ab`` 判「新卡不劣于旧卡才晋级」，
   退化案例被列出；
4. ``promote_after_ab`` 达标 → ``ab_passed``（仅"可提交人工复核"），**绝不写**
   ``prompts/methods/*.yaml``；
5. flag 关闭 → 闭环不启动（零回归）。

全部测试离线、确定性、不触网、不调 LLM（回放与打分以注入替身替换）。
"""

from __future__ import annotations

import datetime
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from aistock_agent.iterate.candidates import MethodCandidate
from aistock_agent.iterate.evaluator import ScoreDetail

_METHODS_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "aistock_agent" / "prompts" / "methods"
)


async def _no_diagnosis(**kwargs: Any) -> str:
    """诊断替身：返回空（单测不触网、不调 LLM，等价于"AI 诊断不可用"降级路径）。"""
    del kwargs
    return ""


# ---------------------------------------------------------------------------
# 夹具：实验记录（同 data/experiments/*.json 形状）与回放/打分替身
# ---------------------------------------------------------------------------


def _record(
    case_id: str,
    *,
    agent_id: str = "review",
    tags: tuple[str, ...] = (),
    axes: tuple[str, ...] | None = None,
    created_at: str = "2026-11-24T17:00:00+08:00",
    round_no: int = 1,
    is_failure: bool = False,
    score: float = 0.3,
) -> dict[str, Any]:
    """构造一条实验记录；``axes=None`` 模拟迁移前旧记录（无 error_axes 字段）。"""
    detail: dict[str, Any] = {"error_tags": list(tags)}
    if axes is not None:
        detail["error_axes"] = list(axes)
    return {
        "case_id": case_id,
        "round": round_no,
        "agent_id": agent_id,
        "score": score,
        "score_detail": detail,
        "created_at": created_at,
        "is_failure": is_failure,
    }


def _record_with_error(case_id: str, **kwargs: Any) -> dict[str, Any]:
    """一条「方向判错」的基线轮记录（最小可用错误样本）。"""
    kwargs.setdefault("tags", ("direction_wrong",))
    return _record(case_id, **kwargs)


class _ReplaySpy:
    """回放替身：按 extra_env 区分新/旧臂，记录调用顺序。"""

    def __init__(self, *, old_score_text: str = "old", new_score_text: str = "new") -> None:
        self.calls: list[dict[str, str]] = []
        self._old = old_score_text
        self._new = new_score_text

    async def __call__(
        self, agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, Any]:
        self.calls.append({"agent_id": agent_id, "case_id": case_id, "env": str(extra_env)})
        text = self._new if "REPLAY_METHOD_CARD_PATH" in extra_env else self._old
        return {"agent_id": agent_id, "case_id": case_id, "final_response": text}


class _ScoreSpy:
    """打分替身：从 final_response 文本映射到固定分（不跑 LLM）。"""

    def __init__(self, mapping: dict[str, float]) -> None:
        self.mapping = mapping
        self.calls: list[str] = []

    async def __call__(self, final_response: str, ground_truth: dict[str, Any]) -> ScoreDetail:
        self.calls.append(final_response)
        total = self.mapping[final_response]
        return ScoreDetail(0.0, 0.0, 0.0, total)


# ---------------------------------------------------------------------------
# 1. 按「方向轴 + 周窗口」聚合
# ---------------------------------------------------------------------------


def test_aggregate_triggers_only_when_axis_reaches_threshold() -> None:
    """同一方向轴累计 3 次才产出聚簇；2 次不产出（避免单条打补丁）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [_record_with_error(f"case_{i}") for i in range(3)]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert len(clusters) == 1
    assert clusters[0].method_id == "market_trace"
    assert clusters[0].axis == "direction"
    assert clusters[0].count == 3
    assert clusters[0].case_ids == ("case_0", "case_1", "case_2")

    two_only = aggregate_error_axes(
        records[:2],
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert two_only == []


def test_aggregate_ignores_out_of_window_records() -> None:
    """周窗口外的记录不参与聚合（窗口可配，默认一周）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [
        _record_with_error("case_in_1", created_at="2026-11-24T17:00:00+08:00"),
        _record_with_error("case_in_2", created_at="2026-11-20T17:00:00+08:00"),
        _record_with_error("case_in_3", created_at="2026-11-18T17:00:00+08:00"),
        _record_with_error("case_out", created_at="2026-11-10T17:00:00+08:00"),
    ]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert [c.case_ids for c in clusters] == [("case_in_1", "case_in_2", "case_in_3")]


def test_aggregate_only_counts_baseline_rounds() -> None:
    """只统计基线轮（round=1）：变体轮的错误反映实验补丁，不是生产方法。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [
        _record_with_error("case_1"),
        _record_with_error("case_1", round_no=2),
        _record_with_error("case_2", round_no=3),
        _record_with_error("case_3", round_no=1),
    ]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=2,
    )
    # 只有 case_1(r1) 与 case_3(r1) 计入 → 2 次，够 min_hits=2
    assert clusters[0].count == 2
    assert clusters[0].case_ids == ("case_1", "case_3")


def test_aggregate_counts_case_once_per_axis() -> None:
    """同一案例被重复回放多次，同一轴只算一次（防重复回放灌水）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [_record_with_error("case_same") for _ in range(5)]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert clusters == []


def test_aggregate_falls_back_to_tags_for_legacy_records() -> None:
    """迁移前旧记录没有 error_axes → 由固定标签映射到轴（向后兼容）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [_record(f"case_{i}", tags=("cause_wrong",)) for i in range(3)]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert [c.axis for c in clusters] == ["cause"]


def test_aggregate_prefers_explicit_axes_and_skips_unmapped_agents() -> None:
    """有 error_axes 时以轴为准；无方法路由的 agent 直接跳过（不猜归属）。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [
        _record("case_a", axes=("timing",)),
        _record("case_b", axes=("timing",)),
        _record("case_c", axes=("timing",)),
        # event_analyst 在静态路由里没有方法卡 → 不归属任何方法
        _record("case_e1", agent_id="event_analyst", axes=("timing",)),
        _record("case_e2", agent_id="event_analyst", axes=("timing",)),
        _record("case_e3", agent_id="event_analyst", axes=("timing",)),
    ]

    clusters = aggregate_error_axes(
        records,
        window_start=datetime.date(2026, 11, 18),
        window_end=datetime.date(2026, 11, 24),
        min_hits=3,
    )
    assert len(clusters) == 1
    assert clusters[0].method_id == "market_trace"
    assert clusters[0].axis == "timing"


def test_aggregate_skips_failed_rounds() -> None:
    """回放失败轮（is_failure）不参与聚合——那是基建故障，不是方法错误。"""
    from aistock_agent.iterate.method_learning import aggregate_error_axes

    records = [_record_with_error(f"case_{i}", is_failure=True) for i in range(5)]

    assert (
        aggregate_error_axes(
            records,
            window_start=datetime.date(2026, 11, 18),
            window_end=datetime.date(2026, 11, 24),
            min_hits=3,
        )
        == []
    )


def test_load_experiment_records_reads_dir_and_skips_broken_files(tmp_path: Path) -> None:
    """实验记录从 data/experiments/*.json 读入；坏文件跳过不崩。"""
    from aistock_agent.iterate.method_learning import load_experiment_records

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    (exp_dir / "a_r1_baseline.json").write_text(
        json.dumps(_record_with_error("case_a")), encoding="utf-8"
    )
    (exp_dir / "b_broken.json").write_text("{not json", encoding="utf-8")

    records = load_experiment_records(tmp_path)

    assert [r["case_id"] for r in records] == ["case_a"]


# ---------------------------------------------------------------------------
# 2. 聚簇 → draft 候选（复用 candidate_from_error_axes，绝不写生产）
# ---------------------------------------------------------------------------


def test_candidate_from_cluster_is_draft_and_uses_axes_wording() -> None:
    """候选恒为 draft；change_summary 由轴措辞 + 诊断文本拼出。"""
    from aistock_agent.iterate.method_learning import (
        ErrorAxisCluster,
        candidate_from_cluster,
    )

    cluster = ErrorAxisCluster(
        method_id="market_trace",
        axis="direction",
        count=3,
        case_ids=("c1", "c2", "c3"),
        run_ids=("c1#r1", "c2#r1", "c3#r1"),
        diagnoses=("把情绪当主因",),
    )

    candidate = candidate_from_cluster(
        cluster, candidate_id="cand_1", new_method_version="2"
    )

    assert isinstance(candidate, MethodCandidate)
    assert candidate.status == "draft"
    assert candidate.draft is True
    assert candidate.applied_to_production is False
    assert candidate.feature_id == "market_trace"
    assert "方向判定" in candidate.change_summary
    assert "把情绪当主因" in candidate.change_summary
    assert candidate.source_run_ids == ["c1#r1", "c2#r1", "c3#r1"]


def test_synthesize_candidate_card_is_pure_and_changes_rendered_field() -> None:
    """候选卡由生产卡确定性派生：不改入参，且差异落在会被注入渲染的字段里。"""
    from aistock_agent.iterate.method_learning import synthesize_candidate_card
    from aistock_agent.research.methods.method_selector import load_method_card

    base = load_method_card("market_trace")
    assert base
    before = json.dumps(base, ensure_ascii=False, sort_keys=True)

    card = synthesize_candidate_card(base, change_summary="修正方向判定", version="2")

    assert json.dumps(base, ensure_ascii=False, sort_keys=True) == before  # 纯函数
    assert card["version"] == "2"
    assert len(card["research_steps"]) == len(base["research_steps"]) + 1
    assert "修正方向判定" in card["research_steps"][0]


def test_candidate_card_diff_survives_render_truncation() -> None:
    """长卡（步骤数已达渲染上限）也必须渲染出差异，否则两臂相同 → 假 A/B。"""
    from aistock_agent.iterate.method_learning import synthesize_candidate_card
    from aistock_agent.research.methods.method_prompt import render_method_section

    long_card = {
        "method_id": "market_trace",
        "version": "1",
        "name": "长卡",
        "research_steps": [f"步骤 {i}" for i in range(10)],
        "evidence_requirements": ["每条假设至少 1 条证据"],
        "falsification_conditions": ["时间顺序矛盾"],
        "stop_conditions": ["证据不足降级"],
        "failure_cases": ["把外围情绪当主因"],
    }

    candidate_card = synthesize_candidate_card(
        long_card, change_summary="补充方向校验 XYZ", version="2"
    )

    assert render_method_section(long_card) != render_method_section(candidate_card)
    assert "补充方向校验 XYZ" in render_method_section(candidate_card)


# ---------------------------------------------------------------------------
# 3. 离线 A/B：固定案例集 + 退化案例列出 +
#    fail-closed（案例缺失/回放失败绝不产出 ab_passed）
# ---------------------------------------------------------------------------


def _draft_candidate(version: str = "2") -> MethodCandidate:
    from aistock_agent.research.methods.evaluator import candidate_from_error_axes

    return candidate_from_error_axes(
        candidate_id="cand_ab",
        feature_id="market_trace",
        new_method_version=version,
        axes=["direction"],
        diagnosis_text="把情绪当主因",
        source_run_ids=["c1#r1"],
    )


def _write_case(tmp_path: Path, case_id: str) -> None:
    """落一个最小案例 + 标准答案（A/B 只需 case_id/ground_truth_ref 可读）。"""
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


@pytest.mark.asyncio
async def test_method_ab_promotes_when_new_card_not_worse(tmp_path: Path) -> None:
    """新卡不劣于旧卡 → ab_passed；仍不写生产方法卡。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    case_ids = ["case_1", "case_2"]
    for case_id in case_ids:
        _write_case(tmp_path, case_id)
    digest_before = _methods_dir_digest()

    result = await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=case_ids,
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert result.skipped_reason == ""
    assert result.comparison is not None
    assert result.comparison.promote is True
    assert result.candidate.status == "ab_passed"
    assert result.candidate.applied_to_production is False
    # 生产方法卡零改动（红线）
    assert _methods_dir_digest() == digest_before


@pytest.mark.asyncio
async def test_method_ab_rejects_and_lists_degraded_cases(tmp_path: Path) -> None:
    """任一案例退化 → 不晋级，候选置 rejected 并列出退化案例。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    case_ids = ["case_1", "case_2"]
    for case_id in case_ids:
        _write_case(tmp_path, case_id)

    result = await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=case_ids,
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.6, "new": 0.4}),
    )

    assert result.comparison is not None
    assert result.comparison.promote is False
    assert result.candidate.status == "rejected"
    assert result.comparison.degraded_case_ids  # 退化案例被列出


@pytest.mark.asyncio
async def test_method_ab_fails_closed_without_cases(tmp_path: Path) -> None:
    """固定案例集为空 → 不跑回放、不晋级，候选停在 draft。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    replay = _ReplaySpy()
    result = await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=[],
        data_dir=tmp_path,
        replay=replay,
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert result.skipped_reason == "no_ab_cases"
    assert result.candidate.status == "draft"
    assert replay.calls == []


@pytest.mark.asyncio
async def test_method_ab_fails_closed_when_case_missing(tmp_path: Path) -> None:
    """固定案例集里有案例读不到 → fail-closed，绝不产出 ab_passed。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    _write_case(tmp_path, "case_1")

    result = await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=["case_1", "case_missing"],
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert result.skipped_reason.startswith("ab_case_unavailable")
    assert result.candidate.status == "draft"


@pytest.mark.asyncio
async def test_method_ab_fails_closed_when_replay_failed(tmp_path: Path) -> None:
    """回放超时/子进程失败 → fail-closed，不把 0 分当"退化"直接否决也不晋级。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    _write_case(tmp_path, "case_1")

    async def _broken_replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: dict[str, str]
    ) -> dict[str, Any]:
        del agent_id, case_id, variant_hash, extra_env
        return {"timed_out": True, "final_response": ""}

    result = await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=["case_1"],
        data_dir=tmp_path,
        replay=_broken_replay,
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert result.skipped_reason.startswith("ab_replay_failed")
    assert result.candidate.status == "draft"


@pytest.mark.asyncio
async def test_method_ab_runs_both_arms_with_card_injection(tmp_path: Path) -> None:
    """两臂都开注入（旧卡用生产卡，新卡用临时候选卡），差异来自候选卡而非开关。"""
    from aistock_agent.iterate.method_learning import run_method_ab

    _write_case(tmp_path, "case_1")
    replay = _ReplaySpy()

    await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=["case_1"],
        data_dir=tmp_path,
        replay=replay,
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert len(replay.calls) == 2
    old_env, new_env = replay.calls[0]["env"], replay.calls[1]["env"]
    assert "REPLAY_METHOD_CARD_INJECT" in old_env
    assert "REPLAY_METHOD_CARD_PATH" in new_env
    # 临时候选卡落在数据目录，不落在 prompts/methods/
    assert "prompts" not in new_env


# ---------------------------------------------------------------------------
# 4. 编排入口：flag 关闭零回归
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_method_learning_disabled_does_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flag 关闭 → 不聚合、不回放、不产候选（iterate 流程与改造前一致）。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import run_method_learning

    monkeypatch.setattr(settings, "method_learning_enabled", False)
    replay = _ReplaySpy()

    results = await run_method_learning(
        data_dir=tmp_path, replay=replay, score=_ScoreSpy({"old": 0.5, "new": 0.6})
    )

    assert results == []
    assert replay.calls == []


@pytest.mark.asyncio
async def test_run_method_learning_enabled_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flag 开启 + 某轴达阈值 → 产 draft 候选并跑 A/B（A/B 达标记 ab_passed）。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import run_method_learning

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    monkeypatch.setattr(settings, "method_learning_min_axis_hits", 3)
    monkeypatch.setattr(settings, "method_learning_window_days", 7)
    monkeypatch.setattr(settings, "method_learning_ab_case_ids", ["case_1", "case_2"])

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    for i in range(3):
        (exp_dir / f"case_{i}_r1_baseline.json").write_text(
            json.dumps(
                _record_with_error(
                    f"case_ab_{i}", created_at="2026-11-24T17:00:00+08:00"
                )
            ),
            encoding="utf-8",
        )
    for case_id in ("case_1", "case_2"):
        _write_case(tmp_path, case_id)

    results = await run_method_learning(
        data_dir=tmp_path,
        today=datetime.date(2026, 11, 24),
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.55}),
        diagnose=_no_diagnosis,  # 单测不调 LLM（诊断本身在 injection 测试里覆盖）
    )

    assert len(results) == 1
    assert results[0].candidate.status == "ab_passed"
    # 候选 + 候选卡 + A/B 证据落盘（人工复核用），但生产方法卡不动
    cand_dir = tmp_path / "method_candidates"
    written = {p.name for p in cand_dir.rglob("*.json")}
    assert {"candidate.json", "ab_comparison.json", "candidate_card.json"} <= written


# ---------------------------------------------------------------------------
# 5. 方法卡注入通道（让 A/B 有真实差异，且默认不改变生产）
# ---------------------------------------------------------------------------


def test_method_section_empty_when_injection_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认（无 env、flag 关）→ 空串，review prompt 与改造前逐字节相同。"""
    from aistock_agent.config import settings
    from aistock_agent.research.methods.method_prompt import method_section_for

    monkeypatch.delenv("REPLAY_METHOD_CARD_PATH", raising=False)
    monkeypatch.delenv("REPLAY_METHOD_CARD_INJECT", raising=False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)

    assert method_section_for("review") == ""


def test_method_section_renders_production_card_when_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开注入（无路径覆盖）→ 渲染生产方法卡的研究步骤/反证条件等。"""
    from aistock_agent.research.methods.method_prompt import method_section_for

    monkeypatch.delenv("REPLAY_METHOD_CARD_PATH", raising=False)
    monkeypatch.setenv("REPLAY_METHOD_CARD_INJECT", "1")

    section = method_section_for("review")

    assert "市场追因" in section
    assert "研究步骤" in section
    assert "反证条件" in section
    assert "形成 2-3 条竞争假设" in section  # 来自 prompts/methods/market_trace.yaml


def test_method_section_prefers_replay_card_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REPLAY_METHOD_CARD_PATH 指向临时候选卡时，以候选卡为准（回放专用）。"""
    from aistock_agent.research.methods.method_prompt import method_section_for

    card = {
        "method_id": "market_trace",
        "version": "2",
        "name": "市场追因-候选",
        "research_steps": ["先做候选卡独有校验 ABC"],
        "evidence_requirements": ["每条假设至少 1 条证据"],
        "falsification_conditions": ["时间顺序矛盾"],
        "stop_conditions": ["证据不足降级"],
        "failure_cases": ["把外围情绪当主因"],
    }
    path = tmp_path / "candidate_card.json"
    path.write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("REPLAY_METHOD_CARD_PATH", str(path))

    section = method_section_for("review")

    assert "先做候选卡独有校验 ABC" in section
    assert "v2" in section


def test_method_section_unknown_agent_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """没有静态方法路由的 worker → 无卡可注入，返回空串（不猜）。"""
    from aistock_agent.research.methods.method_prompt import method_section_for

    monkeypatch.setenv("REPLAY_METHOD_CARD_INJECT", "1")

    assert method_section_for("event_analyst") == ""


def test_review_prompt_composition_is_identity_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review 的 prompt 组装：注入关闭时原样返回（零回归的接线断言）。"""
    from aistock_agent.config import settings

    monkeypatch.delenv("REPLAY_METHOD_CARD_PATH", raising=False)
    monkeypatch.delenv("REPLAY_METHOD_CARD_INJECT", raising=False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)

    from aistock_agent.agents.workers import review as review_module

    base = "BASE_PROMPT"
    assert review_module._with_method_section(base) == base


def test_review_prompt_composition_appends_section_when_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review 的 prompt 组装：注入开启时把方法卡小节追加到原 prompt 之后。"""
    monkeypatch.setenv("REPLAY_METHOD_CARD_INJECT", "1")

    from aistock_agent.agents.workers import review as review_module

    composed = review_module._with_method_section("BASE_PROMPT")

    assert composed.startswith("BASE_PROMPT")
    assert "市场追因" in composed


# ---------------------------------------------------------------------------
# 6. 评分器补 error_axes（聚合的结构化输入，additive 零回归）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_score_detail_carries_error_axes(monkeypatch: pytest.MonkeyPatch) -> None:
    """evaluate_attribution 同时产出方向轴（聚合按轴，标签保留兼容）。

    D14 口径：confidence 轴看 **agent 自报置信度**（不是 GT confidence）；
    因此必须通过 ``agent_structured`` 传入自报值，overconfidence 才成立。
    """
    from aistock_agent.iterate import evaluator as evaluator_module

    async def _fake_extract(text: str) -> dict[str, Any]:
        del text
        return {"direction": "bullish", "sectors": [], "drivers": []}

    monkeypatch.setattr(evaluator_module, "extract_agent_attribution", _fake_extract)

    detail = await evaluator_module.evaluate_attribution(
        "agent output",
        {
            "attribution": {"direction": "bearish", "affected_sectors": [], "drivers": []},
            "confidence": "high",
        },
        agent_structured={"confidence": "high"},
    )

    assert detail.error_axes == ("direction", "confidence")
    assert "direction_wrong" in detail.error_tags


def test_score_detail_payload_includes_error_axes() -> None:
    """落盘的 score_detail 带上 error_axes（供周聚合读取）。"""
    from aistock_agent.iterate.evaluator import ScoreDetail, score_detail_payload

    payload = score_detail_payload(ScoreDetail(0.0, 0.0, 0.0, 0.0, error_axes=("direction",)))

    assert payload["error_axes"] == ["direction"]


def _methods_dir_digest() -> str:
    """prompts/methods 目录内容指纹：证明闭环从不改生产方法卡。"""
    digest = hashlib.sha256()
    for path in sorted(_METHODS_DIR.glob("*.yaml")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# 7. 调度接线：flag 关闭不注册周 job（调度表零变化）
# ---------------------------------------------------------------------------


def test_scheduler_registers_method_learning_job_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """flag 关闭 → 只有既有两个 job；开启 → 追加 method_learning 周 job。"""
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from aistock_agent.config import settings
    from aistock_agent.iterate.scheduler import register_iterate_jobs

    monkeypatch.setattr(settings, "method_learning_enabled", False)
    off = AsyncIOScheduler()
    register_iterate_jobs(off)
    assert off.get_job("iterate_daily") is not None
    assert off.get_job("method_learning") is None

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    on = AsyncIOScheduler()
    register_iterate_jobs(on)
    assert on.get_job("method_learning") is not None


@pytest.mark.asyncio
async def test_method_learning_task_noop_when_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """周任务在 flag 关闭时直接返回，不触发聚合与回放。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate import scheduler as scheduler_module

    monkeypatch.setattr(settings, "method_learning_enabled", False)
    called: list[int] = []

    async def _spy(**kwargs: Any) -> list[Any]:
        called.append(1)
        return []

    monkeypatch.setattr(
        "aistock_agent.iterate.method_learning.run_method_learning", _spy
    )

    await scheduler_module._run_method_learning_task()

    assert called == []


@pytest.mark.asyncio
async def test_run_method_learning_skips_method_without_iterable_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有可迭代 agent 的方法不回放：只留 draft 候选 + 原因。

    B6 阶段 1 删除了 macro_overview 占位卡（morning 静态路由同步移除），
    这里改用「显式映射到空 agent」模拟仍无可回放入口的方法。
    """
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import run_method_learning

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    monkeypatch.setattr(settings, "method_learning_min_axis_hits", 3)
    monkeypatch.setattr(settings, "method_learning_ab_case_ids", ["case_1"])

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    for i in range(3):
        (exp_dir / f"m{i}_r1_baseline.json").write_text(
            json.dumps(
                _record(f"case_m{i}", agent_id="review", tags=("direction_wrong",))
            ),
            encoding="utf-8",
        )

    replay = _ReplaySpy()
    results = await run_method_learning(
        data_dir=tmp_path,
        today=datetime.date(2026, 11, 24),
        replay=replay,
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
        diagnose=_no_diagnosis,
        agent_for_method={"market_trace": ""},
    )

    assert len(results) == 1
    assert results[0].skipped_reason == "no_iterable_agent:market_trace"
    assert results[0].candidate.status == "draft"
    assert replay.calls == []

# ---------------------------------------------------------------------------
# 8. 人工复核待办：ab_passed 候选 → 待发布版本号（只读，复用 next_promoted_version）
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pending_promotions_lists_ab_passed_versions_only(tmp_path: Path) -> None:
    """人工复核待办只列 ab_passed 的方法与版本；生产方法卡仍然零改动。"""
    from aistock_agent.iterate.method_learning import (
        pending_promotions,
        run_method_ab,
    )

    case_ids = ["case_1", "case_2"]
    for case_id in case_ids:
        _write_case(tmp_path, case_id)
    digest_before = _methods_dir_digest()

    await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=case_ids,
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert pending_promotions(tmp_path) == {"market_trace": "2"}
    assert _methods_dir_digest() == digest_before


@pytest.mark.asyncio
async def test_pending_promotions_empty_when_candidate_rejected(tmp_path: Path) -> None:
    """A/B 被否决 → 待办为空（不把否决的候选当作可发布）。"""
    from aistock_agent.iterate.method_learning import (
        pending_promotions,
        run_method_ab,
    )

    _write_case(tmp_path, "case_1")

    await run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=["case_1"],
        data_dir=tmp_path,
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.6, "new": 0.4}),
    )

    assert pending_promotions(tmp_path) == {}


# ---------------------------------------------------------------------------
# 9. 方法卡质量门禁：A/B 前先验结构完整性（缺必备字段 → fail-closed）
# ---------------------------------------------------------------------------


def test_production_method_cards_are_evaluable() -> None:
    """两张生产卡都具备全部必备字段（接线不会立刻阻断）。"""
    from aistock_agent.research.methods.evaluator import evaluate_method_card
    from aistock_agent.research.methods.method_selector import (
        list_method_ids,
        load_method_card,
    )

    ids = list_method_ids()
    assert ids
    for method_id in ids:
        evaluation = evaluate_method_card(load_method_card(method_id))
        assert evaluation.evaluable, f"{method_id} 缺字段 {evaluation.missing_fields}"


@pytest.mark.asyncio
async def test_method_ab_fails_closed_when_card_not_evaluable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """方法卡缺必备字段 → 不跑回放、不晋级，skipped_reason=card_not_evaluable。"""
    from aistock_agent.iterate import method_learning

    _write_case(tmp_path, "case_1")
    incomplete_card = {
        "method_id": "market_trace",
        "version": "1",
        "name": "残缺卡",
        "research_steps": ["先冻结事实"],
        # 缺 applicable_problems / evidence_requirements / falsification_conditions
        # / stop_conditions / failure_cases
    }
    monkeypatch.setattr(
        method_learning, "load_method_card", lambda _method_id: dict(incomplete_card)
    )
    replay = _ReplaySpy()

    result = await method_learning.run_method_ab(
        _draft_candidate(),
        agent_id="review",
        method_id="market_trace",
        case_ids=["case_1"],
        data_dir=tmp_path,
        replay=replay,
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
    )

    assert result.skipped_reason == "card_not_evaluable"
    assert result.candidate.status == "draft"
    assert replay.calls == []


# ---------------------------------------------------------------------------
# 10. 召回证据：聚簇诊断 → 双路召回命中写进候选证据，但绝不自动切卡
# ---------------------------------------------------------------------------


def test_candidate_from_cluster_appends_retrieval_hits_to_summary() -> None:
    """召回命中进 change_summary（供人工复核），不改变 feature_id。"""
    from aistock_agent.iterate.method_learning import (
        ErrorAxisCluster,
        candidate_from_cluster,
    )
    from aistock_agent.research.verification.error_retrieval import MethodCardHit

    cluster = ErrorAxisCluster(
        method_id="market_trace",
        axis="cause",
        count=3,
        case_ids=("c1", "c2", "c3"),
    )
    hits = [
        MethodCardHit(
            method_id="general_verification",
            axis_score=0.2,
            text_score=0.4,
            score=0.28,
        )
    ]

    candidate = candidate_from_cluster(
        cluster,
        candidate_id="cand_recall",
        new_method_version="2",
        retrieval_hits=hits,
    )

    assert candidate.feature_id == "market_trace"  # 切卡只由人工决定
    assert "召回" in candidate.change_summary
    assert "general_verification" in candidate.change_summary


def _write_experiment_records(
    data_dir: Path, *, axes: tuple[str, ...], count: int = 3
) -> None:
    exp_dir = data_dir / "experiments"
    exp_dir.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (exp_dir / f"rec_{i}_r1.json").write_text(
            json.dumps(_record(f"case_rec_{i}", axes=axes)), encoding="utf-8"
        )


@pytest.mark.asyncio
async def test_run_method_learning_records_retrieval_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """诊断命中方法卡锚词 → candidate.json 带非空 retrieval_hits，method_id 不变。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import run_method_learning

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    monkeypatch.setattr(settings, "method_learning_min_axis_hits", 3)
    monkeypatch.setattr(settings, "method_learning_window_days", 7)
    _write_experiment_records(tmp_path, axes=("cause",))

    async def _hit_diagnosis(**kwargs: Any) -> str:
        del kwargs
        return "把外围情绪当成了结构性根源"

    results = await run_method_learning(
        data_dir=tmp_path,
        today=datetime.date(2026, 11, 24),
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
        diagnose=_hit_diagnosis,
        agent_for_method={"market_trace": ""},
    )

    assert len(results) == 1
    run = results[0]
    assert run.candidate.feature_id == "market_trace"  # 不自动切卡
    payload = json.loads(
        (
            tmp_path / "method_candidates" / run.candidate.candidate_id / "candidate.json"
        ).read_text(encoding="utf-8")
    )
    assert payload["method_id"] == "market_trace"
    assert payload["retrieval_hits"], "召回命中应落盘为证据"
    assert payload["retrieval_hits"][0]["method_id"] == "market_trace"
    assert run.candidate.change_summary.count("召回") >= 1


@pytest.mark.asyncio
async def test_run_method_learning_empty_retrieval_hits_when_no_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """诊断不命中任何卡 → retrieval_hits 为空列表，且闭环照常产出候选不报错。"""
    from aistock_agent.config import settings
    from aistock_agent.iterate.method_learning import run_method_learning

    monkeypatch.setattr(settings, "method_learning_enabled", True)
    monkeypatch.setattr(settings, "method_learning_min_axis_hits", 3)
    monkeypatch.setattr(settings, "method_learning_window_days", 7)
    # scope 轴在现役两张卡里无锚词 → 双路召回必然空（不会因轴匹配兜底出假命中）
    _write_experiment_records(tmp_path, axes=("scope",))

    async def _miss_diagnosis(**kwargs: Any) -> str:
        del kwargs
        return "天气不错"

    results = await run_method_learning(
        data_dir=tmp_path,
        today=datetime.date(2026, 11, 24),
        replay=_ReplaySpy(),
        score=_ScoreSpy({"old": 0.5, "new": 0.6}),
        diagnose=_miss_diagnosis,
        agent_for_method={"market_trace": ""},
    )

    assert len(results) == 1
    run = results[0]
    payload = json.loads(
        (
            tmp_path / "method_candidates" / run.candidate.candidate_id / "candidate.json"
        ).read_text(encoding="utf-8")
    )
    assert payload["retrieval_hits"] == []
    assert run.candidate.feature_id == "market_trace"
