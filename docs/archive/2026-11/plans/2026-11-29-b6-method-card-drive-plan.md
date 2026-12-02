# B6 执行计划：方法卡真正驱动分析（4 阶段）

> 日期：2026-11-29
> 状态：**计划就绪，按阶段顺序执行**（每阶段一个独立会话，TDD）
> 框架依据：`docs/superpowers/specs/2026-11-29-b6-method-card-drive-spec.md`

---

## 总览

B6 目标：把方法卡从「自然语言 prompt」升级为「结构化声明（Config 层）」，建立「一份声明、两处投影」机制，明确通用/特定分层，让方法卡真正「参考套用」到分析里。

**四个阶段强依赖，必须顺序执行**：

```
阶段1 定形态 → 阶段2 补缺 → 阶段3 打通 → 阶段4 硬化机制
   (schema)    (stop检查)   (驱动节点)   (下沉流程)
```

每个阶段：独立 spec + TDD + 全量回归 + 单独 commit，出问题可单独回滚。

## 阶段清单

| # | 阶段 | spec 文件 | 一句话目标 | 产出 |
|---|---|---|---|---|
| 1 | 定形态 | `2026-11-29-b6-s1-method-card-schema-spec.md` | 定义结构化声明 schema + 删占位卡 + 写 2 张示范卡 | MethodCard schema + 2 示范卡 |
| 2 | 补缺 | `2026-11-29-b6-s2-stop-condition-node-spec.md` | 实现 4 个 check 函数 + stop_check 节点 | checks.py + stop_check |
| 3 | 打通 | `2026-11-29-b6-s3-method-card-drive-node-spec.md` | 硬约束字段驱动 debate_gate/validate/stop_check | card_interpreter + 三节点读卡 |
| 4 | 硬化机制 | `2026-11-29-b6-s4-hardening-mechanism-spec.md` | 验证→下沉→回滚的可复用流程 | 硬化路径文档 + 只读工具 |

## 全局约束（每阶段通用）

1. **feature flag 默认关**（总开关 `method_card_drive_enabled`，各阶段可细化），flag 关闭零回归。
2. **临场决策（搜索/回改）永不框死**（北极星 §1.2）。
3. **TDD**：先写测试 → 最小实现 → 跑测试 → 全量回归。
4. **brain_v4 源码已删**，不引用旧路径；方法卡在 `prompts/methods/`，方法代码在 `research/methods/`。
5. **check 类型是「人写的算子库」**，不在线自动加类型。
6. 遇到问题先看 `aistock-agent-py/docs/brain-v4/north-star.md` §1.2 原话，探查代码坐实，不猜。

## 关键风险（跨阶段）

- **删 5 张占位卡**（阶段 1）：`morning→macro_overview` 路由同步删；review 静态路由保留 `market_trace`，不崩。
- **渲染适配**（阶段 1）：结构化字段渲染须与原自然语言效果等价，软约束字段不变。
- **双轨检查**（阶段 3）：声明检查与写死规则重叠需去重，写死规则保留为「兜底」。

## 建议执行顺序（每个阶段一个会话 prompt）

阶段 1 执行完并全绿后，再进阶段 2，依此类推。每阶段完成后在 `gap-inventory.md` 标注进度。
