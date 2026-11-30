"""仓库路径工具：归档目录严禁依赖当前工作目录（CWD）。

两个根别混用（2026-11-28 迁移阶段1 补 ``package_root``）：

- ``project_root()``  —— 仓库根 ``aistock-agent-py/``。用于**产物**目录：
  ``data/``(audio / douyin_transcripts / ground_truths)、``docs/agent-outputs/``，
  这些不进包、不随 wheel 分发。
- ``package_root()``  —— Python 包根 ``src/aistock_agent/``。用于**随包分发的
  静态数据** ``data/*.json``（板块别名、日历种子、因果边等）。
  文件一挪层级就变，所以包内数据不许再用 ``Path(__file__).parent.parent``。
"""
from __future__ import annotations

from pathlib import Path


def project_root() -> Path:
    """aistock-agent-py 仓库根目录。

    src/aistock_agent/utils/paths.py → parents[3]
    （utils / aistock_agent / src / 仓库根）。
    """
    return Path(__file__).resolve().parents[3]


def package_root() -> Path:
    """Python 包根 src/aistock_agent（随包分发的静态数据在此之下）。

    src/aistock_agent/utils/paths.py → parents[1]
    （utils / aistock_agent）。
    """
    return Path(__file__).resolve().parents[1]


def package_data_dir() -> Path:
    """包内静态数据目录 src/aistock_agent/data（随包分发的 JSON 配置）。"""
    return package_root() / "data"
