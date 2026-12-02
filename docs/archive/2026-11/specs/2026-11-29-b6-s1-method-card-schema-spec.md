# B6 阶段 1 Spec：方法卡结构化声明 Schema（定形态）

> 日期：2026-11-29
> 状态：**已定稿，待另开会话执行**
> 依据：`2026-11-29-b6-method-card-drive-spec.md`（框架总纲）阶段 1
> 前置：A1/A2/A3/A4 已执行；目录迁移已完成

---

## 0. 目标

把方法卡从「自然语言 prompt 文本」升级为「结构化声明（Config 层）」：定义 MethodCard schema + 第一批 check 类型，删掉 5 张占位卡，重写 2 张示范卡（特定「市场追因」+ 通用「反证/证据/停止」），并让现有注入渲染逻辑适配结构化字段（flag 关闭零回归）。

## 1. 现状（已探查）

- 5 张占位卡在 `prompts/methods/*.yaml`，字段是自然语言列表（如 `falsification_conditions: ["出现时间顺序矛盾"]`）。
- 无 MethodCard Pydantic 模型，`load_method_card` 直接读 dict；`method_prompt.render_method_section` 按 `_FIELD_TITLES` 渲染自然语言字段。
- 静态路由 `_STATIC_ROUTES = {"review": "market_trace", "morning": "macro_overview"}`（`method_selector.py`）。
- review 注入 `_with_method_section` 只调 `method_section_for("review")`；morning 未接注入。

## 2. 方案

### 2.1 定义 schema（新增 `research/methods/card_schema.py`）

```python
class CheckDecl(BaseModel):
    check: str                 # 检查类型（check 函数名，见阶段 2）
    field: str | None = None   # 检查字段（如 primary_chain / candidates）
    expect: str = ""           # 期望（自然语言，渲染 prompt 用 + 审计）

class MethodCard(BaseModel):
    method_id: str
    name: str
    version: str
    method_kind: Literal["general", "specific"]   # 通用 / 特定
    applicable_problems: list[str] = []
    inapplicable_problems: list[str] = []
    research_steps: list[str] = []                 # 软约束
    failure_cases: list[str] = []                  # 软约束
    evidence_requirements: list[CheckDecl] = []    # 硬约束
    falsification_conditions: list[CheckDecl] = [] # 硬约束
    stop_conditions: list[CheckDecl] = []          # 硬约束
    output_structure: list[str] = []
    eval_cases: list[str] = []
```

### 2.2 第一批 check 类型（4 个，阶段 2 才实现函数）

| check 类型 | 语义 | 属于哪类硬约束 |
|---|---|---|
| `evidence_traceable` | 每条假设至少 1 条可追溯证据（id 在快照/检索表内） | evidence_requirements |
| `time_order` | 触发必须早于现象 | falsification_conditions / evidence_requirements |
| `evidence_weight` | 反证不强于支持证据 | falsification_conditions |
| `evidence_sufficiency` | 证据不足则降级 hypothesis/insufficient | stop_conditions |

### 2.3 重写 2 张示范卡（删 5 张占位卡）

- 保留 `market_trace.yaml`（method_kind: specific，硬约束用 CheckDecl 结构化）；
- 新增 `general_verification.yaml`（method_kind: general，通用「反证/证据/停止」纪律，从 `debate_gate`/`validate` 现有逻辑提炼一版）；
- 删 `macro_overview.yaml` / `fundamental_market_conflict.yaml` / `policy_event_transmission.yaml` / `red_team_verification.yaml`。

### 2.4 适配渲染 + 路由

- `method_prompt.render_method_section`：结构化 CheckDecl → 自然语言文本（`expect` + `check` 名），软约束字段照旧；flag 关闭时 `method_section_for` 返回空串、逐字节零回归。
- `load_method_card` 改用 MethodCard 模型解析（解析失败返回 None 降级）。
- `_STATIC_ROUTES` 删 `morning: macro_overview`，保留 `review: market_trace`（morning 注入本就没接，删卡后不崩）。

## 3. 关键决策（已定）

1. schema 用 Pydantic，`method_kind` 分 general/specific（锚定原话 §1.2）。
2. 示范卡写 2 张（特定 + 通用），通用卡内容只是「从现有节点提炼一版」，**不是**长期探索的「权威分析师框架」。
3. check 类型先立 4 个，只声明不实现（实现留阶段 2）。

## 4. 验收标准

1. `MethodCard.model_validate` 能解析 2 张示范卡，非法卡报错。
2. 2 张示范卡用结构化 CheckDecl 声明硬约束，`method_kind` 正确。
3. flag 关闭时 review 注入逐字节零回归（`_with_method_section(REVIEW_PROMPT) == REVIEW_PROMPT`）。
4. 删卡后 review 静态路由仍工作、morning 不崩（select_method 返回空串降级）。
5. 全量测试零回归。

## 5. 风险与回滚

- 删 4 张卡风险：`morning→macro_overview` 路由同步删除；`error_retrieval.list_method_ids` 遍历卡目录，删卡后自动只剩 2 张，无需改。
- 渲染适配风险：结构化字段渲染文本须与原自然语言效果等价（软约束字段不变）。
- 回滚：git 回退即可（本阶段只改 YAML + schema + 渲染，flag 逻辑不动）。

## 6. 不动的部分

- `debate_gate` / `validate` / `judgment_writer` 节点逻辑（阶段 3 才打通）。
- check 类型的检查函数实现（阶段 2）。
- 北极星临场决策（搜索/回改）留在 ReAct。
