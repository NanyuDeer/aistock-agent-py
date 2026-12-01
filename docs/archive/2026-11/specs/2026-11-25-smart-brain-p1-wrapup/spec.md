# 智慧大脑 P1 收尾包：验证闭环 + 反证选取 + run_id

> 状态：**已批准并实现**（2026-11-25，待提交；验证记录见 `tasks.md` Task 7）。
> 上位规格：`docs/superpowers/specs/2026-11-25-smart-brain-architecture/spec.md`（L180：`prediction_validator` 增加 judgment 分支，到期回填 `verified_result`）。
> 范围仓库：仅 `aistock-agent-py`。不改 app-api 现有 `/internal/*` 契约、不加 DB 列、不改前端。

## 1. 目标

| # | 目标 | 验收 |
|---|------|------|
| G1 | judgment 记录到期后写入 verification entry，并在同一条记录回填 `verified_result`，Node 侧状态可转 `verified` | 单测覆盖 hit/miss/insufficient/wait/非法/幂等 6 类；全量回归通过 |
| G2 | `bear_researcher` 反证选取与 evidence 数组顺序无关 | 乱序输入仍选同一条回撤证据 |
| G3 | `run_id` 同日同标的唯一 | 连续两次运行 run_id 不同；e2e 改前缀断言 |

## 2. 非目标

- 不做 P2：5 个研究子图、工具扩到 15+、`calibrator`/`method_evolver` 回灌、LLM 辩论。
- 不做 P3：七出口分发、`briefing.v1` 映射、推送只推变化、旧接口下线。
- 不改 app-api 路由、表结构、Node 侧查询口径。
- 不改变旧预测验证主链口径（v4/4.0、k 带、`[due, due+3]` 窗口语义保持逐字不变）。
- 不新增文件（除本文档与 tasks.md）。
- 不做 `due_dates_approximate`：judgment 单档位不需要。

## 3. 关键事实（决策依据）

1. Node `PUT /internal/predictions/:id/verification` 强制 `horizon` 为非空字符串（`aistock-app-api/src/modules/prediction/internalRouter.ts` L259-264）。Judgment 自带 `horizon`，可直接传。
2. Node 把记录转 `verified` 的唯一条件是：`prediction.horizons` 非空，且每个 horizon 的 verification entry 都有 `result ∈ {hit,miss,insufficient}`（`PredictionRecordService.ts` L245-265）。
3. 当前 judgment payload 没有 `prediction.horizons`（`services/judgment_ledger.py` L19-27），所以验证结果即使写入，状态也永远停在 pending。
4. 现成 `_verify_horizon` 已实现到期窗口、目标解析、k 带三方向判定、`wait` / `insufficient` 语义（`services/prediction_validator.py` L350-500），**judgment 直接复用，不复制判定逻辑**。
5. `Judgment` 是 `extra="forbid"`（`schemas/judgment.py` L110），镜像键必须在读回时剥离。
6. `INDEX_TARGETS` 只有中文名键；裸码 `"000001"` 会被解析成个股（`services/prediction_targets.py` L70-80）。因此镜像 `target` 必须用 `judgment.subject`（如「上证指数」），不能用 `subject_code`。

## 4. 设计决策

### D1 账本镜像层（唯一 Node 兼容点）

`services/judgment_ledger.py`：

- `MIRROR_KEYS = ("horizons",)`。
- `to_record_payload(judgment)` 在 `prediction` 内追加：

```python
"horizons": [
    {
        "horizon": judgment.horizon,
        "target": judgment.subject,      # 中文名才能命中 INDEX_TARGETS；不能传 subject_code
        "direction": judgment.direction,
    }
],
```

- 新增 `judgment_from_record(record: dict) -> Judgment`：取 `record["prediction"]`，剥离 `MIRROR_KEYS` 后 `Judgment.model_validate`；`prediction` 非 dict 或校验失败直接抛 `ValueError`（由调用方降级）。
- 新增 `async def write_verified_result(judgment) -> dict | None`：直接 `node_api.save_prediction(to_record_payload(judgment))`，不做「先查后写」（本意就是更新既有记录）；返回 `None` 由调用方视为失败。
- `write_judgment` 的「先查后写」保持不变。
- 模块 docstring 增加一条硬约束：**任何读回 judgment 的代码必须走 `judgment_from_record`**（P2 子图/校准同样适用）。

### D2 validator judgment 分支

`services/prediction_validator.py`：

- 把 L1059-1063 的 `continue` 改为：

```python
if record.get("source_type") == "judgment":
    updated += await _verify_judgment_record(record, today=today)
    continue
```

- 新增 `_verify_judgment_record(record, *, today: date) -> int`，顺序固定：

1. `judgment_from_record(record)`；失败 → `logger.warning("prediction_validate_judgment_invalid", id=...)`，return 0。**绝不写 insufficient**（契约坏了不能伪装成验证结果）。
2. `horizon = judgment.horizon`；`due_date = record["due_dates"].get(horizon) or judgment.due_date`；`due_date > today.isoformat()` → return 0。
3. `_should_skip_horizon(record["verification"].get(horizon))` → return 0（幂等）。
4. `entry = await _verify_horizon(record, horizon)`；`entry.get("wait")` → 记录日志并 return 0。
5. **先回填 verified_result**：`VerifiedResult(status=cast(...), verified_at=today.isoformat(), actual=str(entry.get("actual") or ""))`；`saved = await write_verified_result(judgment.model_copy(update={"verified_result": verified}))`；`saved is None` → warn，return 0（不写 verification，保持 pending，下轮重试）。
6. **再写 verification**：`await node_api.update_prediction_verification(record_id, horizon, entry)`；成功 return 1，异常 warn + return 0。

- 为什么先 POST 后 PUT：Node 状态翻转以 verification 写入为最后一步；中途失败记录仍是 pending，下一轮可重入。反过来会留下「verified 但没有 verified_result」且不再被 pending 扫描到。
- 复用 `_verify_horizon`：hit/miss/insufficient/窗口未满/无数据源全部沿用既有口径与既有测试。

### D3 统计口径隔离

`prediction_validator._report_stats` 与 `_write_validation_profiles` 的 `for rec in records` 循环首行增加：

```python
if rec.get("source_type") == "judgment":
    continue
```

原因：镜像 `horizons` 是 Node 状态机兼容字段，不是预测档位；不隔离会把 judgment 混入 legacy 命中率、settled_ratio 与画像缓存（`_record_target_str` 会读到 `horizons[].target`）。

同时检查 `services/attribution_feedback.py` 对 `list_all_predictions()` 的消费：若它按 `prediction.horizons[].target` 分组，同样加 `source_type == "judgment"` 跳过并补一条测试；若只按 `verification` entry 或 `target` 其它字段消费，则不改并在 PR 说明中记录。

### D4 反证选取

`graph/brain/nodes/debate.py` `bear_researcher`：

```python
base = next((c for c in claims if c.produced_by == "insight_research"), None)
if base is None or not evidence:
    return degraded
unused = [e for e in evidence if e.evidence_id not in set(base.evidence_ids)]
candidates = unused or evidence
risk = min(candidates, key=lambda e: (e.value, e.evidence_id))
```

- 优先未被反方主 claim 引用的证据；为空时退回全量。
- `min(value)`：回撤类证据 value 为负，是最弱环节；`evidence_id` 次键保证完全确定性。
- 无可用证据仍返回 `degraded/no_counter_evidence`。

### D5 run_id

`graph/brain/orchestrator.py`：

```python
import uuid
run_id = f"run_{as_of}_{subject_code}_{uuid.uuid4().hex[:8]}"
```

- 仅影响可追溯标识，不参与落账幂等（幂等键是 `judgment_id`）。
- e2e 断言由等值改为 `startswith(f"run_{as_of}_{subject_code}_")`。

## 5. 接口与数据变化

- HTTP：无新增、无变更。
- DB：无迁移。`source_type="judgment"` 行的 `prediction` JSONB 新增镜像键 `horizons`。
- 读回契约：读 judgment 必须经 `judgment_from_record`。
- 开关：不需要；`brain_enabled` 语义不变。

## 6. 文件清单

| 文件 | 改动 |
|------|------|
| `src/aistock_agent/services/judgment_ledger.py` | 镜像键、`judgment_from_record`、`write_verified_result`、docstring 硬约束 |
| `src/aistock_agent/services/prediction_validator.py` | judgment 分支 + `_verify_judgment_record` + 两处统计跳过 |
| `src/aistock_agent/graph/brain/nodes/debate.py` | 反证选取去顺序依赖 |
| `src/aistock_agent/graph/brain/orchestrator.py` | run_id 唯一化 |
| `tests/unit/test_judgment_ledger.py` | 镜像/往返/写回测试 |
| `tests/unit/test_prediction_validator_judgment_guard.py` | 验证闭环 6 类用例（替换现有「只跳过」断言） |
| `tests/unit/test_brain_nodes.py` | 反证乱序/空候选测试 |
| `tests/e2e/test_brain_run_api.py` | run_id 前缀断言 |
| `AGENTS.md` | brain 条目补「验证闭环 + 镜像键」口径 |
| `CHANGELOG.md` / `changelog-pending.md` | 变更记录 |

## 7. 风险与回滚

| 风险 | 处置 |
|------|------|
| judgment 混入 legacy 命中率/画像 | D3 双处跳过 + 单测（judgment-only 输入时 `hit_rate_summary` 不被调用） |
| POST 覆写 prediction 与并发写冲突 | 验证任务单实例每日运行；POST 失败不写 verification，记录保持 pending 可重试 |
| `subject` 无法解析（抽象词） | `_verify_horizon` 返回 `insufficient/no_source`，可追溯，不误判 hit |
| 契约读回被镜像键破坏 | 强制 `judgment_from_record` + 往返单测 |
| 判定口径需要调整（±k 带） | 复用 `k_band_table.k_for`，改口径只改该表，不在本包内另立阈值 |

回滚：单次提交整体回滚。数据侧新增键对旧代码无害（旧统计路径已跳过 judgment）。

## 8. 验证命令（在 `d:\aistock\aistock-agent-py`）

```bash
.\.venv\Scripts\python.exe -m pytest tests/unit/test_judgment_ledger.py tests/unit/test_prediction_validator_judgment_guard.py tests/unit/test_brain_nodes.py tests/e2e/test_brain_run_api.py -v
.\.venv\Scripts\python.exe -m pytest tests/
.\.venv\Scripts\python.exe -m ruff check src tests scripts
.\.venv\Scripts\python.exe -m mypy src
.\.venv\Scripts\python.exe scripts/eval_brain.py
```

基线：全量 `5153 passed / 5 skipped`；`mypy` 0 错误；`eval_brain` accuracy=1.0、退出码 0。

## 9. 审批

请确认本文与 `tasks.md`。批准后按任务顺序 TDD 实现；**不自动 commit**，等你说提交再走 git-workflow。
