"""节奏大师取数接缝（新链 D1 / T11）。

问题（2026-12-02 设计 spec §1.1）：`rhythm_master.run()` 的输入全部来自 Node 接口，
且散落在 4 个函数、14 处调用点。既有回放隔离把 `NodeApiClient.get` 对非 news 路径
一律返回 `None`，于是回放能跑通、卡也能合成（降级逻辑很全），**但结论全是缺省值**
—— 门禁拿到的是「假绿」。

本模块把取数收成一个接缝：

- :class:`LiveRhythmSource` 生产用，转发到 `node_api`；`record=True` 时把每次响应
  按 ``(方法, 参数)`` 录进内存，供落 RunArchive 形成冻结切片。
- :class:`ReplayRhythmSource` 回放用，只从冻结响应包取值，**绝不触网**；取不到的
  调用记进 ``misses`` 并按缺省处理（沿用原降级语义，不伪造数据）。

切片形状（``responses`` 为扁平字典，键见 :func:`response_key`）::

    {
      "get_index_kline|[\"000001.SH\"]|{\"days\": 130, \"end_date\": \"20261201\"}": [...],
      "get_close_snapshot|[\"20261201\"]|{}": {...}
    }

刻意不做「语义字段名」映射（如 ``market_snapshot``）：语义命名要随取数点变动同步
维护，一处漏改就是静默错配；键由方法名+参数确定性生成，录制与回放必然对齐。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Protocol, cast, runtime_checkable


def response_key(method: str, args: tuple[object, ...], kwargs: Mapping[str, object]) -> str:
    """确定性响应键：``方法|位置参数JSON|关键字参数JSON``。

    ``default=str`` 兜住非 JSON 原生类型（历史上出现过 date 对象），保证录制/回放
    两侧算出同一个键。
    """
    a = json.dumps(list(args), ensure_ascii=False, sort_keys=True, default=str)
    k = json.dumps(dict(kwargs), ensure_ascii=False, sort_keys=True, default=str)
    return f"{method}|{a}|{k}"


def _jsonable(value: object) -> object:
    """把响应规整成可落盘的纯 JSON（None 原样保留，不转成 {}）。"""
    if value is None:
        return None
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _as_dict(raw: object) -> dict[str, object] | None:
    """响应 → dict | None（非 dict 一律视为缺失，不硬转）。"""
    return raw if isinstance(raw, dict) else None


def _as_rows(raw: object) -> list[dict[str, object]]:
    """响应 → 行列表；非 list 或无元素时返回空列表（调用方按「无数据」处理）。"""
    return list(cast("list[dict[str, object]]", raw)) if isinstance(raw, list) else []


@runtime_checkable
class RhythmSource(Protocol):
    """节奏大师所需的全部外部读取（写操作单独一个方法）。"""

    async def get_rhythm_report(
        self, target_date: str, slot: str
    ) -> dict[str, object] | None: ...

    async def get_intraday_sectors(self) -> dict[str, object] | None: ...

    async def get_index_kline(
        self, code: str, *, days: int, end_date: str
    ) -> list[dict[str, object]]: ...

    async def get_fear_greed(self) -> dict[str, object]: ...

    async def get_ths_index_map(self) -> list[dict[str, object]]: ...

    async def get_ths_daily_range(
        self, code: str, start: str, end: str
    ) -> list[dict[str, object]] | None: ...

    async def get_close_snapshot(self, trade_date: str) -> dict[str, object] | None: ...

    async def get_event_entities(
        self, params: Mapping[str, object]
    ) -> list[dict[str, object]] | None: ...

    async def get_calendar_events(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None: ...

    async def get_economic_calendar(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None: ...

    async def get_analysis_report_quiet(
        self, report_type: str, score_date: str
    ) -> dict[str, object] | None: ...

    async def save_analysis_report(self, **kwargs: object) -> object: ...


_READ_METHODS = (
    "get_rhythm_report",
    "get_intraday_sectors",
    "get_index_kline",
    "get_fear_greed",
    "get_ths_index_map",
    "get_ths_daily_range",
    "get_close_snapshot",
    "get_event_entities",
    "get_calendar_events",
    "get_economic_calendar",
    "get_analysis_report_quiet",
)


class LiveRhythmSource:
    """生产接缝：转发 ``node_api``；可选录制响应作为冻结切片。

    ``client`` 显式传入是**有意**的：worker 模块级 `node_api` 被大量既有测试
    monkeypatch，构造时按调用点取当前模块全局，才能让既有 patch 继续生效
    （若在本模块导入期绑定，"替换模块属性"那类 patch 会打空 → 打到真网络）。
    """

    def __init__(self, client: object | None = None, *, record: bool = False) -> None:
        if client is None:
            # 延迟导入：避免 worker ↔ source 的导入期耦合
            from aistock_agent.tools.data.data_client import node_api as _client

            client = _client
        self._client = client
        self._record = record
        # 键 → 响应；record=False 时恒为空
        self.responses: dict[str, object] = {}
        self.calls: int = 0

    async def _read(self, method: str, *args: object, **kwargs: object) -> object:
        self.calls += 1
        result = await getattr(self._client, method)(*args, **kwargs)
        if self._record:
            self.responses[response_key(method, args, kwargs)] = _jsonable(result)
        return result

    async def get_rhythm_report(
        self, target_date: str, slot: str
    ) -> dict[str, object] | None:
        return _as_dict(await self._read("get_rhythm_report", target_date, slot))

    async def get_intraday_sectors(self) -> dict[str, object] | None:
        return _as_dict(await self._read("get_intraday_sectors"))

    async def get_index_kline(
        self, code: str, *, days: int, end_date: str
    ) -> list[dict[str, object]]:
        return _as_rows(await self._read("get_index_kline", code, days=days, end_date=end_date))

    async def get_fear_greed(self) -> dict[str, object]:
        return _as_dict(await self._read("get_fear_greed")) or {}

    async def get_ths_index_map(self) -> list[dict[str, object]]:
        return _as_rows(await self._read("get_ths_index_map"))

    async def get_ths_daily_range(
        self, code: str, start: str, end: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_ths_daily_range", code, start, end)
        return None if raw is None else _as_rows(raw)

    async def get_close_snapshot(self, trade_date: str) -> dict[str, object] | None:
        return _as_dict(await self._read("get_close_snapshot", trade_date))

    async def get_event_entities(
        self, params: Mapping[str, object]
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_event_entities", params)
        return None if raw is None else _as_rows(raw)

    async def get_calendar_events(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_calendar_events", date_from, date_to)
        return None if raw is None else _as_rows(raw)

    async def get_economic_calendar(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_economic_calendar", date_from, date_to)
        return None if raw is None else _as_rows(raw)

    async def get_analysis_report_quiet(
        self, report_type: str, score_date: str
    ) -> dict[str, object] | None:
        return _as_dict(
            await self._read("get_analysis_report_quiet", report_type, score_date)
        )

    async def save_analysis_report(self, **kwargs: object) -> object:
        # 写操作不录进切片：录制的是「输入」，写由 run() 的返回值承担。
        return await self._client.save_analysis_report(**kwargs)  # type: ignore[attr-defined]


class ReplayRhythmSource:
    """回放接缝：只读冻结响应，零网络。

    ``misses`` 供测试钉住「切片没覆盖到某次取数」——非空即说明该案例切片不完整，
    应当在产片阶段补录，而不是在回放里静默降级。
    """

    def __init__(self, responses: Mapping[str, object] | None) -> None:
        self._responses: dict[str, object] = dict(responses or {})
        self.misses: list[str] = []
        self.calls: int = 0
        self.writes: int = 0

    async def _read(self, method: str, *args: object, **kwargs: object) -> object:
        self.calls += 1
        key = response_key(method, args, kwargs)
        if key in self._responses:
            return self._responses[key]
        # 同参数重复调用（如 tail 依次回退 midday/morning）在录制期只落一份，
        # 参数不同即不同键；未命中说明切片缺这次取数。
        self.misses.append(key)
        return None

    async def get_rhythm_report(
        self, target_date: str, slot: str
    ) -> dict[str, object] | None:
        return _as_dict(await self._read("get_rhythm_report", target_date, slot))

    async def get_intraday_sectors(self) -> dict[str, object] | None:
        return _as_dict(await self._read("get_intraday_sectors"))

    async def get_index_kline(
        self, code: str, *, days: int, end_date: str
    ) -> list[dict[str, object]]:
        return _as_rows(await self._read("get_index_kline", code, days=days, end_date=end_date))

    async def get_fear_greed(self) -> dict[str, object]:
        return _as_dict(await self._read("get_fear_greed")) or {}

    async def get_ths_index_map(self) -> list[dict[str, object]]:
        return _as_rows(await self._read("get_ths_index_map"))

    async def get_ths_daily_range(
        self, code: str, start: str, end: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_ths_daily_range", code, start, end)
        return None if raw is None else _as_rows(raw)

    async def get_close_snapshot(self, trade_date: str) -> dict[str, object] | None:
        return _as_dict(await self._read("get_close_snapshot", trade_date))

    async def get_event_entities(
        self, params: Mapping[str, object]
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_event_entities", params)
        return None if raw is None else _as_rows(raw)

    async def get_calendar_events(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_calendar_events", date_from, date_to)
        return None if raw is None else _as_rows(raw)

    async def get_economic_calendar(
        self, date_from: str, date_to: str
    ) -> list[dict[str, object]] | None:
        raw = await self._read("get_economic_calendar", date_from, date_to)
        return None if raw is None else _as_rows(raw)

    async def get_analysis_report_quiet(
        self, report_type: str, score_date: str
    ) -> dict[str, object] | None:
        return _as_dict(
            await self._read("get_analysis_report_quiet", report_type, score_date)
        )

    async def save_analysis_report(self, **kwargs: object) -> object:
        # 回放不写库、不回放写操作（与 replay_layer 的 node_noop 同语义）。
        self.writes += 1
        return None


def source_from_state(
    state: Mapping[str, object],
    *,
    client: object | None = None,
    record: bool = False,
) -> RhythmSource:
    """按 state 决定用哪个接缝；生产默认 Live（是否录制由调用方按影子 flag 定）。

    - ``state["rhythm_source"]``：测试/高级用途直接注入。
    - ``state["rhythm_responses"]``：回放，值为冻结响应包。
    - 否则：Live（``client`` 传当前模块全局的 ``node_api``，保证既有 patch 生效）。
    """
    injected = state.get("rhythm_source")
    if injected is not None:
        return injected  # type: ignore[return-value]
    responses = state.get("rhythm_responses")
    if isinstance(responses, Mapping):
        return ReplayRhythmSource(responses)
    return LiveRhythmSource(client=client, record=record)


__all__ = [
    "LiveRhythmSource",
    "ReplayRhythmSource",
    "RhythmSource",
    "response_key",
    "source_from_state",
]
