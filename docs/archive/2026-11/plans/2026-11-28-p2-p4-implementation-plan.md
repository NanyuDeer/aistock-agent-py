# P2-P4 落地实施计划

> 日期：2026-11-28
> 依据：北极星原话（north-star §1）+ 总纲（§7.9/§7.14）+ P2/P3/P4 执行 spec
> 执行方式：superpowers 子代理（TDD：先写测试 → 实现 → 跑测试）

## 分派（3 个子代理，并行）

| 子代理 | 任务 | 文件边界（不越界） |
|---|---|---|
| P2 | event C→C+、iterate 错误标签、attribution_feedback 打通、prediction 改预见 agent | event.py / iterate/evaluator.py / attribution_feedback.py / method_selector.py / prediction_service.py / prompts/workers/prediction.py / **research/verification/**（新建） |
| P3 | 协作层分档位（analyst_kernel 迁移 + 路由 + 条件触发 + 知识缺口） | **research/analyst_kernel.py** / **research/collaboration/**（新建）/ review.py / config.py |
| P4 | 验证学习闭环 + brain_v4 迁移（contracts/controller） | **research/methods/evaluator.py** / **research/contracts/** / **research/controller/**（新建，只 import brain_v4） |

## 共同纪律（每个子代理必须遵守）

1. **北极星原话为准**（north-star §1），遇到不确定回看 north-star + 总纲，不许猜。
2. **TDD**：先写失败测试（红）→ 最小实现（绿）→ 跑 `tests/`。
3. **brain_v4 冻结**：只 import 不复制不修改；需改 brain_v4 才能用 → 停下报告。
4. **feature flag**：新链路默认 false，旧链路零回归。
5. 测试命令：`.venv/Scripts/python.exe -m pytest <测试文件> -q`（工作目录 aistock-agent-py）。
6. 每次修改记录：目标行为 → 现状证据 → 改动 → 验证输出。

---

## 五个待定口径的最终裁决（2026-11-28 讨论定案，详见总纲 §7.15）

| # | 口径 | 裁决 | 落地动作 |
|---|---|---|---|
| 1 | overconfidence 置信度来源 | ✅ 用 **agent 自报置信度**（不用 GT 侧置信度代理） | `research/verification/error_tags.py` 置信度入参改为 agent 自报 |
| 2 | 预见 agent 搜索触发 | ✅ **重大事件才搜**（加事件冲击量级门槛） | `prediction_service._run_foresight_agent` 搜索触发加量级门槛 |
| 3 | 候选数值置信度 | ✅ **暂不加**，留到置信校准阶段 | 不动（`_ERROR_TAG_CHANGE_HINTS` 不扩 confidence 数值） |
| 4 | 方法卡 A/B 回放接线 | ✅ **下一轮增量** | `promote_after_ab` 已就绪，暂不接 replay |
| 5 | 错误分类 | ✅ **固定枚举 → 方向轴 + 自由诊断 + RAG 双路检索**（依据 AdaMAST + RAG metadata filtering） | 新增 `research/verification/error_retrieval.py` 双路召回；`_ERROR_TAG_CHANGE_HINTS` 死表改检索 |
| 6 | 验证能力归属 | ✅ **门（结果验证）/ 审查者（过程验证）分离，轻量剥离**（依据 Anthropic Harness / ICLR 2024） | `evaluate_verification` 抽到 `research/verification/`；`evaluate_attribution` 留 iterate + 上下文隔离 |

> 口径 5/6 的完整论证与权威来源见总纲 §7.15.4。落地顺序：先 C（口径 1-4 写入计划）→ 再 A（口径 5 RAG 检索式错误反思）→ B（口径 6 剥离）→ 回归测试。
