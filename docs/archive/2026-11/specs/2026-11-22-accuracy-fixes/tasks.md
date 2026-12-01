# 准确性基线问题修复 Tasks

> 配套 Spec：[spec.md](./spec.md)
> 执行顺序：Task 1 → Task 5（先测试后实现），Task 6 部署与回补最后执行。
> 约束：每个 Task 先写 RED 测试，再改实现，本地验证通过后提交。

---

## Task 1：app-api 旧快照领涨股涨幅守卫

**Files**
- Modify: `aistock-app-api/src/modules/monitor/WindLeaderService.ts`
- Test: `aistock-app-api/src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts`

- [x] 1.1 在测试文件 import 中追加 `isHotSectorsSnapshotStale`、`clearStaleLeaderChangePct`
- [x] 1.2 新增 `describe('isHotSectorsSnapshotStale')` 5 个用例（同日 03:00 / 早于交易日 / 次日凌晨 / 同日收盘后 / 缺失或非法）
- [x] 1.3 新增 `describe('clearStaleLeaderChangePct')` 3 个用例（清涨幅保名称 / 无龙头原样 / 清空后由 top gainer 替换）
- [x] 1.4 运行测试确认 RED

```bash
cd d:/aistock/aistock-app-api
node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts
```

预期：FAIL，提示 `isHotSectorsSnapshotStale is not a function` 或导出不存在。

- [x] 1.5 在 `WindLeaderService.ts` 新增 `isHotSectorsSnapshotStale` 与 `clearStaleLeaderChangePct`（代码见 spec Task 1）
- [x] 1.6 在 `buildTodayHotSpots()` 接线：`attachLeadingStocks` 后按 stale 决定是否 `clearStaleLeaderChangePct`，再传给 `fillMissingLeadingStocks`
- [x] 1.7 运行测试确认 GREEN

```bash
cd d:/aistock/aistock-app-api
node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts
npx tsc --noEmit
```

预期：全部 PASS，`tsc` 0 error。

- [x] 1.8 追加修改记录到 `aistock-app-api/changelog-pending.md`
- [x] 1.9 提交

```bash
git add src/modules/monitor/WindLeaderService.ts src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts changelog-pending.md
git commit -m "fix(monitor): ignore pre-market stale leader change_pct"
```

---

## Task 2：review 持久化不可静默失败

**Files**
- Modify: `aistock-agent-py/src/aistock_agent/agents/workers/review.py`
- Create: `aistock-agent-py/tests/unit/test_review_persist.py`

- [x] 2.1 新建 `tests/unit/test_review_persist.py`，包含 4 个用例（失败后重试成功 / 两次失败返回 False / 异常吞掉返回 False / 透传 data_source）
- [x] 2.2 运行测试确认 RED

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_review_persist.py -q
```

预期：FAIL，`_persist_review_report` 签名不接受 `data_source` 或未返回 bool。

- [x] 2.3 重构 `_persist_review_report(report_date, artifact, *, data_source="review_agent") -> bool`：检查返回值、异常记录 error、重试 1 次
- [x] 2.4 `run()` 两个调用点改为使用返回值；只有 `persisted=True` 且 `trigger_source in {scheduler, manual}` 才发布 `review_done`
- [x] 2.5 `run_review()` 持久化段改用新函数；`persisted=False` 时返回 `status="degraded"`
- [x] 2.6 运行测试确认 GREEN

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_review_persist.py -q
```

预期：4 passed。

- [x] 2.7 追加修改记录到 `aistock-agent-py/changelog-pending.md`
- [x] 2.8 提交

```bash
git add src/aistock_agent/agents/workers/review.py tests/unit/test_review_persist.py changelog-pending.md
git commit -m "fix(review): fail loudly when review report persist fails"
```

---

## Task 3：review 消费者二次回读守卫

**Files**
- Modify: `aistock-agent-py/src/aistock_agent/services/event_consumers.py`
- Create: `aistock-agent-py/tests/unit/test_event_consumers_review_guard.py`

- [x] 3.1 新建测试：`_has_traceable_review_report` 对 completed + 非空 content 返回 True，其余 False
- [x] 3.2 运行测试确认 RED

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_consumers_review_guard.py -q
```

预期：FAIL，函数不存在。

- [x] 3.3 新增 `_has_traceable_review_report(report) -> bool`
- [x] 3.4 `ReviewQuickConsumer.handle`：`status=="ok"` 后回读 `get_analysis_report_quiet("review", report_date)`；不可追溯则降级，不发布 `review_done`
- [x] 3.5 `ReviewFullConsumer.handle`：同样回读；`verified_ok=False` 时不发布 `review_done`，snapshot payload 带 `review_degraded=true`
- [x] 3.6 运行测试确认 GREEN，并跑现有 consumer 测试

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_consumers_review_guard.py -q
.venv/Scripts/python -m pytest tests/unit -k "consumer" -q
```

预期：全部 PASS。

- [x] 3.7 追加修改记录并提交

```bash
git add src/aistock_agent/services/event_consumers.py tests/unit/test_event_consumers_review_guard.py changelog-pending.md
git commit -m "fix(consumers): verify review report before downstream"
```

---

## Task 4：事件物化补 `summary` / `source_event_id`

**Files**
- Modify: `aistock-agent-py/src/aistock_agent/services/event_scrape_sources.py`
- Test: `aistock-agent-py/tests/unit/test_event_entity_time_extract.py`

- [x] 4.1 追加 2 个测试：透传非空 summary + source_event_id；空 summary 回退 title
- [x] 4.2 运行测试确认 RED

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

预期：FAIL，`body["summary"]` KeyError 或值为空。

- [x] 4.3 `_materialize_event_entity` 在分支前构造 `title/summary/source_event_id`
- [x] 4.4 两个 body 均加入 `summary`、`source_event_id`
- [x] 4.5 运行测试确认 GREEN

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

预期：全部 PASS。

- [x] 4.6 追加修改记录并提交

```bash
git add src/aistock_agent/services/event_scrape_sources.py tests/unit/test_event_entity_time_extract.py changelog-pending.md
git commit -m "fix(events): persist summary and source_event_id"
```

---

## Task 5：事件开始时间识别结束日语义

**Files**
- Modify: `aistock-agent-py/src/aistock_agent/services/event_scrape_sources.py`
- Test: `aistock-agent-py/tests/unit/test_event_entity_time_extract.py`

- [x] 5.1 追加 4 个测试：`暂停至 Y → None`、`有效期至 Y → None`、`自 X 起 → X`、结束日物化走 `publish_time_fallback`
- [x] 5.2 运行测试确认 RED

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

预期：前两个用例 FAIL，`_extract_event_start_time` 返回了结束日。

- [x] 5.3 新增 `_END_DATE_PREFIX_RE`、`_END_DATE_LOOKBACK`、`_first_absolute_date_match`
- [x] 5.4 替换 `_extract_event_start_time` 无区间兜底段：前缀命中结束语义返回 `None`
- [x] 5.5 运行测试确认 GREEN（含既有区间/无日期用例）

```bash
cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_event_entity_time_extract.py -q
```

预期：全部 PASS。

- [x] 5.6 追加修改记录并提交

```bash
git add src/aistock_agent/services/event_scrape_sources.py tests/unit/test_event_entity_time_extract.py changelog-pending.md
git commit -m "fix(events): treat end-date-only as publish time fallback"
```

---

## Task 6：全量验证、部署与 11-20 回补

- [x] 6.1 本地全量相关测试与类型检查

```bash
cd d:/aistock/aistock-app-api
node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts
npx tsc --noEmit

cd d:/aistock/aistock-agent-py
.venv/Scripts/python -m pytest tests/unit/test_review_persist.py tests/unit/test_event_consumers_review_guard.py tests/unit/test_event_entity_time_extract.py -q
```

- [x] 6.2 同步代码到生产并重启

```bash
ssh aistock@121.37.46.229 "cd /home/aistock/aistock-app-api && pnpm build && pm2 restart 22 --update-env"
ssh aistock@121.37.46.229 "pm2 restart 28 --update-env"
ssh aistock@121.37.46.229 "pm2 status"
```

- [x] 6.3 触发 11-20 晚间链路回补

```bash
TOKEN=$(ssh aistock@121.37.46.229 "grep -m1 '^INTERNAL_API_TOKEN=' /home/aistock/aistock-agent-py/.env | cut -d= -f2-")
ssh aistock@121.37.46.229 "curl -sS -X POST http://127.0.0.1:56790/api/agent/admin/trigger/evening_chain -H 'Content-Type: application/json' -H 'X-Internal-Token: $TOKEN' -d '{\"report_date\":\"2026-11-20\"}'"
```

- [x] 6.4 验证 review 已落库

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/agent/report/review/2026-11-20'"
```

预期：`status="completed"`，`content.display_report.summary` 非空。

- [x] 6.5 验证晚报不降级

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/agent/briefing/post/2026-11-20'"
```

预期：`degraded=false`，`missing_sources=[]`，`items` 非空。

- [x] 6.6 验证事件 summary 回填（近 7 天新事件）

```bash
ssh aistock@121.37.46.229 "PGPASSWORD=\$DB_PASSWORD psql -h 127.0.0.1 -U aistock -d aistock -c \"SELECT count(*) FILTER (WHERE coalesce(summary,'') <> '') AS with_summary, count(*) AS total FROM event_entities WHERE created_at >= now() - interval '7 days';\""
```

预期：`with_summary > 0`。

- [x] 6.7 抽查风口领涨股

```bash
ssh aistock@121.37.46.229 "curl -sS 'http://127.0.0.1:56790/api/cn/wind-leaders/today?limit=10'"
```

预期：抽 3 个板块与同花顺一致；盘中日线未更新时 `change_pct=null`。

- [x] 6.8 更新 `accuracy-baseline-2026-11-22.md`：公告日期条目改为「已核对，非缺陷」；补记 11-20 回补结果
- [x] 6.9 更新模块 `AGENTS.md` 与 `changelog-pending.md`
- [x] 6.10 汇总结果，向用户验收

---

## 验收线

- [x] app-api 单测 + `tsc` 全绿
- [x] agent-py 3 个测试文件全绿
- [x] 11-20 review `status=completed` 且 content 非空
- [x] 11-20 晚报 `degraded=false`、`missing_sources=[]`
- [x] 近 7 天新物化事件 `summary` 非空（回填 29 条，29/117）
- [x] 风口领涨股抽查 3/3 与同花顺一致（银行/保险/猪肉均第 1；涨跌幅与通达信逐只一致）
