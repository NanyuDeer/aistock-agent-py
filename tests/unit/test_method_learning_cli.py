"""A4 方法学习闭环 CLI 单测（挑 A/B 名单 / 注入自证 / 跑一轮 / 看待办）。

CLI 的价值在于「服务器上一条命令就能推进 S1→S5」，所以测试要守住三件事：

1. **挑名单**：只挑同时有「案例 + 标准答案 + 基线评分」的案例；按错误轴分组均衡取样，
   避免整份名单都是同一类错误（那样 A/B 只在"都错"的样本上比，结论不可用）。
2. **自证判定**：`safe_to_enable` 决定退出码（0=可开注入 / 1=不可开），可直接接 CI 或人工脚本。
3. **零写入**：所有子命令都不写 `prompts/methods/*.yaml`。

全部离线、确定性、不调 LLM、不跑回放（自证以注入替身替换）。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

_METHODS_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "aistock_agent" / "prompts" / "methods"
)


def _methods_digest() -> str:
    digest = hashlib.sha256()
    for path in sorted(_METHODS_DIR.glob("*.yaml")):
        digest.update(path.name.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _write_case(
    tmp_path: Path,
    case_id: str,
    *,
    agent_id: str = "review",
    with_gt: bool = True,
    baseline_axes: tuple[str, ...] | None = ("direction",),
    created_at: str = "2026-11-24T17:00:00+08:00",
) -> None:
    """落一个案例（可选带 GT / 可选带基线实验记录）。"""
    case_dir = tmp_path / "cases" / agent_id
    case_dir.mkdir(parents=True, exist_ok=True)
    (case_dir / f"{case_id}.json").write_text(
        json.dumps(
            {
                "case_id": case_id,
                "agent_id": agent_id,
                "event_title": "测试案例",
                "ground_truth_ref": f"gt_{case_id}",
                "created_at": created_at,
            }
        ),
        encoding="utf-8",
    )
    if with_gt:
        gt_dir = tmp_path / "ground_truths"
        gt_dir.mkdir(parents=True, exist_ok=True)
        (gt_dir / f"gt_{case_id}.json").write_text(
            json.dumps({"attribution": {"direction": "bearish"}}), encoding="utf-8"
        )
    if baseline_axes is not None:
        exp_dir = tmp_path / "experiments"
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / f"{case_id}_r1_baseline.json").write_text(
            json.dumps(
                {
                    "case_id": case_id,
                    "round": 1,
                    "agent_id": agent_id,
                    "score": 0.3,
                    "score_detail": {
                        "error_tags": [],
                        "error_axes": list(baseline_axes),
                    },
                    "gap_analysis": "方向不一致",
                    "created_at": created_at,
                    "is_failure": False,
                }
            ),
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# 1. 挑名单：只挑可做 A/B 的案例
# ---------------------------------------------------------------------------


def test_available_ab_cases_requires_case_gt_and_baseline(tmp_path: Path) -> None:
    """缺 GT 或缺基线评分的案例不进名单（A/B 没有基线就无从配对）。"""
    from aistock_agent.iterate.method_learning_cli import available_ab_cases

    _write_case(tmp_path, "case_ok")
    _write_case(tmp_path, "case_no_gt", with_gt=False)
    _write_case(tmp_path, "case_no_baseline", baseline_axes=None)

    cases = available_ab_cases(tmp_path, agent_id="review")

    assert [c.case_id for c in cases] == ["case_ok"]


def test_available_ab_cases_carries_axes_and_score(tmp_path: Path) -> None:
    """名单条目带上基线分与错误轴（挑名单时要看分布）。"""
    from aistock_agent.iterate.method_learning_cli import available_ab_cases

    _write_case(tmp_path, "case_1", baseline_axes=("direction", "confidence"))

    (case,) = available_ab_cases(tmp_path, agent_id="review")

    assert case.axes == ("direction", "confidence")
    assert case.score == 0.3
    assert case.created_at.startswith("2026-11-24")


def test_select_balanced_covers_each_axis_group(tmp_path: Path) -> None:
    """均衡取样：不同错误轴各取上限条，避免名单全是同一类错误。"""
    from aistock_agent.iterate.method_learning_cli import (
        available_ab_cases,
        select_balanced,
    )

    for i in range(3):
        _write_case(tmp_path, f"dir_{i}", baseline_axes=("direction",))
    for i in range(3):
        _write_case(tmp_path, f"cause_{i}", baseline_axes=("cause",))
    for i in range(3):
        _write_case(tmp_path, f"clean_{i}", baseline_axes=())

    cases = available_ab_cases(tmp_path, agent_id="review")
    picked = select_balanced(cases, per_group=2)

    groups = {tuple(c.axes) for c in picked}
    assert {("direction",), ("cause",), ()} == groups
    assert len(picked) == 6


def test_select_balanced_is_deterministic(tmp_path: Path) -> None:
    """同输入同输出（按创建时间倒序取，便于复现）。"""
    from aistock_agent.iterate.method_learning_cli import (
        available_ab_cases,
        select_balanced,
    )

    for i in range(4):
        _write_case(
            tmp_path,
            f"c{i}",
            created_at=f"2026-11-2{i}T17:00:00+08:00",
            baseline_axes=("direction",),
        )

    cases = available_ab_cases(tmp_path, agent_id="review")
    first = [c.case_id for c in select_balanced(cases, per_group=2)]
    second = [c.case_id for c in select_balanced(cases, per_group=2)]

    assert first == second
    assert first == ["c3", "c2"]  # 最新两条


# ---------------------------------------------------------------------------
# 2. CLI 子命令：list-ab-cases / pending
# ---------------------------------------------------------------------------


def test_cli_list_ab_cases_prints_env_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """输出可直接粘贴的 env 行（含案例 id，逗号分隔）。"""
    from aistock_agent.iterate.method_learning_cli import main

    _write_case(tmp_path, "case_a")
    _write_case(tmp_path, "case_b")

    code = main(
        ["list-ab-cases", "--data-dir", str(tmp_path), "--agent", "review", "--per-group", "5"]
    )
    out = capsys.readouterr().out

    assert code == 0
    assert "METHOD_LEARNING_AB_CASE_IDS=" in out
    assert "case_" in out


def test_cli_list_ab_cases_warns_when_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """没有可用案例 → 非零退出并说明原因（不打印一条空 env 让人误以为成功）。"""
    from aistock_agent.iterate.method_learning_cli import main

    code = main(["list-ab-cases", "--data-dir", str(tmp_path), "--agent", "review"])
    out = capsys.readouterr().out

    assert code == 1
    assert "没有可用" in out


def test_cli_pending_prints_empty(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """人工复核待办为空时明确说"无待办"。"""
    from aistock_agent.iterate.method_learning_cli import main

    code = main(["pending", "--data-dir", str(tmp_path)])

    assert code == 0
    assert "无待办" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 3. 自证子命令：退出码即门禁结论
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cli_selfcheck_exit_code_reflects_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """safe_to_enable=True → 退出码 0；False → 1（可直接当脚本门禁用）。"""
    from aistock_agent.iterate import method_learning_cli as cli
    from aistock_agent.iterate.method_learning import InjectionCheck
    from aistock_agent.research.methods.evaluator import ABComparison

    _write_case(tmp_path, "case_a")

    def _comparison(promote: bool) -> ABComparison:
        return ABComparison(
            promote=promote,
            old_mean=0.5,
            new_mean=0.6 if promote else 0.4,
            per_case_deltas={},
            degraded_case_ids=[] if promote else ["case_a"],
            reason="ok" if promote else "退化",
        )

    async def _safe(**kwargs: Any) -> InjectionCheck:
        del kwargs
        return InjectionCheck(comparison=_comparison(True))

    monkeypatch.setattr(cli, "run_injection_selfcheck", _safe)
    code_ok = await cli._selfcheck(
        data_dir=tmp_path, agent_id="review", method_id="market_trace",
        case_ids=["case_a"],
    )
    assert code_ok == 0

    async def _unsafe(**kwargs: Any) -> InjectionCheck:
        del kwargs
        return InjectionCheck(comparison=_comparison(False))

    monkeypatch.setattr(cli, "run_injection_selfcheck", _unsafe)
    code_bad = await cli._selfcheck(
        data_dir=tmp_path, agent_id="review", method_id="market_trace",
        case_ids=["case_a"],
    )
    assert code_bad == 1


@pytest.mark.asyncio
async def test_cli_selfcheck_rejects_empty_case_ids(tmp_path: Path) -> None:
    """没给案例集 → 直接 1，不跑回放（不能凭感觉开注入）。"""
    from aistock_agent.iterate.method_learning_cli import _selfcheck

    code = await _selfcheck(
        data_dir=tmp_path, agent_id="review", method_id="market_trace", case_ids=[]
    )

    assert code == 1


# ---------------------------------------------------------------------------
# 4. 零写入红线
# ---------------------------------------------------------------------------


def test_cli_list_ab_cases_never_writes_method_cards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """挑名单只读不写：生产方法卡零改动。"""
    from aistock_agent.iterate.method_learning_cli import main

    _write_case(tmp_path, "case_a")
    before = _methods_digest()

    main(["list-ab-cases", "--data-dir", str(tmp_path), "--agent", "review"])
    capsys.readouterr()

    assert _methods_digest() == before
