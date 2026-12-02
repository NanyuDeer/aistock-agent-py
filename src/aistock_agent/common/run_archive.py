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

import structlog

from aistock_agent.utils.paths import project_root

logger = structlog.get_logger(__name__)

# 文件名只保留 alnum 与 -_.，其余（冒号、斜杠、空格等）统一替换为 _
_RUN_ID_UNSAFE = re.compile(r"[^A-Za-z0-9\-_.]")

# 默认归档根（相对仓库根，禁止依赖 CWD）
DEFAULT_ARCHIVE_DIR = Path("docs/agent-outputs/runs")


def _safe_run_id(run_id: str) -> str:
    """清洗 run_id 为安全文件名；全部被替换时退回 ``run``。"""
    safe = _RUN_ID_UNSAFE.sub("_", run_id)
    return safe or "run"


def run_archive_path(
    *,
    profile: str,
    run_id: str,
    report_date: str,
    base_dir: Path | None = None,
) -> Path:
    """返回归档 JSON 的完整路径（不创建目录、不写文件）。

    供调用方在写入前检查同名归档是否已存在，避免降级重放覆盖成功结果。
    """
    root = base_dir if base_dir is not None else project_root() / DEFAULT_ARCHIVE_DIR
    return root / report_date / profile / f"{_safe_run_id(run_id)}.json"


def write_run_archive(
    *,
    profile: str,
    run_id: str,
    report_date: str,
    payload: dict[str, object],
    base_dir: Path | None = None,
    refresh_console: bool = True,
) -> Path:
    """写出 RunArchive JSON 并返回落盘路径。

    Args:
        profile: 运行档案分类（如 ``morning``）。
        run_id: 原始运行 id（用于文件名，会做安全清洗）。
        report_date: 报告日期 ``YYYY-MM-DD``（路径分层）。
        payload: 需要落盘的完整 JSON 结构。
        base_dir: 归档根；None 时使用仓库根下的 ``docs/agent-outputs/runs``。
        refresh_console: 写成功后是否刷新影子对比评测台。仅在生产路径
            （``base_dir is None``）生效；测试传 base_dir 时自动跳过，避免写生产
            输出。刷新失败只告警，绝不阻断归档主链路。

    Returns:
        实际写入的文件路径。
    """
    root = base_dir if base_dir is not None else project_root() / DEFAULT_ARCHIVE_DIR
    path = run_archive_path(
        profile=profile,
        run_id=run_id,
        report_date=report_date,
        base_dir=base_dir,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    if refresh_console and base_dir is None:
        # 延迟 import：shadow_console 只读文件系统，但避免模块级循环依赖；
        # 任何异常只告警，不影响归档返回（落库即刷新是附加动作）。
        try:
            from aistock_agent.common.shadow_console import refresh_shadow_console

            refresh_shadow_console(runs_dir=root)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "shadow_console_refresh_failed",
                error=str(exc),
                report_date=report_date,
                profile=profile,
            )

    return path
