"""架构适应度函数（fitness function）：把六层边界变成可失败的断言。

业界做法参考：ArchUnit（JVM）/ import-linter（Python）/ dependency-cruiser（JS）。
本项目不引入新依赖，用 AST 静态扫描实现同等效果，跟随 pytest 一起跑。

两条纪律：
1. **先冻结现状，只拦新增**（ratchet pattern）。存量违规列在 BASELINE 里，
   带着"为什么要修/怎么修"的说明；新写的代码一旦越界立刻失败。
2. 规则只表达六层边界，不表达风格偏好——风格交给 linter。

六层与依赖方向（总纲 §7.10.2）：
- 层1 交互：api / projection / agents.general   —— 可依赖编排与以下各层
- 层2 编排：agents / graph / research / domain  —— 可依赖 3/4/5/6 与横切
- 层3 工具：tools                                —— 不得依赖 1/2（编排与交互）
- 层4 记忆：memory                               —— 不得依赖 1/2
- 层5 模型：model                                —— 不得依赖除横切以外任何层
- 层6 调优：iterate / verification               —— 可依赖 2/3/4/5（消费业务定义）
- 横切：common / schemas / trace / utils / prompts / skills / observability / errors
"""

from __future__ import annotations

import ast
import pathlib

import pytest

PKG = pathlib.Path(__file__).resolve().parents[2] / "src" / "aistock_agent"

# ---- 包 -> 层 ----
LAYER: dict[str, str] = {
    "api": "L1",
    "projection": "L1",
    "agents": "L2",
    "graph": "L2",
    "research": "L2",
    "domain": "L2",
    "tools": "L3",
    "memory": "L4",
    "model": "L5",
    "iterate": "L6",
    "verification": "L6",
    "common": "X",
    "schemas": "X",
    "trace": "X",
    "utils": "X",
    "prompts": "L2",
    "skills": "L2",
    "observability": "X",
    "errors": "X",
    "brain_v4": "FROZEN",
}

# ---- 每层明确禁止依赖的层（"下层不许回头依赖上层"）----
FORBIDDEN: dict[str, set[str]] = {
    "L3": {"L1", "L2"},
    "L4": {"L1", "L2"},
    "L5": {"L1", "L2", "L3", "L4", "L6"},
    # 横切设施可以提供技术能力（HTTP / 缓存 / 邮件 / 调度），因此允许用 3/4/5/6；
    # 但不能依赖交互(1)与编排(2)——否则用横切的人被迫拉进整个业务栈。
    "X": {"L1", "L2"},
}

# ---- 存量违规冻结（新增违约会失败；修掉一条就从这里删一条）----
# 说明：3 条是函数内惰性导入的工程妥协（为避开循环依赖），1 条是真实顶层耦合，
# 3 条是 scheduler.py 的已知错位。
BASELINE: set[tuple[str, str]] = {
    # 模型层顶层依赖工具层的 HTTP 客户端 —— 真实违规。
    # 修法：http_client.py 是纯连接池、不含业务，应移到 common/（横切）。
    ("model/llm.py", "tools"),
    # 工具层函数内惰性依赖编排层（回放模式短路判断），为避开循环依赖。
    ("tools/industry_vector_search.py", "iterate"),
    # 工具层函数内惰性依赖业务层（板块预测），为避开循环依赖。
    ("tools/sector_tools.py", "domain"),
    # 工具层函数内惰性依赖 worker 的校验函数，为避开循环依赖。
    ("tools/data/trace_loader.py", "agents"),
    # scheduler.py 是「调度引擎 + 任务注册表」单体（1701 行），任务注册表天然
    # 依赖全部业务模块，放在横切层是阶段2 的务实妥协。
    # 正确解法：拆成「调度引擎（common）+ 任务注册表（层2）」；拆分是独立任务。
    ("common/scheduler.py", "agents"),
    ("common/scheduler.py", "domain"),
    ("common/scheduler.py", "projection"),
    # task_runner 是「跑一个 agent 任务」的通用执行外壳（执行记录 + 传输层重试），
    # 被 api / agents / iterate 共用，因此必然知道 agent 与 graph 的入口类型。
    # 与 scheduler 同源问题：执行外壳与任务定义混在一起，拆分是独立任务。
    ("common/task_runner.py", "agents"),
    ("common/task_runner.py", "graph"),
}


def _iter_modules() -> list[pathlib.Path]:
    return [
        p
        for p in PKG.rglob("*.py")
        if "__pycache__" not in p.parts
    ]


def _rel(p: pathlib.Path) -> str:
    return p.relative_to(PKG).as_posix()


def _pkg_of(p: pathlib.Path) -> str | None:
    rel = p.relative_to(PKG)
    return rel.parts[0] if len(rel.parts) > 1 else None


def _is_toplevel_import(node: ast.AST, tree: ast.Module) -> bool:
    """该 import 是否位于模块顶层（加载期就执行，耦合最硬）。"""
    return any(node is child for child in tree.body)


def _import_targets(p: pathlib.Path) -> list[tuple[ast.AST, str, bool]]:
    """返回 [(node, 目标顶层包, 是否顶层导入)]。"""
    tree = ast.parse(p.read_text(encoding="utf-8"))
    me = _pkg_of(p)
    parts = list(p.relative_to(PKG).with_suffix("").parts)
    if p.name != "__init__":
        parts = parts[:-1]
    out: list[tuple[ast.AST, str, bool]] = []
    for node in ast.walk(tree):
        target = None
        if isinstance(node, ast.ImportFrom):
            if node.level:
                up = len(parts) - (node.level - 1)
                if up > 0:
                    target = parts[0]
            elif (node.module or "").startswith("aistock_agent."):
                target = node.module[len("aistock_agent.") :].split(".")[0]
        elif isinstance(node, ast.Import):
            for a in node.names:
                if not a.name.startswith("aistock_agent."):
                    continue
                t = a.name[len("aistock_agent.") :].split(".")[0]
                if t != me:
                    out.append((node, t, _is_toplevel_import(node, tree)))
            continue
        if target and target != me:
            out.append((node, target, _is_toplevel_import(node, tree)))
    return out


def test_no_new_layer_violations() -> None:
    """低层不得依赖高层；存量违规已冻结在 BASELINE。"""
    violations: list[str] = []
    for p in _iter_modules():
        me = _pkg_of(p)
        if me is None:
            continue
        my_layer = LAYER.get(me)
        if my_layer is None:
            continue
        for node, target, toplevel in _import_targets(p):
            tgt_layer = LAYER.get(target)
            if tgt_layer is None:
                continue
            if tgt_layer not in FORBIDDEN.get(my_layer, set()):
                continue
            key = (_rel(p), target)
            if key in BASELINE:
                continue
            kind = "顶层" if toplevel else "函数内"
            violations.append(
                f"{_rel(p)}:{node.lineno}  {my_layer} {me} -> {tgt_layer} {target}（{kind}导入）"
            )
    assert not violations, (
        "检测到新的分层违规（低层依赖高层）：\n  "
        + "\n  ".join(violations)
        + "\n\n如果是有意的工程妥协，请加入 BASELINE 并写明原因与修法。"
    )


def test_no_module_level_import_cycles() -> None:
    """禁止模块级（加载期）跨模块循环依赖。

    不把「子模块 -> 父包 __init__」算作环：父包是 re-export 容器（``from .x import``
    与子模块 ``from . import`` 会形成视觉上的双向边），Python 按先定义后 import 的
    顺序可正常加载，这是包聚合的常规写法，不是设计缺陷。
    """
    graph: dict[str, set[str]] = {}

    def module_name(p: pathlib.Path) -> str:
        parts = list(p.relative_to(PKG.parent).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        return ".".join(parts)

    known: set[str] = set()
    files: dict[str, pathlib.Path] = {}
    for p in _iter_modules():
        name = module_name(p)
        known.add(name)
        files[name] = p

    def resolve(m: str) -> str | None:
        while m and m not in known:
            if "." not in m:
                return None
            m = m.rsplit(".", 1)[0]
        return m or None

    for name, p in files.items():
        tree = ast.parse(p.read_text(encoding="utf-8"))
        deps: set[str] = set()
        for node in tree.body:  # 只看模块级语句
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    parts = name.split(".")
                    up = len(parts) - (node.level - 1)
                    base = ".".join(parts[: max(up, 0)])
                    m = f"{base}.{node.module}" if node.module else base
                else:
                    m = node.module or ""
                if m.startswith("aistock_agent"):
                    deps.add(m)
                    for a in node.names:
                        deps.add(f"{m}.{a.name}")
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("aistock_agent"):
                        deps.add(a.name)
        graph[name] = {r for r in (resolve(d) for d in deps) if r} - {name}

    # 去掉「子模块 -> 父包」边（父包只是 re-export 容器，不算环）
    for child in list(graph):
        graph[child] = {d for d in graph[child] if not child.startswith(d + ".")}

    cycles: list[list[str]] = []
    state: dict[str, int] = {}  # 0=未访问 1=栈上 2=完成
    stack: list[str] = []

    def dfs(v: str) -> None:
        state[v] = 1
        stack.append(v)
        for w in graph.get(v, ()):  # type: ignore[arg-type]
            if state.get(w, 0) == 0:
                dfs(w)
            elif state.get(w) == 1:
                idx = stack.index(w)
                cycles.append(stack[idx:] + [w])
        stack.pop()
        state[v] = 2

    for v in graph:
        if state.get(v, 0) == 0:
            dfs(v)

    assert not cycles, (
        "检测到模块级循环依赖（加载期）：\n  "
        + "\n  ".join(" -> ".join(c) for c in cycles[:5])
    )


def test_frozen_brain_v4_only_reachable_from_scheduler() -> None:
    """brain_v4 已于 2026-11-28 删除；禁止重新引入对该目录的依赖。

    总纲决定不再重建 V4，最小依赖集已实体化到 research/ + verification/ + iterate/。
    若有人从 git 恢复 brain_v4 并让主代码重新依赖它，此断言会失败。
    """
    allowed = {"common/scheduler.py"}
    offenders: list[str] = []
    for p in _iter_modules():
        me = _pkg_of(p)
        if me in (None, "brain_v4"):
            continue
        rel = _rel(p)
        if rel in allowed:
            continue
        for node, target, _ in _import_targets(p):
            if target == "brain_v4":
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        "以下文件仍依赖 brain_v4（该目录待删除，请改用 research/ 或 verification/ 的实体实现）：\n  "
        + "\n  ".join(offenders)
    )
