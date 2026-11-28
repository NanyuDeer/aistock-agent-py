"""阶段1 目录迁移：services 低耦合文件按六层归位。

用法：
    uv run python scripts/migrate_stage1.py            # dry-run，只打印
    uv run python scripts/migrate_stage1.py --apply    # 实际移动 + 改 import

做三件事：
1. 建目标包（含 __init__.py），git mv 移动文件
2. 改写引用：绝对 import / from-services-import / 字符串 patch 路径
3. 输出改动统计，供人工核对

不改：brain_v4/（冻结）、硬编码路径（另由包内脚本处理）。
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

# 阶段1 迁移表：目标包（相对 aistock_agent）-> 文件名
MOVES: dict[str, list[str]] = {
    "tools/data": [
        "data_client",
        "http_client",
        "tavily",
        "search_providers",
        "search_service",
        "name_resolver",
        "sector_resolver",
        "sector_aliases_store",
        "stock_basic_index",
        "k_band_table",
        "trace_loader",
        "entity_recall",
    ],
    "memory/cache": ["cache", "redis_pool", "report_cache", "search_cache"],
    "model": ["llm", "token_usage"],
    "verification": [
        "prediction_validator",
        "prediction_stats",
        "condition_met_judge",
        "iterate_analyzer",
    ],
    "common": [
        "key_pool",
        "mail_sender",
        "archiver",
        "task_runner",
        "task_store",
        "iterate_mail",
        "user_facing_copy",
    ],
}

PKG_DOC = {
    "tools/data": '''"""层3 工具与集成 — 数据访问与实体解析（取数/搜索/名称解析）。

从 services/ 迁入（阶段1）。返回结果带 provenance，不写业务结论。
"""''',
    "memory/cache": '''"""层4 记忆与知识 — 缓存侧（进程内缓存 / Redis 连接池 / 报告与搜索缓存）。"""''',
    "model": '''"""层5 模型 — 推理核心，按任务复杂度路由（quick / deep）。"""''',
    "verification": '''"""层6 离线调优 — 到期验证与验证评分。

从 services/ 迁入（阶段1）。不参与在线运行时推理。
"""''',
    "common": '''"""横切公共设施 — 跨层使用，不含业务判断。

多 key 池 / 邮件 / 归档 / 后台任务执行外壳 / 面向用户文案。
从 services/ 迁入（阶段1）。
"""''',
}

SKIP_DIRS = {"brain_v4", "__pycache__", ".mypy_cache", ".git", ".venv", "node_modules"}


def iter_py_files() -> list[Path]:
    """收集要改写的 py 文件：src/ tests/ scripts/。"""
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


def build_map() -> dict[str, str]:
    m: dict[str, str] = {}
    for pkg, names in MOVES.items():
        mod = pkg.replace("/", ".")
        for n in names:
            m[n] = mod
    return m


def rewrite(text: str, mapping: dict[str, str]) -> tuple[str, int]:
    """返回 (新文本, 替换次数)。"""
    count = 0

    # R1 绝对/字符串模块路径：aistock_agent.services.<name> -> aistock_agent.<pkg>.<name>
    #    覆盖 from-import 的具体模块、import 语句、mock.patch 字符串、replay 打桩路径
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
    ap.add_argument("--apply", action="store_true", help="实际执行（默认 dry-run）")
    args = ap.parse_args()
    apply = args.apply

    mapping = build_map()

    # ---- 校验源文件都在 ----
    missing = [
        n for pkg_names in MOVES.values() for n in pkg_names
        if not (SERVICES / f"{n}.py").exists()
    ]
    if missing:
        print(f"[FAIL] 源文件缺失: {missing}", file=sys.stderr)
        return 1

    # ---- 校验目标不存在（避免覆盖）----
    clash = [
        f"{pkg}/{n}.py"
        for pkg, names in MOVES.items() for n in names
        if (PKG / pkg / f"{n}.py").exists()
    ]
    if clash:
        print(f"[FAIL] 目标已存在: {clash}", file=sys.stderr)
        return 1

    print(f"=== 迁移 {sum(len(v) for v in MOVES.values())} 个文件 ===")
    for pkg, names in MOVES.items():
        print(f"  {pkg:14s} <- {len(names):2d}: {', '.join(names)}")

    # ---- 1. 建包 + 移动 ----
    for pkg, names in MOVES.items():
        dst_dir = PKG / pkg
        print(f"\n[{ 'APPLY' if apply else 'DRY' }] mkdir {dst_dir.relative_to(REPO)}")
        if apply:
            dst_dir.mkdir(parents=True, exist_ok=True)
            # 父级也可能是新包（tools/data → tools 已存在；memory/cache → memory 已存在）
            for parent in [dst_dir, *dst_dir.parents]:
                if parent == PKG:
                    break
                ip = parent / "__init__.py"
                if not ip.exists():
                    rel = parent.relative_to(PKG).as_posix()
                    ip.write_text(PKG_DOC.get(rel, '""""""') + "\n", encoding="utf-8")
                    print(f"         + {ip.relative_to(REPO)}")
        for n in names:
            src = SERVICES / f"{n}.py"
            dst = dst_dir / f"{n}.py"
            print(f"         git mv {src.relative_to(REPO)} -> {dst.relative_to(REPO)}")
            if apply:
                subprocess.run(
                    ["git", "mv", str(src), str(dst)], cwd=REPO, check=True
                )

    # ---- 2. 改写引用 ----
    print("\n=== 改写 import / 字符串模块路径 ===")
    total = 0
    touched = 0
    for p in iter_py_files():
        raw = p.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            print(f"  [skip 非 utf-8] {p.relative_to(REPO)}")
            continue
        new, n = rewrite(text, mapping)
        if n:
            total += n
            touched += 1
            print(f"  {n:4d} 处  {p.relative_to(REPO)}")
            if apply:
                p.write_bytes(new.encode("utf-8"))
    print(f"\n合计 {total} 处，涉及 {touched} 个文件")
    if not apply:
        print("\n(dry-run，未改动。加 --apply 执行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
