# P3 执行 Spec：协作层（分档位）

> 日期：2026-11-28
> 状态：已完成（2026-11-28 落地 + 测试通过；协作分档位 0/1/2/3）
> 总纲文档：`docs/superpowers/specs/2026-11-28-research-kernel-architecture-design.md`（第 7.14/7.9 节 P3）
> 前置：P0（review debate_gate/judgment_writer）+ P1（方法库）+ P2（event C→C+、iterate 错误标签）

---

## 0. 关键背景（为什么是"分档位"）

北极星 §2.2/§2.3 隐含了分级：**轻量功能不讨论、深度功能单人+反证、复杂场景才协作**。所以协作不是"有/没有"，而是"分档位"——按"冲突程度 + 影响度 + 深度需求"确定性路由升档。

V4 的四种协作模式（SOLO_DEEP → LEAD_WITH_CONSULTANTS → ANALYST_COUNCIL → MANDATORY_RED_TEAM）的**分档思想是对的**，但 V4"默认跑议会"是 TradingAgents 影子。aistock 应**默认低档、高冲突才升档**。

---

## 1. 目标

协作分 4 档，确定性路由按"冲突程度 + 影响度 + 深度需求"升档：

| 档位 | 名称 | 触发 | 场景 |
|---|---|---|---|
| 0 | 不协作 | 轻量功能 | chat 科普/提醒/播报/盘中异动，秒级，只走 evidence→判断→投影 |
| 1 | 单人深研 + 反证 | 深度功能默认 | 复盘/早报/事件，单人 + debate_gate + judgment_writer（P0 已做） |
| 2 | 轻量协作 | 竞争假设接近（confidence 差 < 阈值） | spawn 1-2 并行 analyst 独立判断 → 单写者收敛 |
| 3 | 红队/深度协作 | 高影响/高置信/准备发布 | 红队挑战击穿条件 + 替代解释 |

---

## 2. 现有代码（已探查）

- `brain_v4/analysts/kernel.py`：`run_analyst`（895 行）——真 LLM 分析师内核，产出 `AnalystResult`，可复用为档位 2/3 的并行 analyst 执行器。
- `research/debate_gate.py`（P0 已建）：单次反证（档位 1 的反证环节）。
- `research/judgment_writer.py`（P0 已建）：单写者裁决（所有档位的收敛出口）。

---

## 3. 改动清单

### 改动 1：迁移通用分析师内核

把 `brain_v4/analysts/kernel.py` import 到 `research/analyst_kernel.py`（只 import 不复制；`run_analyst` 是档位 2/3 的并行 analyst 执行器）。

### 改动 2：档位路由（确定性）

新增 `research/collaboration/router.py`，确定性路由（不用 LLM）：

```python
def route_collaboration(profile, *, conflict_score, impact, depth) -> int:
    # 0 不协作：轻量 profile（chat/alert/hot_burst/broadcast/rhythm）
    # 1 单人+反证：深度 profile 默认
    # 2 轻量协作：主假设 vs 竞争假设 confidence 差 < 阈值
    # 3 红队：高影响（impact high）+ 高置信（confidence=high）+ 准备发布
```

### 改动 3：档位 2 轻量协作

在 review 的 `_enhance_trace_v4` 里，debate_gate 之后：confidence 差 < 阈值 → spawn 1-2 并行 analyst 独立判断 → judgment_writer 单写收敛。

feature flag：`review_collaboration_enabled`（默认 false）。

### 改动 4：档位 3 红队（可 P3 末尾或 P4 补）

高影响/高置信场景 → 红队挑战（找击穿条件 + 替代解释）。复用 V4 red_team 席位思想，但轻量（不搞案卷制）。

### 改动 5：知识缺口检测一般化

A 类 worker（stock/sector/broadcast/wind_leader 等）prompt 加"识别知识缺口 → 主动搜索"要求（P1 只做了 morning）。

---

## 4. 不动的部分

- P0-P2 已完成的 review/morning/event/iterate 改动
- brain_v4 文件夹（冻结，只 import）
- supervisor 路由、双层输出 schema、scheduler 时间窗
- 轻量 profile（hot_burst/alert/broadcast/rhythm_master）——档位恒 0，永不上协作

---

## 5. 验证方式

1. 档位 0/1：轻量功能不协作、深度功能单人+反证，等价 P0，零回归
2. 档位 2：confidence 差 < 阈值 → spawn 1-2 并行 analyst + 单写收敛
3. 档位 3：高影响场景 → 红队挑战出现
4. 路由确定性：同输入同档位（可回放）

---

## 6. 文件清单

| 文件 | 改动类型 | 说明 |
|------|---------|------|
| `src/aistock_agent/research/analyst_kernel.py` | 新增（import） | 迁移 run_analyst |
| `src/aistock_agent/research/collaboration/router.py` | 新增 | 档位路由 |
| `src/aistock_agent/research/collaboration/__init__.py` | 新增 | 包 |
| `src/aistock_agent/agents/workers/review.py` | 修改 | debate_gate 后接档位路由 |
| `src/aistock_agent/config.py` | 修改 | 加 review_collaboration_enabled + confidence 差阈值 |
| 对应 tests | 新增 | 档位路由 + 单写收敛测试 |

---

## 7. 风险与回滚

- 档位 2/3 成本/延迟 → 确定性路由 + 席位预算（复用 V4 P22 seat-budget-floor 经验）
- 依赖 brain_v4 contracts → 先迁 contracts 到 research/contracts/ 再迁 kernel
- 回滚：feature flag 关掉即回档位 1（单人 + 反证）
