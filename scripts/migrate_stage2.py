"""阶段2 目录迁移：services 剩余业务编排按子域归位到 domain/ 等层。

用法：
    uv run python scripts/migrate_stage2.py            # dry-run
    uv run python scripts/migrate_stage2.py --apply

归属依据（六层原则 + code-layering-inventory）：
- 层2 编排 → domain/<子域>/（业务域聚类）
- 层1 交互与运行时 → projection/（投影：同一判断 → 长文/卡片/语音）、api/（WS 会话支撑）
- 层3 工具与集成 → tools/（数据预检）
- 横切 → common/（调度器、归档）
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PKG = REPO / "src" / "aistock_agent"
SERVICES = PKG / "services"

# 目标包 -> 文件名清单
MOVES: dict[str, list[str]] = {
    # ---- 层2 编排：业务子域 ----
    "domain/event": [
        "event_analysis_pipeline", "event_bus", "event_calendar", "event_conduction",
        "event_consumers", "event_graph_resolver", "event_node_mapping", "event_origin",
        "event_persister", "event_scope_resolver", "event_scoring", "event_scoring_llm",
        "event_scrape_sources", "event_scraper", "event_store", "event_timeline",
        "forward_event_llm", "forward_event_sources", "forward_events",
    ],
    "domain/rhythm": [
        "rhythm_delta", "rhythm_delta_narrative", "rhythm_dense_band", "rhythm_engine",
        "rhythm_intraday", "rhythm_position_ledger", "rhythm_rebuilt_evidence",
        "rhythm_rebuilt_synthesis", "rhythm_rebuilt_validate", "rhythm_verification",
    ],
    "domain/prediction": [
        "prediction_horizon_policy", "prediction_invalidation", "prediction_service",
        "prediction_targets",
    ],
    "domain/sector": [
        "sector_scope", "sector_tagging", "sector_target", "sector_trace_snapshot",
        "sector_wind_prediction",
    ],
    "domain/stock": [
        "stock_event_detector", "stock_info_prediction", "stock_trace_client",
        "stock_trace_validator",
    ],
    "domain/insight": [
        "insight_candidate", "insight_client", "insight_report", "insight_validator",
    ],
    # 溯源归因：解释"为什么"，是独立业务域（attribution_chain/causal_graph/
    # 现象发现/机制图节点/GI 准入与评估/快照构建）
    "domain/attribution": [
        "attribution_chain", "attribution_feedback", "causal_graph",
        "market_trace_snapshot", "snapshot_builder", "phenomenon_discovery",
        "impact_sectors_precompute", "gi_admittance", "global_importance_evaluation",
        "candidate_generation",
    ],
    # 市场研判：主线/趋势反转/情绪温度/宏观冲击/异常检测（判断"市场怎么样"，不追溯单事件）
    "domain/market": [
        "mainline_engine", "trend_reversal", "sentiment_temp", "macro_shock",
        "anomaly_detection",
    ],
    # 报告产物：晨报/盘中报的结构化提取与落库（编排产物，不是投影）
    "domain/briefing": [
        "morning_persister", "midday_persister", "morning_forecast_extractor",
        "midday_sectors",
    ],
    # 跨子域共享的 Target 注册表（review/iterate/prediction 都用）
    "domain": ["target_profile"],

    # ---- 层1 交互与运行时：投影 + 会话支撑 ----
    "projection": ["briefing", "dual_layer", "reasoning_stream", "qa_briefing"],
    "api": ["chat_task_manager"],

    # ---- 层3 工具与集成 ----
    "tools": ["data_guard"],

    # ---- 横切 ----
    "common": ["scheduler", "intraday_snapshot_archive"],
}

PKG_DOC = {
    "domain": '''"""层2 编排 —— 业务领域逻辑（按子域聚类）。

domain/ 承载"业务上怎么算"，不承载"取数"（层3 tools）与"怎么表达"（层1 projection）。
子域：event 事件 / rhythm 节奏 / prediction 预测 / sector 板块 / stock 个股 /
insight 洞察 / attribution 溯源归因 / market 市场研判 / briefing 报告产物。
"""''',
    "domain/event": '"""事件域：抓取中台、事件库、传导、评分、前瞻事件。"""',
    "domain/rhythm": '"""节奏域：节奏合成引擎、盘中修正、变奏与验证。"""',
    "domain/prediction": '"""预测域：影响持续性推演、档位策略、失效复核、验证 target。"""',
    "domain/sector": '"""板块域：口径归属、标签、Target、板块溯源与长线风口预判。"""',
    "domain/stock": '"""个股域：个股事件检测、情报映射、溯源客户端与校验。"""',
    "domain/insight": '"""洞察域：自选股洞察候选、客户端、报告与校验。"""',
    "domain/attribution": '''"""溯源归因域：解释"为什么这样走"。

归因链组装、机制图（先验因果图）、市场事实快照冻结、现象发现、
GI 准入与全局重要性评估、未来事件影响板块预计算。
"""''',
    "domain/market": '''"""市场研判域：判断"市场整体怎么样"。

主线判定、趋势反转、短线情绪温度、宏观冲击、异常检测。
与 attribution 的区别：这里看整体状态，那里追单事件因果。
"""''',
    "domain/briefing": '"""报告产物域：晨报/盘中报的结构化提取与落库。"""',
    "projection": '''"""层1 交互与运行时 —— 投影。

同一判断 → 不同形态（长文 / 卡片 / 语音 / 通知）。只做表达转换，
不做研究推理、不取数、不改结论。
"""''',
}

SKIP_DIRS = {"__pycache__", ".mypy_cache", ".git", ".venv", "node_modules"}


def build_map() -> dict[str, str]:
    return {n: pkg.replace("/", ".") for pkg, names in MOVES.items() for n in names}


def iter_py_files() -> list[Path]:
    out: list[Path] = []
    for base in ("src", "tests", "scripts"):
        root = REPO / base
        if not root.exists():
            continue
        for p in root.rglob("*.py"):
            if any(part in SKIP_DIRS for part in p.parts):
                continue
            out.append(p)
    return out


RE_MULTILINE = re.compile(
    r"from aistock_agent\.services import \(\r?\n(.*?)\r?\n[ \t]*\)",
    re.DOTALL,
)


def rewrite_multiline(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    """处理 `from aistock_agent.services import (a, b, c)`：全部同包才整体替换。"""
    stats = {"n": 0}

    def repl(m: re.Match[str]) -> str:
        names = [x.strip().rstrip(",") for x in m.group(1).split("\n") if x.strip()]
        mods = {mapping.get(n) for n in names}
        if None in mods or len(mods) != 1:
            return m.group(0)  # 混合包或未知名，留给人工
        pkg = mods.pop()
        stats["n"] += 1
        return f"from aistock_agent.{pkg} import (\n{m.group(1)}\n)"

    text = RE_MULTILINE.sub(repl, text)
    return text, stats["n"]


def rewrite(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    count = 0

    # R0 多行 from-services-import
    text, n = rewrite_multiline(text, mapping)
    count += n

    # R1 绝对模块路径（含 mock.patch 字符串、replay 打桩路径）
    for name, pkg in mapping.items():
        pat = re.compile(rf"aistock_agent\.services\.{re.escape(name)}(?![\w])")
        text, n = pat.subn(f"aistock_agent.{pkg}.{name}", text)
        count += n

    # R2 from aistock_agent.services import <name>[ as alias]
    for name, pkg in mapping.items():
        pat = re.compile(
            rf"^([ \t]*)from aistock_agent\.services import {re.escape(name)}( as \w+)?[ \t]*(?=\r?\n|$)",
            re.MULTILINE,
        )
        text, n = pat.subn(
            lambda m, pkg=pkg, name=name: (
                f"{m.group(1)}from aistock_agent.{pkg} import {name}{m.group(2) or ''}"
            ),
            text,
        )
        count += n

    return text, count


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    apply = args.apply

    mapping = build_map()
    total_files = sum(len(v) for v in MOVES.values())

    missing = [n for names in MOVES.values() for n in names if not (SERVICES / f"{n}.py").exists()]
    if missing:
        print(f"[FAIL] 源文件缺失: {missing}", file=sys.stderr)
        return 1
    clash = [
        f"{pkg}/{n}.py" for pkg, names in MOVES.items() for n in names
        if (PKG / pkg / f"{n}.py").exists()
    ]
    if clash:
        print(f"[FAIL] 目标已存在: {clash}", file=sys.stderr)
        return 1

    print(f"=== 迁移 {total_files} 个文件 ===")
    for pkg, names in MOVES.items():
        print(f"  {pkg:20s} <- {len(names):2d}")

    # 1. 建包 + 移动
    for pkg, names in MOVES.items():
        dst_dir = PKG / pkg
        print(f"\n[{'APPLY' if apply else 'DRY'}] {dst_dir.relative_to(REPO)}")
        if apply and not dst_dir.exists():
            dst_dir.mkdir(parents=True, exist_ok=True)
        if apply:
            # 逐级补 __init__.py（domain 及其子包）
            chain = []
            cur = dst_dir
            while cur != PKG:
                chain.append(cur)
                cur = cur.parent
            for d in reversed(chain):
                ip = d / "__init__.py"
                if not ip.exists():
                    rel = d.relative_to(PKG).as_posix()
                    ip.write_text(PKG_DOC.get(rel, '""""""') + "\n", encoding="utf-8")
                    print(f"       + {ip.relative_to(REPO)}")
        for n in names:
            src, dst = SERVICES / f"{n}.py", dst_dir / f"{n}.py"
            if apply:
                subprocess.run(["git", "mv", str(src), str(dst)], cwd=REPO, check=True)
        print(f"       移动 {len(names)} 个")

    # 2. 改写引用
    print("\n=== 改写 import / 字符串模块路径 ===")
    total = touched = 0
    for p in iter_py_files():
        try:
            text = p.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue
        new, n = rewrite(text, mapping)
        if n:
            total += n
            touched += 1
            if apply:
                p.write_bytes(new.encode("utf-8"))
    print(f"合计 {total} 处，涉及 {touched} 个文件")
    if not apply:
        print("\n(dry-run，加 --apply 执行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
