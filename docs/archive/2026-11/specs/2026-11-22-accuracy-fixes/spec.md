# 准确性基线问题修复 Spec（2026-11-22）

- 日期：2026-11-22
- 输入基线：[accuracy-baseline-2026-11-22.md](../../../../accuracy-baseline-2026-11-22.md)
- 范围：`aistock-app-api`（风口领涨股）+ `aistock-agent-py`（review 持久化、事件物化、事件时间抽取）
- 状态：待用户审阅，批准后进入实现
- 目标：修复基线确认的 4 个确定性缺陷，并建立防复发护栏；随后回补 2026-11-20 晚间链路

---

## 1. 背景与目标

基线报告（每项 10 条）确认：

| 项 | 基线结论 | 判定 |
|---|---|---|
| 行情数值 | 4/4 与东财一致 | 通过 |
| 板块涨跌幅 | 4/4 与同花顺一致 | 通过 |
| 风口领涨股 | 仅 1/4 一致 | **失败** |
| 事件摘要 `summary` | 100% 为空 | **失败** |
| 事件开始时间 | 「暂停至 Y」被当成开始日 | **失败** |
| 11-20 review 报告 | 缺失，晚报降级空壳 | **失败** |
| 播报方向 | 4/5 命中 | 通过（不改） |

本次只修「数据/链路确定性错误」，不改分析结论、不改前端展示、不改 `impact_sectors` 口径。

---

## 2. 已确认根因

### 2.1 风口领涨股跨日（app-api）

- `WindLeaderService.buildTodayHotSpots()`（`WindLeaderService.ts:849-864`）用 `data/hot-sectors.json` 的 `hot_sectors` 按板块名挂龙头。
- `hot-sectors.json` 每日 **03:00 盘前**生成（生产实测 `update_time="2026-11-20 03:00:34"`），其中 `leading_stock_info.change_pct` 是**上一交易日**涨幅。
- `fillLeadingStocksFromTopGainers()`（`WindLeaderService.ts:637-652`）只在 `change_pct == null || < 0` 时替换；**正数旧涨幅被保留** → 今日榜单显示昨日领涨股/涨幅。
- `fillMissingLeadingStocks()`（`:872-897`）虽有「成分股日线日期必须等于榜单交易日」的正确守卫，但只处理缺失/负值，救不了正数旧值。

### 2.2 review 持久化静默失败（agent-py）

- `_persist_review_report()`（`review.py:1093-1117`）调用 `node_api.save_analysis_report()` **不检查返回值**；`data_client.save_analysis_report()` 失败返回 `None` 而不抛错 → 复盘继续按成功走。
- `run_review()`（`review.py:1576-1610`）同样的内联持久化：异常只 `logger.warning`，随后仍 `status="ok"`。
- `ReviewQuickConsumer` / `ReviewFullConsumer`（`event_consumers.py:145-236`）只看 `status == "ok"` 就发布 `review_done` 与 snapshot；`SnapshotConsumer` 按设计不因 review 缺失断链（避免晚报静默丢失），最终 `brief_evening` 读不到 review → `degraded=true`、`missing_sources=["review"]`。
- 生产 11-20 的「brief 存在但 review 缺失」不可能出现在旧串行链路（`_run_evening_chain_task` 在 review 阶段就会 `status=failed`），因此可判定生产走的是事件驱动链路，缺口在 review 持久化与消费者判定。

### 2.3 事件 `summary` 与 `source_event_id` 未物化（agent-py）

- `_materialize_event_entity()`（`event_scrape_sources.py:555-592`）提交的 body 只有 `title/source_type/event_start_time/time_source/time_confidence`。
- app-api `EventEntityInternalRouter` 已支持 `summary` 与 `source_event_id`（`:78-98`），但 Python 侧从未传 → 库内 `summary` 100% 空。

### 2.4 事件开始时间把结束日当开始日（agent-py）

- `_extract_event_start_time()`（`event_scrape_sources.py:442-471`）在无区间时取「文本中第一个绝对日期」。
- 「暂停至 2027-01-10」只有一个日期且是结束日，被当成 `event_start_time` → 已发生事件被误投为未来事件。

---

## 3. 修复设计

### Task 1：app-api 旧快照涨幅守卫

**文件**

- Modify: `aistock-app-api/src/modules/monitor/WindLeaderService.ts`
- Test: `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts`

**新增纯函数 1：`isHotSectorsSnapshotStale`**

```ts
/**
 * 判断 hot-sectors 快照是否早于榜单交易日（盘前旧快照）。
 *
 * hot-sectors.json 每日 03:00 盘前生成，此时 leading_stock_info.change_pct 仍是
 * 上一交易日涨幅；若把它当当日涨幅展示，会出现「板块大涨、领涨股却显示昨日涨幅」。
 * 规则：
 *  - 无法解析 update_time → 视为 stale（宁可不用旧值，也不冒充当日）；
 *  - 快照日期早于交易日期 → stale；
 *  - 同一交易日但生成时间早于 09:30 → stale（盘前生成，pct 必为上一交易日）；
 *  - 其余（含次日凌晨生成，覆盖前一交易日收盘）→ fresh。
 */
export function isHotSectorsSnapshotStale(updateTime: unknown, tradingDate: string): boolean {
    const text = cleanText(updateTime, 40);
    const match = text.match(/(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?/);
    if (!match) return true;
    const snapshotDate = `${match[1]}-${match[2].padStart(2, '0')}-${match[3].padStart(2, '0')}`;
    if (snapshotDate !== tradingDate) return snapshotDate < tradingDate;
    const hour = match[4] != null ? Number(match[4]) : 0;
    const minute = match[5] != null ? Number(match[5]) : 0;
    return hour * 60 + minute < 9 * 60 + 30;
}
```

**新增纯函数 2：`clearStaleLeaderChangePct`**

```ts
/**
 * 旧快照的领涨股涨幅不可信：只清空 change_pct，保留 name/code，
 * 让 fillMissingLeadingStocks 用当日成分股涨幅第一替换；
 * 盘中日线未更新时则显示「涨幅未知」，不展示上一交易日涨幅。
 */
export function clearStaleLeaderChangePct(boards: TodayHotSpotBoard[]): TodayHotSpotBoard[] {
    return boards.map((board) => (
        board.leading_stock?.change_pct == null
            ? board
            : { ...board, leading_stock: { ...board.leading_stock, change_pct: null } }
    ));
}
```

**接线（`buildTodayHotSpots`）**

```ts
const data = loadData();
const hotSectors = data?.hot_sectors ?? [];
const attached = attachLeadingStocks(ranking.boards, hotSectors);
const guarded = isHotSectorsSnapshotStale(data?.update_time, ranking.trading_date)
    ? clearStaleLeaderChangePct(attached)
    : attached;
const boards = await this.fillMissingLeadingStocks(guarded, ranking.trading_date);
```

**为什么只清涨幅、不清龙头名**

- 盘中 Tushare 日线仍停上一交易日，`fillMissingLeadingStocks` 会保持原值；此时把涨幅显示为「未知」是诚实降级。
- 收盘后日线日期等于榜单交易日，`fillLeadingStocksFromTopGainers` 会用当日成分股涨幅第一替换，名称与涨幅一起纠正。
- 不清空 `leading_stock` 可以保留 `hot_sectors` 爬虫命中的正确龙头，避免把所有板块都打成空。

**测试（新增 describe）**

```ts
describe('isHotSectorsSnapshotStale：盘前 03:00 快照识别', () => {
    it('同一交易日 03:00 生成 → stale', () => {
        assert.equal(isHotSectorsSnapshotStale('2026-11-20 03:00:34', '2026-11-20'), true);
    });
    it('快照日期早于交易日期 → stale', () => {
        assert.equal(isHotSectorsSnapshotStale('2026-11-19 03:00:34', '2026-11-20'), true);
    });
    it('次日凌晨生成（覆盖前一交易日收盘）→ fresh', () => {
        assert.equal(isHotSectorsSnapshotStale('2026-11-21 03:00:00', '2026-11-20'), false);
    });
    it('同一交易日收盘后生成 → fresh', () => {
        assert.equal(isHotSectorsSnapshotStale('2026-11-20 16:10:00', '2026-11-20'), false);
    });
    it('update_time 缺失/非法 → stale', () => {
        assert.equal(isHotSectorsSnapshotStale('', '2026-11-20'), true);
        assert.equal(isHotSectorsSnapshotStale(undefined, '2026-11-20'), true);
    });
});

describe('clearStaleLeaderChangePct：旧快照只清涨幅', () => {
    it('清空 change_pct，保留 code/name 与其他字段', () => {
        const boards: TodayHotSpotBoard[] = [
            { ...board('影视院线', 1), leading_stock: { code: '300133', name: '华策影视', change_pct: 3.2 } },
        ];
        const result = clearStaleLeaderChangePct(boards);
        assert.deepEqual(result[0].leading_stock, { code: '300133', name: '华策影视', change_pct: null });
        assert.equal(result[0].board_name, '影视院线');
    });
    it('无龙头 → 原对象返回', () => {
        const item: TodayHotSpotBoard = { ...board('银行', 1), leading_stock: null };
        assert.equal(clearStaleLeaderChangePct([item])[0], item);
    });
    it('清空后交给 fillLeadingStocksFromTopGainers → 用当日成分股第一替换', () => {
        const item = board('影视院线', 1);
        const boards = clearStaleLeaderChangePct([
            { ...item, leading_stock: { code: '300133', name: '华策影视', change_pct: 3.2 } },
        ]);
        const topByCode = new Map([
            [item.board_code, { code: '300251', name: '光线传媒', change_pct: 6.5 }],
        ]);
        const result = fillLeadingStocksFromTopGainers(boards, topByCode);
        assert.deepEqual(result[0].leading_stock, { code: '300251', name: '光线传媒', change_pct: 6.5 });
    });
});
```

测试文件顶部 import 追加 `clearStaleLeaderChangePct`、`isHotSectorsSnapshotStale`。

**验证命令**

```bash
cd d:/aistock/aistock-app-api
node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts
npx tsc --noEmit
```

---

### Task 2：review 持久化不可静默失败（agent-py）

**文件**

- Modify: `aistock-agent-py/src/aistock_agent/agents/workers/review.py`
- Test: `aistock-agent-py/tests/unit/test_review_persist.py`（新建）

**改造 `_persist_review_report`**

去掉 `state` 参数与 `trigger_source` 判断（由调用方判断），返回 `bool`；失败重试 1 次（共 2 次），仍失败只 `logger.error` 并返回 `False`，不抛异常。

```python
_REVIEW_PERSIST_ATTEMPTS = 2


async def _persist_review_report(
    report_date: str,
    artifact: ReviewArtifact,
    *,
    data_source: str = "review_agent",
) -> bool:
    """把复盘写入 Node 端 analysis_reports；返回是否确认写库成功。

    失败重试一次（Node 端偶发 5xx/网络抖动），仍失败只打 error 并返回 False，
    不向上抛——复盘 markdown 仍要交付。调用方必须用返回值决定是否发布
    review_done / 返回 status=ok，禁止把「未写库」当成功（2026-11-20 事故：
    晚报因此读不到 review，降级为空壳）。
    """
    content = _build_review_report(artifact)
    for attempt in range(1, _REVIEW_PERSIST_ATTEMPTS + 1):
        try:
            saved = await node_api.save_analysis_report(
                report_type="review",
                report_date=report_date,
                data_source=data_source,
                content=content,
            )
            if saved is not None:
                return True
            logger.error(
                "review_persist_failed",
                report_date=report_date,
                attempt=attempt,
                reason="save_analysis_report returned None",
            )
        except Exception as e:  # noqa: BLE001
            logger.error(
                "review_persist_failed",
                report_date=report_date,
                attempt=attempt,
                error=str(e),
                exc_info=True,
            )
    return False
```

**`run()` 两个持久化点（缓存命中 L1222 / 正常路径 L1343）**

```python
    if state.get("trigger_source") in {"scheduler", "manual"}:
        persisted = await _persist_review_report(report_date, artifact)
        if persisted:
            await _publish_review_done_if_available(report_date)
```

缓存命中路径同样改为：

```python
            if state.get("trigger_source") in {"scheduler", "manual"}:
                persisted = await _persist_review_report(report_date, rebuilt_artifact)
                if persisted:
                    await _publish_review_done_if_available(report_date)
```

**`run_review()` 持久化段（L1576-1610）**

```python
    persisted = await _persist_review_report(
        report_date,
        artifact,
        data_source=f"review_agent_{snapshot_kind}",
    )
    if not persisted:
        logger.error(
            "run_review_persist_failed_status_degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
        )
        return ReviewRunResult(
            status="degraded",
            report_date=report_date,
            snapshot_kind=snapshot_kind,
            trace_id=trace_id,
            markdown=markdown,
        )
```

约定：`status="ok"` 必须同时满足「已生成、已归档、已缓存、已写库」；持久化失败返回 `degraded`，消费者不会发布 `review_done`，snapshot 会带 `review_degraded=true`，晚报明确标记降级而不是假装成功。

**新增测试 `tests/unit/test_review_persist.py`**

```python
"""review 持久化不可静默失败（2026-11-20 晚报缺 review 事故回归）。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aistock_agent.agents.workers.review import _persist_review_report


def _artifact() -> SimpleNamespace:
    return SimpleNamespace(
        trace_summary="summary",
        markdown="# markdown",
        sectors=[],
        trace=SimpleNamespace(
            unresolved_questions=[],
            model_dump=lambda mode="json": {"unresolved_questions": []},
        ),
        snapshot=SimpleNamespace(
            snapshot_id="snap-1",
            model_dump=lambda mode="json": {"snapshot_id": "snap-1"},
        ),
    )


@pytest.mark.asyncio
async def test_persist_retries_once_then_succeeds():
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(side_effect=[None, {"id": 1}]),
    ) as m:
        ok = await _persist_review_report("2026-11-20", _artifact())
    assert ok is True
    assert m.await_count == 2


@pytest.mark.asyncio
async def test_persist_returns_false_after_two_failures():
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value=None),
    ) as m:
        ok = await _persist_review_report("2026-11-20", _artifact())
    assert ok is False
    assert m.await_count == 2


@pytest.mark.asyncio
async def test_persist_swallows_exception_but_returns_false():
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(side_effect=RuntimeError("boom")),
    ) as m:
        ok = await _persist_review_report("2026-11-20", _artifact())
    assert ok is False
    assert m.await_count == 2


@pytest.mark.asyncio
async def test_persist_passes_data_source():
    with patch(
        "aistock_agent.agents.workers.review.node_api.save_analysis_report",
        new=AsyncMock(return_value={"id": 1}),
    ) as m:
        await _persist_review_report("2026-11-20", _artifact(), data_source="review_agent_quick")
    assert m.call_args.kwargs["data_source"] == "review_agent_quick"
    assert m.call_args.kwargs["report_type"] == "review"
```

**验证命令**

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_review_persist.py -q
```

---

### Task 3：消费者双保险（agent-py）

即使未来有人再次把持久化失败吞掉，也不让缺失的 review 推进到晚报。

**文件**

- Modify: `aistock-agent-py/src/aistock_agent/services/event_consumers.py`
- Test: `aistock-agent-py/tests/unit/test_event_consumers_review_guard.py`（新建，若现有测试文件已覆盖 consumer 可并入）

**新增局部守卫**

```python
def _has_traceable_review_report(report: object) -> bool:
    """review 消费者二次确认：数据库里必须有可追溯、completed 且 content 非空的复盘。"""
    if not isinstance(report, dict):
        return False
    report_id = report.get("id")
    has_valid_id = (
        isinstance(report_id, int) and not isinstance(report_id, bool) and report_id > 0
    ) or (isinstance(report_id, str) and bool(report_id.strip()))
    data_source = report.get("data_source")
    content = report.get("content")
    return (
        has_valid_id
        and report.get("report_type") == "review"
        and report.get("status") == "completed"
        and isinstance(data_source, str)
        and bool(data_source.strip())
        and isinstance(content, dict)
        and bool(content)
    )
```

**`ReviewQuickConsumer.handle`**

用下面的块替换现有 `review_status / review_degraded` 计算与 `review_done` 发布段（`:172-182`）；校验失败时把 `review_status` 降为 `degraded`、不发布 `review_done`、snapshot 带降级标记。

```python
        review_status: str = result.status if result is not None else "degraded"
        if review_status == "ok" and result is not None:
            persisted = await self.ctx.node_api.get_analysis_report_quiet(
                "review", result.report_date
            )
            if not _has_traceable_review_report(persisted):
                logger.error(
                    "review_report_missing_after_persist",
                    report_date=result.report_date,
                    trace_id=trace_id,
                )
                review_status = "degraded"
        review_degraded: bool = review_status != "ok"

        if review_status == "ok" and result is not None:
            await publish_review_done(
                self.ctx.event_bus,
                report_date=result.report_date,
                trace_id=result.trace_id,
            )
```

**`ReviewFullConsumer.handle`**

```python
        verified_ok = result.status == "ok"
        if verified_ok:
            persisted = await self.ctx.node_api.get_analysis_report_quiet(
                "review", report_date
            )
            verified_ok = _has_traceable_review_report(persisted)
            if not verified_ok:
                logger.error(
                    "review_report_missing_after_persist",
                    report_date=report_date,
                    trace_id=trace_id,
                )

        if verified_ok:
            await publish_review_done(
                self.ctx.event_bus,
                report_date=result.report_date,
                trace_id=result.trace_id,
            )

        snapshot_payload: SnapshotPayload = {
            "report_date": report_date,
            "snapshot_kind": "full",
            "trace_id": trace_id,
            "review_degraded": not verified_ok,
            "review_status": "ok" if verified_ok else "degraded",
        }
```

**测试**

```python
"""review 消费者：数据库无 completed 复盘时不得推进 review_done。"""

from unittest.mock import AsyncMock

import pytest

from aistock_agent.services.event_consumers import _has_traceable_review_report


def _report(**overrides):
    base = {
        "id": 1,
        "report_type": "review",
        "status": "completed",
        "data_source": "review_agent_full",
        "content": {"display_report": {"summary": "ok"}},
    }
    base.update(overrides)
    return base


def test_traceable_review_requires_completed_and_content():
    assert _has_traceable_review_report(_report())
    assert not _has_traceable_review_report(None)
    assert not _has_traceable_review_report(_report(status="failed"))
    assert not _has_traceable_review_report(_report(content={}))
    assert not _has_traceable_review_report(_report(data_source=""))
    assert not _has_traceable_review_report(_report(id=0))
```

**验证命令**

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_consumers_review_guard.py -q
```

> 该任务为运行时双保险；Task 2 的 `status=degraded` 是主契约。

---

### Task 4：事件物化补 `summary` / `source_event_id`

**文件**

- Modify: `aistock-agent-py/src/aistock_agent/services/event_scrape_sources.py`
- Test: `aistock-agent-py/tests/unit/test_event_entity_time_extract.py`

**改动（`_materialize_event_entity`）**

在 if/else 前构造：

```python
    title = str(event.get("title", ""))
    # 时间线展示需要摘要；summary 为空时回退 title，避免库内 100% 空。
    summary = str(event.get("summary") or "").strip() or title
    source_event_id = str(event.get("event_id") or "")
```

两个 body 均追加：

```python
            "summary": summary,
            "source_event_id": source_event_id,
```

**测试（追加）**

```python
@pytest.mark.asyncio
async def test_materialize_passes_summary_and_source_event_id(monkeypatch):
    monkeypatch.setattr(settings, "event_entity_enabled", True)
    rec = _rec("华为将于 9/23 发布新品", summary="华为秋季全场景新品发布会将在深圳举行")
    with patch(
        "aistock_agent.services.event_scrape_sources.node_api.post_event_entity",
        new=AsyncMock(return_value={"event_id": "EVT-0001"}),
    ) as m:
        await _materialize_event_entity(rec, "2026-09-15T09:00:00+08:00")
    body = m.call_args.args[0]
    assert body["summary"] == "华为秋季全场景新品发布会将在深圳举行"
    assert body["source_event_id"] == rec["event_id"]


@pytest.mark.asyncio
async def test_materialize_summary_falls_back_to_title(monkeypatch):
    monkeypatch.setattr(settings, "event_entity_enabled", True)
    with patch(
        "aistock_agent.services.event_scrape_sources.node_api.post_event_entity",
        new=AsyncMock(return_value={"event_id": "EVT-0001"}),
    ) as m:
        await _materialize_event_entity(
            _rec("华为将于 9/23 发布新品"), "2026-09-15T09:00:00+08:00"
        )
    body = m.call_args.args[0]
    assert body["summary"] == "华为将于 9/23 发布新品"
    assert body["source_event_id"]
```

**验证命令**

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

---

### Task 5：事件开始时间识别结束日语义

**文件**

- Modify: `aistock-agent-py/src/aistock_agent/services/event_scrape_sources.py`
- Test: `aistock-agent-py/tests/unit/test_event_entity_time_extract.py`

**新增常量与 helper**

```python
# 结束语义前缀：单日期前出现这些词时，该日期是截止日而非开始日。
# 例如「暂停至 2027-01-10」「有效期至 2027年1月10日」——若当开始日会让
# 已发生事件被误投为未来事件。
_END_DATE_PREFIX_RE = _re.compile(r"(?:至|到|截至|截止|直至|延长至|延期至|有效期至)\s*$")
_END_DATE_LOOKBACK = 8


def _first_absolute_date_match(text: str, ref_year: int) -> _re.Match[str] | None:
    """按「年份形式 → M月D日 → 无年份 M/D」优先级返回第一个合法绝对日期。"""
    for pat in _DATE_PATTERNS:
        for match in pat.finditer(text):
            if _parse_event_date(match.group(0), ref_year) is not None:
                return match
    for match in _BARE_MD.finditer(text):
        if _parse_event_date_flexible(match.group(0), ref_year) is not None:
            return match
    return None
```

**替换 `_extract_event_start_time` 的无区间兜底段**

```python
    # 无区间：取第一个绝对日期；若其前缀是「至/截至/截止/直至/延长至/有效期至」，
    # 说明这是结束日而非开始日 → 返回 None，交给 publish_time_fallback。
    first = _first_absolute_date_match(text, ref_year)
    if first is None:
        return None
    prefix = text[max(0, first.start() - _END_DATE_LOOKBACK):first.start()]
    if _END_DATE_PREFIX_RE.search(prefix):
        return None
    return _parse_event_date_flexible(first.group(0), ref_year)
```

**保持不变**

- 区间正则优先（`X 至 Y` / `X-Y` / `X~Y` 取开始日）。
- 无日期返回 `None`；不引入相对日期或 LLM 猜测。

**测试（追加）**

```python
def test_extract_end_date_only_returns_none():
    # 单个「至 Y」是结束日，不是开始日 → None（交给 publish_time_fallback）
    assert (
        _extract_event_start_time("公司股票暂停至 2027-01-10", "", "2026-11-20")
        is None
    )


def test_extract_validity_end_date_returns_none():
    assert (
        _extract_event_start_time("该产品有效期至 2027年1月10日", "", "2026-11-20")
        is None
    )


def test_extract_start_date_with_self_prefix_still_works():
    assert (
        _extract_event_start_time("自 2026-11-01 起停产", "", "2026-11-20")
        == "2026-11-01"
    )


@pytest.mark.asyncio
async def test_materialize_end_only_date_uses_publish_time(monkeypatch):
    monkeypatch.setattr(settings, "event_entity_enabled", True)
    rec = _rec(
        "公司股票暂停至 2027-01-10",
        payload={"publish_time": "2026-11-20 18:00:00"},
    )
    with patch(
        "aistock_agent.services.event_scrape_sources.node_api.post_event_entity",
        new=AsyncMock(return_value={"event_id": "EVT-0003"}),
    ) as m:
        await _materialize_event_entity(rec, "2026-11-20T18:30:00+08:00")
    body = m.call_args.args[0]
    assert body["time_source"] == "publish_time_fallback"
    assert body["event_start_time"] == "2026-11-20T18:00:00+08:00"
```

**验证命令**

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

---

### Task 6：11-20 晚间链路回补

代码部署后执行（显式传 `report_date` 会跳过交易日检查）：

```bash
TOKEN=$(ssh aistock@121.37.46.229 "grep -m1 '^INTERNAL_API_TOKEN=' /home/aistock/aistock-agent-py/.env | cut -d= -f2-")
ssh aistock@121.37.46.229 "curl -sS -X POST http://127.0.0.1:56790/api/agent/admin/trigger/evening_chain -H 'Content-Type: application/json' -H 'X-Internal-Token: $TOKEN' -d '{\"report_date\":\"2026-11-20\"}'"
```

验收：

1. 复盘已落库：

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/agent/report/review/2026-11-20'"
```

预期：`code=0`，`data.status="completed"`，`data.content.display_report.summary` 非空。

2. 晚报不再降级：

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/agent/briefing/post/2026-11-20'"
```

预期：`data.degraded=false`，`data.missing_sources=[]`，`data.items` 非空。

3. 事件摘要回填抽查（部署后新物化事件）：

```bash
ssh aistock@121.37.46.229 "PGPASSWORD=\$DB_PASSWORD psql -h 127.0.0.1 -U aistock -d aistock -c \"SELECT count(*) FILTER (WHERE coalesce(summary,'') <> '') AS with_summary, count(*) AS total FROM event_entities WHERE created_at >= now() - interval '7 days';\""
```

预期：`with_summary` 不再为 0（新事件）。

4. 风口领涨股抽查：

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/cn/wind-leaders/today?limit=10'"
```

预期：抽 3 个板块，与同花顺网页领涨股涨幅一致；盘中若日线未更新，涨幅显示 `null` 而非昨日旧值。

---

## 4. 防复发机制（本方案的核心）

| 机制 | 位置 | 防什么 |
|---|---|---|
| 旧快照判定 + 涨幅置空 | `isHotSectorsSnapshotStale` / `clearStaleLeaderChangePct` | 盘前快照的正数旧涨幅再次被当今日数据 |
| 持久化返回值契约 | `_persist_review_report -> bool` + 重试 + error 日志 | `save_analysis_report` 返回 `None` 被当成功 |
| `ok` 语义收紧 | `run_review` 持久化失败返回 `degraded` | 无库内报告的 review 被下游当可用 |
| 消费者二次回读 | `_has_traceable_review_report` | 未来回归时仍能阻止缺失 review 推进晚报 |
| `review_done` 门禁 | 仅 `persisted=True` / `verified_ok=True` 才发布 | 预测链读到不存在的 trace |
| 物化 payload 契约测试 | `summary` / `source_event_id` 断言 | 字段再次漏传（100% 空） |
| 结束日语义测试 | `_extract_event_start_time` 新增用例 | 「至 Y」再次被当开始日 |
| 结构化错误日志 | `review_persist_failed` 带 `report_date/attempt/reason` | 失败再次不可观测 |

---

## 5. 验证与部署

### 5.1 本地验证（实现后、部署前）

```bash
cd d:/aistock/aistock-app-api
node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts
npx tsc --noEmit

cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_review_persist.py tests/unit/test_event_consumers_review_guard.py tests/unit/test_event_entity_time_extract.py -q
```

### 5.2 部署

```bash
ssh aistock@121.37.46.229 "cd /home/aistock/aistock-app-api && pnpm build && pm2 restart 22 --update-env"
ssh aistock@121.37.46.229 "pm2 restart 28 --update-env"
```

部署后检查：

```bash
ssh aistock@121.37.46.229 "pm2 status && curl -sS http://127.0.0.1:56790/api/cn/wind-leaders/today?limit=3"
```

### 5.3 回滚

- app-api：恢复 `WindLeaderService.ts` 与测试文件旧版本 → `pnpm build && pm2 restart 22`。
- agent-py：恢复 `review.py` / `event_consumers.py` / `event_scrape_sources.py` → `pm2 restart 28`。
- 回滚后行为：领涨股恢复旧逻辑（可能继续显示昨日涨幅）；review 持久化恢复静默失败（不推荐）。

---

## 6. 非目标 / 明确不改

- 不改 `impact_sectors`：news 事件本就不写，calendar 由 07:00 预计算，时间线展示由传导 chain Top3 兜底；基线已记录，不在本次修复范围。
- 不改公告日期：`EastmoneyCrawler.toChinaIso()` 对纯日期补北京 00:00 正确，基线报告需把该条从「缺陷」改为「已核对，非缺陷」。
- 不改播报结论方向/推理质量：基线 4/5 命中，未触发修复阈值。
- 不改前端（App/Web）：接口字段不变，仅数值更准；领涨股盘中可能显示 `change_pct=null`（前端已有空值处理）。
- 不新增定时任务：防复发依赖契约测试与运行时守卫，不加扫描 cron。

---

## 7. 文档与记录（实现完成后）

- 更新 `aistock-app-api/src/modules/monitor/AGENTS.md`：新增「2026-11-22 修复：盘前快照领涨股涨幅」条目。
- 更新 `aistock-agent-py/AGENTS.md`：review 持久化契约（`ok` 必须已写库）、事件物化 `summary/source_event_id`、事件开始时间结束日语义。
- 追加两个仓库的 `changelog-pending.md`。
- 修正 `accuracy-baseline-2026-11-22.md` 的公告日期条目。

---

## 8. 待批准

请确认是否按本 Spec 进入实现：

1. Task 1 旧快照涨幅守卫（app-api）
2. Task 2 review 持久化不可静默 + Task 3 消费者双保险（agent-py）
3. Task 4 事件摘要/source_event_id
4. Task 5 事件结束日语义
5. Task 6 部署 + 11-20 回补验证

批准后按 `tasks.md` 的 TDD 顺序执行。
