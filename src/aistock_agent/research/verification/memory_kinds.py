"""六类记忆（吸收 V4 §10.1）。

记忆分六类：FACT / CLAIM / JUDGMENT / CASE / METHOD / GOV。

P4 先落地两类（已存在），其余四类作为渐进目标记录：
- METHOD：方法卡（prompts/methods/*.yaml，P1 已建）
- CASE：iterate 冻结切片（iterate/case_builder，已有）

本模块只定义口径常量，供闭环记录引用，不新建持久化通道。
"""

from typing import Literal

MemoryKind = Literal["FACT", "CLAIM", "JUDGMENT", "CASE", "METHOD", "GOV"]

#: 六类记忆的落地状态。`landed` 表示已有真实载体；`planned` 为渐进目标。
_MEMORY_STATUS: dict[MemoryKind, Literal["landed", "planned"]] = {
    "FACT": "planned",
    "CLAIM": "planned",
    "JUDGMENT": "planned",
    "CASE": "landed",
    "METHOD": "landed",
    "GOV": "planned",
}

#: 固定输出顺序，保证同一输入永远得到同一序列。
_MEMORY_ORDER: tuple[MemoryKind, ...] = (
    "FACT",
    "CLAIM",
    "JUDGMENT",
    "CASE",
    "METHOD",
    "GOV",
)


def memory_status(kind: MemoryKind) -> Literal["landed", "planned"]:
    """返回某类记忆的落地状态。"""
    return _MEMORY_STATUS[kind]


def landed_memory_kinds() -> tuple[MemoryKind, ...]:
    """返回当前已落地的记忆类别（固定顺序）。"""
    return tuple(kind for kind in _MEMORY_ORDER if _MEMORY_STATUS[kind] == "landed")


def planned_memory_kinds() -> tuple[MemoryKind, ...]:
    """返回渐进目标（尚未落地）的记忆类别（固定顺序）。"""
    return tuple(kind for kind in _MEMORY_ORDER if _MEMORY_STATUS[kind] == "planned")


__all__ = [
    "MemoryKind",
    "landed_memory_kinds",
    "memory_status",
    "planned_memory_kinds",
]
