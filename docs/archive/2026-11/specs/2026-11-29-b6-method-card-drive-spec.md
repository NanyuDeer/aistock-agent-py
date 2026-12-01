# B6 执行 Spec：方法卡真正驱动分析（配置驱动 + 结构化声明 + 渐进硬化）

> 日期：2026-11-29
> 状态：**框架已定稿，待分阶段另开会话执行**（每阶段另落执行 spec）
> 依据：北极星 north-star §1.2（参考套用 + 通用/特定分类）+ gap-inventory B6
> 前置：A1/A2/A3/A4 已执行；目录迁移已完成（方法卡在 `prompts/methods/`，方法代码在 `research/methods/`）

---

## 0. 最终目标（北极星原话）

> §1.2「分析权威分析师的思维框架，形成一套方法论，分成**通用分析方法**、**特定分析的方法论**……可以被我们整个系统**参考套用**各种方法论去分析；不过**该怎么界定这个方法论是什么、该怎么在系统中运作呢**？」

最终目标：把方法卡从「自然语言 prompt 文本」升级为「结构化声明（Config 层）」，建立「一份声明、两处投影（软约束→prompt / 硬约束→节点）」的机制，明确「通用 + 特定」分层，让方法卡真正「参考套用」到分析里——驱动程度可渐进、可迭代。

## 1. 现状（已探查确认）

- 现有 5 张方法卡是**随手写的占位符**（market_trace / macro_overview / fundamental_market_conflict / policy_event_transmission / red_team_verification），用户确认**可全部删去重来**。
- 接线现状：仅 `market_trace` 接入 review（注入 flag 默认关）；`macro_overview` 有静态路由但**没接注入**；另 3 张无任何 worker 使用。
- 方法卡字段与已有节点**脱节**：`debate_gate`（反证）/ `validate_trace_against_snapshot`（事实校验）/ `judgment_writer`（裁决）是写死的，不读方法卡——「YAML 说一套、代码做一套」。
- `stop_conditions` 无对应检查节点（「证据不足降级」是句空话）。
- 硬约束字段是**自然语言列表**（如 `falsification_conditions: ["出现时间顺序矛盾"]`），节点无法解析执行。
- 缺「通用」类方法卡（竞争假设/反证/停止等通用纪律散在节点里，未沉淀成卡）。

## 2. 改造方案（核心：配置驱动 + 结构化声明）

### 2.1 方法卡的正确形态 = Config 层（不是 Prompt 也不是 Code）

方法卡是**数据**，背后是**解释器**（代码）。方法卡停在硬化光谱的 **Config 层**——Prompt 与 Code 之间的中间态：

- 比 Prompt 硬：结构化，节点能解析、验证、审计；
- 比 Code 软：声明式，**改 YAML 即迭代**，不用改代码、不重新部署。

方法卡三层字段 + 分类：

| 层 | 字段 | 用途 |
|---|---|---|
| 元数据 | method_id / name / version / **method_kind(general\|specific)** / applicable_problems / inapplicable_problems | 选卡 + 分类 |
| 软约束 | research_steps / failure_cases | 渲染成自然语言注入 prompt，LLM 参考 |
| 硬约束 | evidence_requirements / falsification_conditions / stop_conditions | 结构化声明，解释器解析，节点强制检查 |

### 2.2 硬约束字段用「check 类型」结构化声明（示意，具体枚举阶段 1 定）

```yaml
falsification_conditions:
  - check: time_order          # 检查类型（解释器里有对应检查函数）
    field: primary_chain
    expect: 触发必须早于现象
stop_conditions:
  - check: evidence_sufficiency
    expect: 证据不足则降级 hypothesis/insufficient
```

### 2.3 一份声明、两处投影

```
Config 层（方法卡 YAML，结构化声明）
 ├── 软约束字段 ──渲染成自然语言──▶ Prompt 层（LLM 参考执行）
 └── 硬约束字段 ──解释器解析──▶ Graph/Code 层（节点强制检查）
```

### 2.4 迭代边界（两条硬原则）

- **参数级**（改 YAML 的值 / 顺序 / 勾选哪些 check）→ 不改代码，自动迭代；
- **逻辑级**（加新 check 类型 = 新检查方式）→ 写代码（给解释器加新检查函数）。

## 3. 关键决策（已定）

1. 5 张占位卡随便写，**删掉重来**；B6 聚焦「方法卡机制」，不聚焦具体卡内容。
2. **选 B（结构化声明）**，方法卡正确落点 = Config 层（不是自然语言 A 方案）。
3. 「打通」= 方法卡硬约束字段作为**节点配置/声明**（换卡 = 改 YAML，节点行为跟着变）。
4. 分类 = **通用 + 特定**（`method_kind` 字段）；通用卡的「提炼权威分析师框架」内容留长期探索（north-star §6），B6 阶段 1 只立 schema + 写 2 张示范卡（特定「市场追因」+ 通用「反证/证据/停止」）。
5. **自进化止于「改手册」**（方法卡闭环 = ACE 模式），不上「自动生成图」（HyEvo 前沿，且其算子库仍要人写）。

## 4. 分阶段实现（每阶段另落执行 spec，TDD）

- **阶段 1 · 定形态**：定义结构化声明 schema（元数据 + 软约束 + 硬约束 + `method_kind` + check 类型）；删 5 张占位卡；重写 2 张示范卡（特定「市场追因」+ 通用「反证/证据/停止」）。
- **阶段 2 · 补缺**：给 `stop_conditions` 补确定性检查节点（禁 LLM，纯规则校验）。
- **阶段 3 · 打通**：硬约束字段驱动 `debate_gate` / `validate` / `stop_check`，实现「换卡 = 改 YAML，节点行为跟着变」。
- **阶段 4 · 硬化机制**：把「验证有效 → 进一步下沉 Code → 回滚」做成可复用流程。

## 5. 约束 / 纪律

- feature flag（总开关 `method_card_drive_enabled`，各阶段可细化）默认关，零回归。
- 临场决策（搜索 / 回改触发）**永不框死**（北极星 §1.2「发现缺口就搜」「想着想着回头改」）。
- brain_v4 源码已删，不引用旧路径；方法卡在 `prompts/methods/`，方法代码在 `research/methods/`。
- 方法卡解释器是「稳定引擎」，check 类型是「人写的算子库」；**不在线自动加类型**。

## 6. 风险与回滚

- **删 5 张占位卡风险**：review 静态路由指向 `market_trace`，删除后须保证示范卡含对应卡（或更新路由），review 注入路径不崩。
- **结构化声明改 YAML 格式**：现有 `method_prompt.render_method_section` 读自然语言列表，须适配渲染逻辑（结构化字段 → 自然语言文本），保证 flag 关闭时逐字节零回归。
- 回滚：flag 关掉即回改造前。
