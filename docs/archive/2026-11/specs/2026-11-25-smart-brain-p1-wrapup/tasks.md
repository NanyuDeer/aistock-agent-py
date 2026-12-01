# 智慧大脑 P1 收尾包：任务清单

> 依据：`spec.md`（同目录）。每个任务先写失败测试再实现；全部完成后跑第 5 节验证。
> 仓库：`d:\aistock\aistock-agent-py`；解释器：`.\.venv\Scripts\python.exe`。

## Task 1：账本镜像层

- [x] 已完成（13 passed）

**文件**
- 改：`src/aistock_agent/services/judgment_ledger.py`
- 测：`tests/unit/test_judgment_ledger.py`

**步骤**
1. 新增测试：
   - `to_record_payload` 的 `prediction["horizons"] == [{"horizon": "short", "target": "上证指数", "direction": "bullish"}]`。
   - `judgment_from_record` 用 `to_record_payload` 造记录后往返，`judgment == 原始 judgment`（含 `verified_result` 为 None 与已填两种）。
   - `prediction` 缺字段 / 非 dict → 抛 `ValueError`。
   - `write_verified_result`：patch 类方法 `NodeApiClient.save_prediction`，断言入参 `prediction["verified_result"]["status"] == "hit"`；返回 None 时原样返回 None。
2. 运行确认红：
   `.\.venv\Scripts\python.exe -m pytest tests/unit/test_judgment_ledger.py -v`
3. 实现 D1（`MIRROR_KEYS` / `judgment_from_record` / `write_verified_result` / docstring）。
4. 再跑，全绿。

**验收**
- 原有 5 个 ledger 用例不回归。
- `ruff check src/aistock_agent/services/judgment_ledger.py tests/unit/test_judgment_ledger.py` 通过。

## Task 2：validator judgment 验证闭环

- [x] 已完成（6 用例全绿，含回填失败保持 pending）

**文件**
- 改：`src/aistock_agent/services/prediction_validator.py`
- 测：`tests/unit/test_prediction_validator_judgment_guard.py`

**步骤**
1. 重写现有「只跳过」用例为 6 个用例（保留 monkeypatch 类方法/模块函数的隔离方式）：
   - **hit 主链路**：judgment 记录 due 已过；`_verify_horizon` 返回 `{"result": "hit", "actual": "+0.80%", "horizon": ...}`；断言 `save_prediction` 收到 `prediction["verified_result"]["status"] == "hit"`，且随后 `update_prediction_verification(id, "short", entry)` 被调用一次；`run_once()` 返回 1。
   - **wait**：`_verify_horizon` 返回 `{"wait": True}` → 两次写入均未发生，返回 0。
   - **非法 prediction**：`prediction={"judgment_id": "x"}` → 两次写入均未发生，返回 0，且无 `insufficient` 写入。
   - **已有 result**：`verification={"short": {"result": "miss"}}` → 不调用 `_verify_horizon`，返回 0。
   - **未到期**：`due_dates={"short": "2999-01-01"}` → 不调用 `_verify_horizon`，返回 0。
   - **回填失败**：`save_prediction` 返回 None → `update_prediction_verification` 未被调用，返回 0。
2. 运行确认红。
3. 实现 D2（分支 + `_verify_judgment_record`），import `date`、`cast`、`Judgment`/`VerifiedResult`、`judgment_from_record`/`write_verified_result`。
4. 运行确认绿。

**验收**
- 仅 judgment 记录时，旧主链 `_verify_horizon(record, horizon)` 不再被通用循环按 `due_dates` 逐档重复调用（由 hit 用例的调用次数断言覆盖）。
- `mypy` 对该文件无新增错误。

## Task 3：统计口径隔离

- [x] 已完成（`_report_stats` / `_write_validation_profiles` 双处跳过；已核 `attribution_feedback` 按 `source_id` 板块前缀匹配，不消费镜像键，无需改动）

**文件**
- 改：`src/aistock_agent/services/prediction_validator.py`
- 测：`tests/unit/test_prediction_validator_judgment_guard.py`（或新建用例文件内）

**步骤**
1. 新增测试：
   - `_report_stats`：`list_all_predictions` 只返回一条 judgment 记录（`prediction.horizons` 齐全、`verification={"short": {"result": "hit"}}`）；patch `prediction_validator.hit_rate_summary` 为 `AssertionError`；断言 `await _report_stats()` 直接返回、未触发统计。
   - `_write_validation_profiles`：同上输入，patch `set_cached_validation_profile` 为 `AssertionError`；断言返回 0。
2. 确认红。
3. 在两处循环首行加 `source_type == "judgment"` 跳过。
4. 确认绿。
5. 检查 `services/attribution_feedback.py` 对 `list_all_predictions()` 的消费：
   - 若读 `prediction.horizons[].target` → 加同样跳过 + 一条测试；
   - 否则不改，在 changelog 记录「已核不消费镜像键」。

**验收**
- judgment 不出现在 `hit_rate_summary(scope_slots=...)`、`bucket_summary`、画像写入中。

## Task 4：反证选取去顺序依赖

- [x] 已完成（乱序/未引用优先两用例绿，既有断言不变）

**文件**
- 改：`src/aistock_agent/graph/brain/nodes/debate.py`
- 测：`tests/unit/test_brain_nodes.py`

**步骤**
1. 新增/调整测试：
   - 把 `ROWS` 生成的 evidence 倒序后调用 `bear_researcher`，仍选 `ev_idx_high_20261125`。
   - 构造 `insight_research` claim 只引用 `ev_idx_20261125` 时，bear 必须优先选未被引用的 `ev_idx_high_*`。
   - `evidence=[]` 或 `claims=[]` 仍 `degraded/no_counter_evidence`。
2. 确认红（现有实现倒序后会选到其它证据）。
3. 实现 D4。
4. 确认绿；既有 `test_bull_and_bear_use_different_evidence` 不改断言仍通过。

**验收**
- 输出与输入顺序无关。

## Task 5：run_id 唯一化

- [x] 已完成（集成用例连续两次运行 run_id 不同；e2e 透传断言不受影响）

**文件**
- 改：`src/aistock_agent/graph/brain/orchestrator.py`
- 测：`tests/e2e/test_brain_run_api.py`、`tests/unit/`（如有）

**步骤**
1. 新增测试：连续两次 `run_orchestrator(persist=False, timeout_s=...)` 的 `run_id` 不同，且都以 `run_{as_of}_{subject_code}_` 开头；patch `build_brain_graph` 返回空图以离线运行。
2. 确认红。
3. 实现 D5。
4. e2e 断言改前缀匹配。
5. 确认绿。

**验收**
- 同一进程连续运行不产生相同 run_id。
- 日志字段 `run_id` 仍可直接检索。

## Task 6：文档与修改记录

- [x] 已完成（AGENTS.md / CHANGELOG.md / changelog-pending.md / 计划执行状态）

**步骤**
1. `AGENTS.md` brain 条目补三句：
   - judgment 落账由账本追加 `prediction.horizons` 镜像，读回必须走 `judgment_from_record`；
   - 到期验证复用 `_verify_horizon`，先回填 `verified_result` 再写 verification；
   - judgment 不参与 legacy 统计与画像。
2. `CHANGELOG.md` 追加一条 `## [main] 2026-11-25 — 智慧大脑 P1 收尾包`（新增/修复/验证）。
3. `changelog-pending.md` 追加本次改动条目（该文件被 gitignore，仅作过程记录）。
4. 在 `docs/superpowers/plans/2026-11-25-smart-brain-architecture.md` 顶部执行状态补一句「P1 未尽三项已收尾，见 p1-wrapup spec」。

**验收**
- 文档不新建文件；只改已存在文件。

## Task 7：全量验证

- [x] 已完成：定向 48 passed；全量 **5172 passed / 5 skipped**（0 failed，基线 5153 + 新增 19）；ruff 全绿；mypy 293 文件 0 错误；`eval_brain` accuracy=1.0、退出码 0。

```bash
.\.venv\Scripts\python.exe -m pytest tests/unit/test_judgment_ledger.py tests/unit/test_prediction_validator_judgment_guard.py tests/unit/test_brain_nodes.py tests/e2e/test_brain_run_api.py -v
.\.venv\Scripts\python.exe -m pytest tests/
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m mypy src
.\.venv\Scripts\python.exe scripts/eval_brain.py
```

**通过标准**
- 定向用例全绿；
- 全量 ≥ `5153 passed`，skipped 仍为 5，0 failed；
- ruff 无输出问题；mypy 0 错误；
- `eval_brain` 退出码 0、accuracy=1.0。

## 分发前检查（不属于代码任务，完成后由组长执行）

1. 预发开 `BRAIN_ENABLED=true` 跑一次 `/brain/run`，确认落账 + 次日验证任务可读到该记录。
2. 用 `GET /internal/predictions?source_id=jdg_<date>_<code>` 确认 `prediction.horizons` 与 `verified_result` 字段存在。
3. 确认 `GET ?status=verified` 能查到已结算的 judgment 记录（验证 Node 状态翻转）。
