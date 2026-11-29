"""方法卡解释器：硬约束声明 → 节点可用的检查报告（B6 阶段 3「稳定引擎」）。

一份声明、两处投影：

- 软约束字段 → 渲染成 prompt（``method_prompt``）；
- 硬约束字段 → 本模块按 ``check`` 类型分派到 ``checks.py`` 的算子，节点据此强制执行。

纪律：

1. **稳定引擎**：解释器只做「遍历声明 + 分派 + 汇总」，不内联任何具体检查逻辑；
   check 类型是「人写的算子库」，新增类型必须写代码注册（不在线自动加类型）。
2. **只读**：不修改 trace / snapshot；节点动作（降置信/拒绝）由调用方决定。
3. **可审计**：每条报告保留 check/field/expect/passed/detail/skipped，日志与
   回放能逐条对账。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from aistock_agent.research.methods.checks import CheckResult, run_check
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)

Confidence = Literal["low", "medium", "high"]

#: 置信度从低到高（只用于确定性降级，不抬高）。
_CONF_ORDER: tuple[Confidence, ...] = ("low", "medium", "high")


@dataclass(frozen=True)
class DeclarationReport:
    """一条硬约束声明的解释结果（保留声明原文，便于审计/回放对账）。"""

    check: str
    field: str | None
    expect: str
    passed: bool
    detail: str
    skipped: bool


def interpret_declarations(
    card: Mapping[str, object] | None,
    section: str,
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    *,
    extra_sources: Mapping[str, SourceRecord] | None = None,
) -> list[DeclarationReport]:
    """解释方法卡某个硬约束小节（如 ``evidence_requirements``）的全部声明。

    卡片缺失 / 小节不是列表 / 小节为空 → 空列表（节点不追加任何检查）。
    """
    if not card:
        return []
    raw_decls = card.get(section)
    if not isinstance(raw_decls, list) or not raw_decls:
        return []

    reports: list[DeclarationReport] = []
    for decl in raw_decls:
        result: CheckResult = run_check(decl, trace, snapshot, extra_sources=extra_sources)
        if isinstance(decl, Mapping):
            field_value = decl.get("field")
            expect_value = decl.get("expect")
            field = field_value if isinstance(field_value, str) else None
            expect = str(expect_value or "")
        else:
            field = None
            expect = str(decl)
        reports.append(
            DeclarationReport(
                check=result.check,
                field=field,
                expect=expect,
                passed=result.passed,
                detail=result.detail,
                skipped=result.skipped,
            )
        )
    return reports


def failed_declarations(reports: Sequence[DeclarationReport]) -> list[DeclarationReport]:
    """失败项（skipped 不算失败：无链/旧卡/未注册类型）。"""
    return [report for report in reports if not report.passed and not report.skipped]


def downgrade_confidence(confidence: Confidence, *, steps: int = 1) -> Confidence:
    """按档位下调置信度（只降不升）。"""
    index = max(0, _CONF_ORDER.index(confidence) - max(1, steps))
    return _CONF_ORDER[index]


def summarize_failures(reports: Sequence[DeclarationReport]) -> str:
    """失败项 → 一行可审计文本（错误信息/日志用）。"""
    return "；".join(
        f"{report.check}[{report.field or '-'}]: {report.detail}" for report in reports
    )


__all__ = [
    "DeclarationReport",
    "downgrade_confidence",
    "failed_declarations",
    "interpret_declarations",
    "summarize_failures",
]
