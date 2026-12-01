"""批处理链路清单：校验 + 渲染（方案 A）。

真源：``docs/architecture/batch-flows.yaml``
产出：``docs/architecture/batch-flows.md``（含 Mermaid 图）

用法：
    python scripts/batch_flows.py validate   # 只校验代码 ↔ 清单是否一致
    python scripts/batch_flows.py render     # 只渲染 Markdown + Mermaid
    python scripts/batch_flows.py all        # 先校验，通过后渲染（默认）

设计边界：
- 不 import 应用代码，只做 AST/文本解析，避免拉起 LLM/DB 依赖；
- cron 值以 config.py 的类默认值为准，逐项比对；
- 只覆盖 cron / EventBus / 手动 trigger 三层，不覆盖 worker 内部 stage。
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs" / "architecture"
YAML_PATH = DOCS / "batch-flows.yaml"
MD_PATH = DOCS / "batch-flows.md"


def _fname(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _fname(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return None


def _sconst(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _cron_setting(call: ast.Call) -> str | None:
    for sub in ast.walk(call):
        if isinstance(sub, ast.Call) and _fname(sub.func) == "CronTrigger.from_crontab":
            if not sub.args:
                return None
            arg = sub.args[0]
            if isinstance(arg, ast.Attribute) and _fname(arg.value) == "settings":
                return arg.attr
            return ast.unparse(arg)
    return None


def extract_job_ids(path: Path) -> dict[str, dict[str, str | None]]:
    """提取 ``scheduler.add_job(... id=...)`` 的 job id 与入口函数。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    result: dict[str, dict[str, str | None]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or _fname(node.func) != "scheduler.add_job":
            continue
        kw = {k.arg: k.value for k in node.keywords if k.arg}
        job_id = _sconst(kw.get("id"))
        if not job_id:
            continue
        result[job_id] = {
            "entry": _fname(node.args[0]) if node.args else None,
            "cron_setting": _cron_setting(node),
        }
    return result


def extract_channels(path: Path) -> set[str]:
    """提取 ``CHANNEL_* = "..."`` 常量值。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    channels: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id.startswith("CHANNEL_"):
                value = _sconst(node.value)
                if value:
                    channels.add(value)
    return channels


def extract_config_crons(path: Path) -> dict[str, str]:
    """提取 config.py 中 ``name: str = "..."`` 的类默认值。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    crons: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name):
                value = _sconst(node.value)
                if value is not None:
                    crons[node.target.id] = value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                value = _sconst(node.value)
                if value is not None:
                    crons[target.id] = value
    return crons


def extract_routes(path: Path) -> set[str]:
    """提取 ``@router.get/post("...")`` 的 METHOD + 路径。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    routes: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not isinstance(dec, ast.Call):
                continue
            method = _fname(dec.func)
            if method not in ("router.get", "router.post"):
                continue
            path = _sconst(dec.args[0]) if dec.args else None
            # 只收批处理相关入口：显式 trigger 或 /briefing/* 报告入口；
            # chat/report/skills 等交互路由不属于批处理清单。
            if path and ("trigger" in path or path.startswith("/briefing/")):
                routes.add(f"{method.split('.')[-1].upper()} {path}")
    return routes


def load_manifest() -> dict[str, Any]:
    data = yaml.safe_load(YAML_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit(f"清单格式错误：{YAML_PATH}")
    return data


def validate(data: dict[str, Any]) -> list[str]:
    """返回错误列表；空列表表示通过。"""
    errors: list[str] = []
    sources = data.get("source_files", {})

    domain_jobs = extract_job_ids(ROOT / sources["cron"])
    iterate_jobs = extract_job_ids(ROOT / sources["iterate_cron"])
    code_jobs = {**domain_jobs, **iterate_jobs}
    yaml_jobs = {job["id"]: job for job in data.get("cron_jobs", [])}

    for job_id in sorted(set(code_jobs) - set(yaml_jobs)):
        errors.append(f"代码有、清单缺失的 job：{job_id}")
    for job_id in sorted(set(yaml_jobs) - set(code_jobs)):
        errors.append(f"清单有、代码缺失的 job：{job_id}")

    config_crons = extract_config_crons(ROOT / sources["config"])
    for job_id, job in sorted(yaml_jobs.items()):
        setting = job.get("cron_setting")
        if not setting:
            errors.append(f"{job_id}: 缺少 cron_setting")
            continue
        if setting not in config_crons:
            errors.append(f"{job_id}: config.py 中找不到 {setting}")
            continue
        expected = re.sub(r"\s+", " ", str(job.get("cron", ""))).strip()
        actual = re.sub(r"\s+", " ", config_crons[setting]).strip()
        if expected != actual:
            errors.append(f"{job_id}: cron 不一致（清单={expected!r}，config={actual!r}）")

    code_channels = extract_channels(ROOT / sources["events"])
    yaml_channels = {item["channel"] for item in data.get("event_channels", [])}
    for channel in sorted(code_channels - yaml_channels):
        errors.append(f"代码有、清单缺失的 channel：{channel}")
    for channel in sorted(yaml_channels - code_channels):
        errors.append(f"清单有、代码缺失的 channel：{channel}")

    code_routes = extract_routes(ROOT / sources["triggers"])
    yaml_routes = {item["route"] for item in data.get("manual_triggers", [])}
    for route in sorted(code_routes - yaml_routes):
        errors.append(f"代码有、清单缺失的 trigger：{route}")
    for route in sorted(yaml_routes - code_routes):
        errors.append(f"清单有、代码缺失的 trigger：{route}")

    for flow in data.get("flows", []):
        flow_id = flow.get("id", "<unknown>")
        nodes = [node["id"] for node in flow.get("nodes", [])]
        if len(nodes) != len(set(nodes)):
            errors.append(f"flow {flow_id}: 节点 id 重复")
        node_set = set(nodes)
        for edge in flow.get("edges", []):
            if len(edge) != 2:
                errors.append(f"flow {flow_id}: 非法边 {edge}")
                continue
            src, dst = edge
            if src not in node_set or dst not in node_set:
                errors.append(f"flow {flow_id}: 边引用未声明节点 {src} -> {dst}")

    return errors


def _node_id(raw: str) -> str:
    return "n_" + re.sub(r"[^0-9A-Za-z_]", "_", raw)


def _label(raw: str) -> str:
    return raw.replace('"', '\\"')


def _table(headers: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(lines)


def render(data: dict[str, Any]) -> str:
    jobs = data.get("cron_jobs", [])
    channels = data.get("event_channels", [])
    triggers = data.get("manual_triggers", [])
    flows = data.get("flows", [])

    out: list[str] = [
        "# 批处理链路清单（自动生成）",
        "",
        "> 本文件由 `python scripts/batch_flows.py render` 生成，**不要手改**。",
        f"> 真源：`docs/architecture/batch-flows.yaml`；更新时间：{data.get('updated_at', '')}",
        "",
        "## 1. Cron 任务",
        "",
        _table(
            ["job id", "cron", "入口", "workers", "flow", "条件"],
            [
                [
                    job["id"],
                    f"`{job.get('cron', '')}`",
                    f"`{job.get('entry', '')}`",
                    ", ".join(job.get("workers", [])),
                    job.get("flow", ""),
                    job.get("conditional", "-"),
                ]
                for job in jobs
            ],
        ),
        "",
        "## 2. EventBus 通道",
        "",
        _table(
            ["channel", "producer", "consumers", "group", "next"],
            [
                [
                    f"`{item['channel']}`",
                    item.get("producer", ""),
                    ", ".join(item.get("consumers", [])),
                    item.get("group", ""),
                    ", ".join(item.get("next", [])) or "-",
                ]
                for item in channels
            ],
        ),
        "",
        "## 3. 手动 Trigger",
        "",
        _table(
            ["route", "entry", "workers"],
            [
                [f"`{item['route']}`", f"`{item['entry']}`", ", ".join(item.get("workers", []))]
                for item in triggers
            ],
        ),
        "",
        "## 4. 链路图",
        "",
    ]

    for flow in flows:
        out.extend([f"### {flow.get('label', flow['id'])}", ""])
        if flow.get("notes"):
            out.extend([flow["notes"], ""])
        out.append("```mermaid")
        out.append("flowchart LR")
        for node in flow.get("nodes", []):
            out.append(f'  {_node_id(node["id"])}["{_label(node["label"])}"]')
        for src, dst in flow.get("edges", []):
            out.append(f"  {_node_id(src)} --> {_node_id(dst)}")
        out.extend(["```", ""])

    roadmap = data.get("roadmap", [])
    if roadmap:
        out.extend(["## 5. 后续演进", ""])
        for item in roadmap:
            out.append(f"### {item.get('id')}. {item.get('title')}")
            out.append("")
            out.append(f"- 状态：`{item.get('status')}`")
            out.append(f"- 范围：{', '.join(item.get('scope', []))}")
            out.append(f"- 做法：{item.get('approach', '').strip()}")
            if item.get("prerequisites"):
                out.append("- 前置：")
                out.extend(f"  - {p}" for p in item["prerequisites"])
            if item.get("risks"):
                out.append("- 风险：")
                out.extend(f"  - {r}" for r in item["risks"])
            out.append("")

    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="批处理链路清单校验/渲染")
    parser.add_argument("command", choices=["validate", "render", "all"], nargs="?", default="all")
    args = parser.parse_args()

    data = load_manifest()
    errors = validate(data)
    if args.command in ("validate", "all"):
        if errors:
            print(f"FAIL：{len(errors)} 处不一致")
            for err in errors:
                print(f"  - {err}")
            if args.command == "validate":
                return 1
        else:
            print("PASS：代码与清单一致")

    if args.command in ("render", "all"):
        MD_PATH.write_text(render(data), encoding="utf-8")
        print(f"已生成 {MD_PATH.relative_to(ROOT)}")
        if args.command == "render":
            return 0

    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
