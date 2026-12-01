"""跨 worker 的父判断解析（P1.1）。

规范 §5.7：下游只能引用上游已落库的 ``judgment_id``；缺失时标
``parent_status=parent_missing``，禁止伪造。本模块把「读上游报告 → 生成规范 ID」
收敛成唯一实现，worker 不再各自硬编码 ``briefing_xxx`` / 不校验落库状态。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

import structlog

from aistock_agent.research.contracts.artifact import ParentStatus

logger = structlog.get_logger()

FetchReport = Callable[[str, str], Awaitable[object | None]]

#: 报告对象里可能承载 judgment_id 的路径（按优先级）；覆盖 review 顶层、
#: briefing/midday 外层与 midday_judgment.lineage 嵌套三种既有形状。
_JUDGMENT_ID_PATHS: tuple[tuple[str, ...], ...] = (
    ("judgment_id",),
    ("lineage", "judgment_id"),
    ("prediction", "lineage", "judgment_id"),
    ("content", "judgment_id"),
    ("content", "lineage", "judgment_id"),
    ("content", "midday_judgment", "lineage", "judgment_id"),
    ("content", "judgment", "judgment_id"),
)


def extract_judgment_id(report: object) -> str | None:
    """从落库报告对象提取 judgment_id；缺失/类型不符返回 None。"""
    if not isinstance(report, Mapping):
        return None
    for path in _JUDGMENT_ID_PATHS:
        value: object = report
        for key in path:
            value = value.get(key) if isinstance(value, Mapping) else None
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


@dataclass(frozen=True)
class ParentSpec:
    """一个上游：``report_type`` 用于读落库报告，``judgment_prefix`` 生成规范 ID。"""

    report_type: str
    judgment_prefix: str

    def judgment_id(self, report_date: str) -> str:
        return f"{self.judgment_prefix}:{report_date}"


@dataclass(frozen=True)
class ParentResolution:
    """父判断解析结果；``parent_status`` 为 None 表示「无上游可引用」。"""

    parent_judgment_ids: tuple[str, ...]
    parent_status: ParentStatus | None


async def _default_fetch(report_type: str, report_date: str) -> object | None:
    # 延迟 import，避免 research 包在 import 期依赖数据客户端（测试可注入 fetch）
    from aistock_agent.tools.data.data_client import node_api

    return await node_api.get_analysis_report_quiet(report_type, report_date)


async def resolve_persisted_parents(
    report_date: str,
    specs: Sequence[ParentSpec],
    *,
    fetch: FetchReport | None = None,
) -> ParentResolution:
    """按「上游 judgment 是否真已落库」解析父判断。

    「报告存在」不等于「judgment 已落库」：必须能从报告里读到与规范一致的
    ``judgment_id`` 才引用；缺失/不匹配一律按缺失处理（§5.7 规则 3）。

    - 全部落库 → 全部规范 ID + ``ok``；
    - 部分落库 → 只返回已落库 ID + ``parent_missing``；
    - 都没落库 → 空列表 + ``None``（如手工补历史，无上游可比）；
    - 读取异常 → 已读到的 ID + ``parent_missing``（fail-closed，不抛异常）。
    """
    fetch_fn = fetch or _default_fetch
    parents: list[str] = []
    missing = False
    invalid = False
    errored = False
    for spec in specs:
        expected = spec.judgment_id(report_date)
        try:
            report = await fetch_fn(spec.report_type, report_date)
        except Exception:  # noqa: BLE001 - 血缘是附加动作，读取失败不得阻断主流程
            errored = True
            continue
        if report is None:
            missing = True
            continue
        found = extract_judgment_id(report)
        if found != expected:
            logger.warning(
                "lineage_parent_judgment_unavailable",
                report_type=spec.report_type,
                report_date=report_date,
                expected=expected,
                found=found,
            )
            invalid = True
            continue
        parents.append(expected)

    if errored or invalid:
        return ParentResolution(tuple(parents), "parent_missing")
    if not parents:
        # 所有上游都确实不存在（非“存在但无 judgment_id”）：无父可比
        return ParentResolution((), None)
    return ParentResolution(tuple(parents), "parent_missing" if missing else "ok")
