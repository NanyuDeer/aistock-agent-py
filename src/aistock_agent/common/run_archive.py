"""RunArchive：把一次运行的影子/正式产物落为可审计 JSON。

P1-3a 用途：晨报影子模式把 baseline（旧报告）与 candidate（BriefingEnvelope）
成对落盘，供离线对比；不写数据库、不参与线上读取。

路径约定：``<root>/<report_date>/<profile>/<run_id>.json``。
默认 root 为仓库根 ``docs/agent-outputs/runs``；测试可传 ``base_dir`` 重定向。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from aistock_agent.utils.paths import project_root

# 文件名只保留 alnum 与 -_.，其余（冒号、斜杠、空格等）统一替换为 _
_RUN_ID_UNSAFE = re.compile(r"[^A-Za-z0-9\-_.]")

# 默认归档根（相对仓库根，禁止依赖 CWD）
DEFAULT_ARCHIVE_DIR = Path("docs/agent-outputs/runs")


def _safe_run_id(run_id: str) -> str:
    """清洗 run_id 为安全文件名；全部被替换时退回 ``run``。"""
    safe = _RUN_ID_UNSAFE.sub("_", run_id)
    return safe or "run"


def write_run_archive(
    *,
    profile: str,
    run_id: str,
    report_date: str,
    payload: dict[str, object],
    base_dir: Path | None = None,
) -> Path:
    """写出 RunArchive JSON 并返回落盘路径。

    Args:
        profile: 运行档案分类（如 ``morning``）。
        run_id: 原始运行 id（用于文件名，会做安全清洗）。
        report_date: 报告日期 ``YYYY-MM-DD``（路径分层）。
        payload: 需要落盘的完整 JSON 结构。
        base_dir: 归档根；None 时使用仓库根下的 ``docs/agent-outputs/runs``。

    Returns:
        实际写入的文件路径。
    """
    root = base_dir if base_dir is not None else project_root() / DEFAULT_ARCHIVE_DIR
    path = root / report_date / profile / f"{_safe_run_id(run_id)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path
