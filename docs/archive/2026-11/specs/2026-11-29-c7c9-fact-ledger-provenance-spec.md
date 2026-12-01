# C7+C9 执行 Spec：长期事实账本（FACT）+ 证据 provenance

> 日期：2026-11-29
> 状态：**已定稿，待另开会话执行**
> 依据：北极星 §2.1（留痕）+ §3.1（证据账本 append-only）+ gap-inventory C7/C9
> 前置：A2 已执行（evidence_ledger 短期账本就绪）

---

## 0. 目标

把 A2 的「短期证据账本」（`AgentState.evidence_ledger`）升级为「长期事实账本」（FACT，跨 run 持久化），并给每条事实补 provenance 三件套（来源/时间/**质量**）。对应六层原则 3「记忆分短期/长期」——短期已有，长期补齐。

## 1. 现状（已探查）

- `memory/` 只有 checkpointer / preferences / session_store（全是会话级短期）；六类记忆里 FACT/CLAIM/JUDGMENT/GOV 均 `planned`。
- A2 的 `evidence_ledger` 存于 `memory/state/schema.py`（AgentState 字段），**只在本次 run 内**；`on_demand_search.py` 注释明确：「不做跨 run 持久化——那是记忆层」。
- `SourceRecord` 已有相当丰富的 provenance：`source_id` / `provider` / `source_level`（primary/reporting/market_data 权威性）/ `occurred_at`（事实时间）/ `captured_at`（采集时间）/ `origin`。
- **缺**：质量字段；跨 run 持久化通道。

## 2. 方案

### 2.1 C9（provenance 补全）：补「质量」一个字段

来源（source_id/provider/source_level）和时间（occurred_at/captured_at）已具备，只需补 `quality`：

```python
# 质量由已有字段确定性推导，不调 LLM、不是模型自报：
#   source_level ∈ {primary, market_data} 且新鲜（captured_at 距 as_of 未超阈值）→ high
#   reporting 或轻微过期 → medium；过期超阈值 → low
quality: Literal["high", "medium", "low"] | None
```

### 2.2 C7（FACT 长期化）：evidence_ledger → 长期事实账本

新增 `FactEntry` 持久化模型 + 落库函数，把每次 run 的 evidence_ledger 条目在 run 结束时写入长期账本（复用 `common/archiver.py` 落库通道，不新造存储）：

```python
class FactEntry(BaseModel):
    fact_id: str          # 唯一标识
    source_id: str
    provider: str
    source_level: str     # 权威性（来源）
    occurred_at: datetime # 事实为真时间（时间）
    captured_at: datetime # 采集时间（时间）
    quality: str | None   # 质量（新补）
    content: str          # 内容摘要
    query: str | None     # 若来自按需搜索，记 query
```

粒度 = **一条证据**（source 或一次搜索结果）；结论不在这里（那是 JUDGMENT，另类）。

### 2.3 读路径（供跨期溯源复用）

提供 `list_facts(date)` / `list_facts_by_source(source_id)` 只读接口，供预见 agent（A3 已做的历史溯源）和未来分析复用——让「留痕」从「本次 run 可回放」升级为「跨 run 可溯源」。

## 3. 关键决策（已定）

1. **FACT 粒度** = 一条证据，不是一条溯源结论。
2. **provenance 最小集** = 来源 + 时间 + 质量（三件套）；**先不加置信度带**（需来源权威性打分，另做）。
3. **载体** = 复用 `common/archiver.py` 落库通道，不新造存储。
4. **路线** = FACT 是 A2 evidence_ledger 的「长期化」，不是另起炉灶。

## 4. 验收标准

1. 每次 review run 结束时，evidence_ledger 条目持久化进长期账本（带 quality）。
2. `quality` 由 source_level + 新鲜度确定性推导，禁 LLM。
3. `list_facts(date)` 能读历史事实，供跨期溯源复用。
4. flag 关闭零回归（持久化是附加动作，不影响主链路）。
5. 全量测试零回归。

## 5. 风险与回滚

- 存储膨胀：每条 run 都落库，需设保留期（如 N 天）或按 source 去重；阈值进 config。
- quality 推导误判：阈值进 config 可调。
- 回滚：flag 关掉即停持久化，不阻断主链路。

## 6. 不动的部分

- A2 evidence_ledger 的短期账本逻辑（仍保留，作为本次 run 内的账本）。
- SourceRecord 现有字段（只加 quality，不改删）。
- CLAIM/JUDGMENT/GOV 记忆（后续再说，本次只做 FACT）。
