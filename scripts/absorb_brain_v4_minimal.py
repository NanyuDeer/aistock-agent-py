"""brain_v4 最小集实体化：把 research/ 实际依赖的 15 个模块复制进六层目录。

背景：north-star §5.1「brain_v4 冻结，作为设计参考库」+ 总纲决定不重建 V4。
依赖闭包分析（见 memory 2026-11-28）显示：
- research/ 实际只依赖 15 个模块（约 2580 行）
- 其余 14174 行（runtime/features/deliberation/graph 主体/tools/events/renderers/
  testing）是 V4 完整重建部分，aistock 不重建，后续整体删除

本脚本只做「复制 + 改 import」，不删 brain_v4（下一轮再删，先保证可回退）。
复制而非移动：brain_v4 保持自洽，其自带测试不受影响。

用法：
    uv run python scripts/absorb_brain_v4_minimal.py            # dry-run
    uv run python scripts/absorb_brain_v4_minimal.py --apply
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PKG = REPO / "src" / "aistock_agent"
BV = PKG / "brain_v4"

# (brain_v4 相对路径, 目标相对路径)
COPY: list[tuple[str, str]] = [
    ("contracts/deliberation.py", "research/contracts/deliberation.py"),
    ("contracts/evidence.py", "research/contracts/evidence.py"),
    ("contracts/judgment.py", "research/contracts/judgment.py"),
    ("contracts/research.py", "research/contracts/research.py"),
    ("controller/impact.py", "research/controller/impact.py"),
    ("controller/revision.py", "research/controller/revision.py"),
    ("controller/stop_policy.py", "research/controller/stop_policy.py"),
    ("controller/sufficiency.py", "research/controller/sufficiency.py"),
    ("graph/profiles.py", "research/profiles.py"),
    ("learning/candidates.py", "iterate/candidates.py"),
    ("analysts/kernel.py", "research/analyst_kernel.py"),
    ("verification/error_tags.py", "verification/error_tags.py"),
    ("verification/verifier.py", "verification/verifier.py"),
]

# 复制后对目标文件做的 import 重写（相对 -> 绝对，指向六层内新位置）
REWRITES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^from \.\.contracts import", re.M), "from aistock_agent.research.contracts import"),
    (re.compile(r"^from \.\.contracts\.", re.M), "from aistock_agent.research.contracts."),
    (re.compile(r"^from \.\.graph\.profiles import", re.M), "from aistock_agent.research.profiles import"),
    (re.compile(r"^from aistock_agent\.brain_v4\.contracts\.", re.M), "from aistock_agent.research.contracts."),
    (re.compile(r"^from aistock_agent\.brain_v4\.contracts import", re.M), "from aistock_agent.research.contracts import"),
]

CONTRACTS_INIT = '''"""研究内核契约（层2 编排 / 层4 状态契约）—— 实体内核，不再桥接 brain_v4。

来源：brain_v4/contracts 的公共契约（2026-11-28 实体化，brain_v4 后续删除）。
契约统一约束：
- 全部 `extra="forbid"`，未知字段必须报错；
- 时间边界 `as_of` / `data_cutoff` / `snapshot_id` 由调用方显式传入；
- 任何字段不得默认取系统当前时间。

顺序敏感：V4Contract 必须先在**本文件**定义，子模块用 ``from . import V4Contract``
取它；若把子模块 import 提到定义之前会触发循环导入。
"""

from pydantic import BaseModel, ConfigDict


class V4Contract(BaseModel):
    """契约基类：拒绝未知字段，避免静默吞掉上游新增字段。"""

    model_config = ConfigDict(extra="forbid")


# ---- 子模块 re-export（必须在 V4Contract 定义之后）----
from .deliberation import (  # noqa: E402
    AgendaItem,
    BeliefUpdate,
    CaseFile,
    CollaborationDecision,
    CouncilDecision,
    DeliberationRoundLedger,
    InfluenceEdge,
    Objection,
    PeerBrief,
    PositionPaper,
    ProgressLedger,
    Rebuttal,
    RevisionProposal,
)
from .evidence import (  # noqa: E402
    EvidenceItem,
    EvidenceKind,
    EvidenceLedger,
    QualityLevel,
)
from .judgment import V4Judgment  # noqa: E402
from .research import (  # noqa: E402
    CausalEdge,
    EdgeType,
    GapType,
    Hypothesis,
    HypothesisStatus,
    ResearchGap,
    ResearchRequest,
    RevisionAction,
    RevisionEvent,
    RoundLedger,
)

__all__ = [
    "V4Contract",
    "V4Judgment",
    # evidence
    "EvidenceItem",
    "EvidenceLedger",
    "EvidenceKind",
    "QualityLevel",
    # research
    "CausalEdge",
    "EdgeType",
    "GapType",
    "Hypothesis",
    "HypothesisStatus",
    "ResearchGap",
    "ResearchRequest",
    "RevisionAction",
    "RevisionEvent",
    "RoundLedger",
    # deliberation
    "AgendaItem",
    "BeliefUpdate",
    "CaseFile",
    "CollaborationDecision",
    "CouncilDecision",
    "DeliberationRoundLedger",
    "InfluenceEdge",
    "Objection",
    "PeerBrief",
    "PositionPaper",
    "ProgressLedger",
    "Rebuttal",
    "RevisionProposal",
]
'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    apply = args.apply

    # 校验源存在
    missing = [s for s, _ in COPY if not (BV / s).exists()]
    if missing:
        print(f"[FAIL] 源缺失: {missing}")
        return 1

    print(f"=== 实体化 {len(COPY)} 个模块 + 3 个包入口 ===")
    for src, dst in COPY:
        target = PKG / dst
        text = (BV / src).read_text(encoding="utf-8")
        for pat, rep in REWRITES:
            text = pat.sub(rep, text)
        # 加来源标注（首次插入）
        header = (
            f'"""来源：brain_v4/{src}（2026-11-28 实体化到六层，brain_v4 后续删除）。\n\n'
            "本文件已改为 import 六层内模块，不再依赖 aistock_agent.brain_v4。\n"
        )
        print(f"  {src:28s} -> {dst}")
        if apply:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    # contracts / controller 包入口
    if apply:
        (PKG / "research/contracts/__init__.py").write_text(CONTRACTS_INIT, encoding="utf-8")
        ctrl_init = PKG / "research/controller/__init__.py"
        t = ctrl_init.read_text(encoding="utf-8")
        t = t.replace("from aistock_agent.brain_v4.controller.", "from .")
        t = t.replace(
            "研究控制器桥接包（import 不复制）。\n\nbrain_v4 已冻结。这里只 re-export brain_v4/controller 的确定性控制逻辑，供\n主代码库在\"假设版本化回改 + 充分性 + 停止策略\"场景复用，不复制任何实现。",
            "研究控制器（层2 编排）—— 实体内核，不再桥接 brain_v4。\n\n"
            "来源：brain_v4/controller（2026-11-28 实体化，brain_v4 后续删除）。\n"
            "承载\"假设版本化回改 + 充分性 + 停止策略\"的确定性控制逻辑。",
        )
        ctrl_init.write_text(t, encoding="utf-8")
        print("  research/contracts/__init__.py  重写为实体版（V4Contract + 相对 re-export）")
        print("  research/controller/__init__.py 改为本地 re-export")

        # research/verification 指向层6 verification/
        et = PKG / "research/verification/error_tags.py"
        e = et.read_text(encoding="utf-8")
        e = e.replace(
            "from aistock_agent.brain_v4.verification.error_tags import",
            "from aistock_agent.verification.error_tags import",
        )
        et.write_text(e, encoding="utf-8")

        vi = PKG / "research/verification/__init__.py"
        v = vi.read_text(encoding="utf-8")
        v = v.replace(
            "from aistock_agent.brain_v4.verification import",
            "from aistock_agent.verification import",
        ).replace(
            "from aistock_agent.brain_v4.verification.verifier import",
            "from aistock_agent.verification.verifier import",
        )
        vi.write_text(v, encoding="utf-8")
        print("  research/verification/* 指向 aistock_agent.verification")

    if not apply:
        print("\n(dry-run，加 --apply 执行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
