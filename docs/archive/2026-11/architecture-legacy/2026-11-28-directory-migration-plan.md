# 目录迁移方案（services 拆散 + 六层归位）

> 日期：2026-11-28
> 状态：**✅ 已执行（services/ 已拆，六层目录已落地）**。本文保留为迁移记录，不作为待办。
> 依据：总纲 §7.10.2（六层职责边界）+ `2026-11-28-code-layering-inventory.md`（现状代码分层地图）+ `gap-inventory.md`（待讨论清单）
> 六层：1 交互 / 2 编排 / 3 工具 / 4 记忆 / 5 模型 / 6 离线调优；横切 = 跨层公共设施。

---

## 0. 目标（一句话）

把 `services/` 这 100+ 文件的大杂烩拆散，按六层归位，让目录名直接表达「这是哪一层、干什么」。

## 1. 目标目录结构

```
src/aistock_agent/
├── agents/               # 层2 编排 + 层1 交互（保留，已清晰）
│   ├── general/          #   层1：chat 链路
│   ├── supervisor/       #   层2：意图路由
│   └── workers/          #   层2：11 个 worker
├── research/             # 层2 编排：研究内核（保留）
│   └── methods/          #   方法卡（层2 选择 + 层6 评测）
├── tools/                # 层3 工具与集成（保留）
│   └── data/             #   【新增】数据访问：data_client/tavily/search_*/resolver
├── memory/               # 层4 记忆与知识（state 并入）
│   ├── state/            #   短期状态（原 state/）
│   ├── cache/            #   【新增】缓存：cache/redis_pool/report_cache/search_cache
│   └── long_term/        #   长期记忆（原 memory/ 的 checkpointer/session/preferences）
├── model/                # 层5 模型【新增】llm.py + token_usage.py
├── iterate/              # 层6 离线调优（保留）
├── verification/         # 层6【新增】research/verification + prediction_validator/stats/condition_met_judge
├── domain/               # 层2 编排【新增】业务逻辑（event/rhythm/prediction/sector/stock/insight 子域）
├── projection/           # 层1 交互【新增，可选】投影（依赖 gap-inventory 待讨论项 13 结论）
├── graph/                # 层2（保留）
├── api/                  # 层1（保留）
├── common/               # 横切【新增】schemas/trace/utils + services 横切（scheduler/key_pool/mail/archiver）
└── brain_v4/             # 冻结
```

关键变化：`services/` 消失（拆散到 data / cache / model / verification / domain / common）；`state/` 并入 `memory/`；新增 `domain/`、`verification/`、`model/`、`common/`、`tools/data/`、`memory/cache`、`memory/long_term`。

## 2. 命名判断

- **不用全改层名**（interfaces/orchestration/tuning 太抽象，且 orchestration 会塞 80+ 文件更乱）。
- 现状 7 个目录名已清晰（agents/research/tools/memory/iterate/graph/api），保留。
- 核心动作：**拆 services + 补 projection + 合并 state→memory**。

## 3. 冲突检查结果（迁移影响面，已探查）

| 冲突类型 | 规模 | 说明 |
|---|---|---|
| import 引用（services） | **src 内 373 处 + 测试 556 处 ≈ 929 处** | 拆 services 必须批量改 import，手改不可行 |
| 硬编码相对路径 | 约 10 处 | `parent.parent / "data"`、`parents[2] / "prompts"` 等，移动文件后层级变、路径断 |
| 动态 import | 5 处 | `scheduler.py` 的 `importlib.import_module(f"aistock_agent.agents.workers.{agent_name}")`、`skills/adapters.py`、`replay` 的 `__import__`——字符串拼接 import，改目录时易漏 |
| 业务横向耦合 | event 被 workers/api/iterate/services 等多处引用 | domain 拆出后有循环依赖风险，需注意依赖方向 |
| project_root() 未统一 | `utils/paths.py` 已有 `project_root()`，但各文件硬编码 `parent.parent` | 迁移时应统一改用 `project_root()` |

**结论**：拆 services 是高风险大迁移，必须脚本化 + 分阶段 + 每阶段测试 + 可回滚。硬编码路径和动态 import 是「改 import 脚本」最容易漏的两类，要单独处理。

## 4. 迁移方案（4 阶段，按耦合度从低到高）

**阶段 1 — 拆「低耦合」services 到各层（风险低，约 30 个文件）**
数据访问（data_client/tavily/search_*/resolver → `tools/data`）、缓存（cache/redis_pool/report_cache/search_cache → `memory/cache`）、模型（llm/token_usage → `model`）、验证（prediction_validator/stats/condition_met_judge → `verification`）、横切（scheduler/key_pool/mail/archiver → `common`）。
→ 完成标志：`services/` 只剩业务编排，其余归位，测试全绿。

**阶段 2 — 拆「高耦合」业务逻辑到 `domain/`（风险中，约 70 个文件）**
event_* / rhythm_* / prediction_* / sector_* / stock_* / insight_* → `domain/`，按子域建子目录（`domain/event`、`domain/rhythm`…）。处理横向依赖链和循环依赖。
→ 完成标志：`services/` 清空删除，测试全绿。

**阶段 3 — 合并 state → memory（风险低，纯移动）**
`state/` → `memory/state/`，改 import。
→ 完成标志：`memory/` 下含 state + cache + long_term，测试全绿。

**阶段 4 — 新增 projection/（风险中，需先设计）**
投影逻辑从 worker/briefing 抽到 `projection/`。**依赖 gap-inventory 待讨论项 13 结论**（投影是否独立），排在最后、先讨论再动。

## 5. 迁移纪律（每阶段通用）

1. 每阶段只动一类文件，用「移动 + 批量改 import」脚本，不手改。
2. 硬编码路径统一改用 `utils/paths.py::project_root()`，不再 `parent.parent`。
3. 动态 import 的字符串路径（`aistock_agent.services.xxx` / `aistock_agent.agents.workers.xxx`）要单独核对。
4. 每阶段跑 `pytest tests/unit -q` 确认零回归，再进下一阶段。
5. 每阶段一个 git commit，出问题单独回滚。
6. `brain_v4/` 全程不动；feature flag 逻辑不受目录移动影响。

## 6. 风险与回滚

- **最大风险**：929 处 import + 硬编码路径 + 动态 import，改漏一处就是 ImportError。缓解：脚本化 + 每阶段全量测试 + grep 残留引用。
- **循环依赖**：domain 拆出后可能暴露循环依赖，遇到时先理顺依赖方向再搬。
- **回滚**：每阶段独立 commit，出问题 `git revert` 该阶段即可，不影响其他阶段。
