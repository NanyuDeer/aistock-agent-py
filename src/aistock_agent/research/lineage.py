"""跨 worker 的父判断解析（P1.1）。

规范 §5.7：下游只能引用上游已落库的 ``judgment_id``；缺失时标
``parent_status=parent_missing``，禁止伪造。本模块把「读上游报告 → 生成规范 ID」
收敛成唯一实现，worker 不再各自硬编码 ``briefing_xxx`` / 不校验落库状态。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from aistock_agent.research.contracts.artifact import ParentStatus

FetchReport = Callable[[str, str], Awaitable[object | None]]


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
    """按「上游是否已落库」解析父判断。

    - 全部落库 → 全部规范 ID + ``ok``；
    - 部分落库 → 只返回已落库 ID + ``parent_missing``；
    - 都没落库 → 空列表 + ``None``（如手工补历史，无上游可比）；
    - 读取异常 → 已读到的 ID + ``parent_missing``（fail-closed，不抛异常）。
    """
    fetch_fn = fetch or _default_fetch
    parents: list[str] = []
    missing = False
    errored = False
    for spec in specs:
        try:
            report = await fetch_fn(spec.report_type, report_date)
        except Exception:  # noqa: BLE001 - 血缘是附加动作，读取失败不得阻断主流程
            errored = True
            continue
        if report is None:
            missing = True
            continue
        parents.append(spec.judgment_id(report_date))

    if errored:
        return ParentResolution(tuple(parents), "parent_missing")
    if not parents:
        return ParentResolution((), None)
    return ParentResolution(tuple(parents), "parent_missing" if missing else "ok")
