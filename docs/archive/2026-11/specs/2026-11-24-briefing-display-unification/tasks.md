# 实施任务清单

> 依赖：同目录 `spec.md`（待用户批准后开始）。
> 顺序执行；每个任务先补测试再实现；每完成一项在 `changelog-pending.md` 追加记录。

## [x] T1 测试先行：新增投影与回退单测

- 新增 `src/shared/utils/briefingCard.spec.ts`，覆盖：
  - `toBriefingCardModel`：highlight 标签、summary 切分、降级文案不产标签、`clueCount` 排除头条、空 sections。
  - `fetchBriefingWithFallback`：首日空/前一日命中、全部空、异常后命中、全部异常、`maxDays` 边界。
- 更新 `src/shared/utils/useBriefingCard.spec.ts`：保留时段测试，替换旧解析断言。
- 更新 `src/modules/home/components/MorningContent.spec.ts`：替换 degraded / missing_sources / 归因降级三组断言。
- 新增 `src/pages-sub-app/briefing-detail/index.spec.ts`：断言复用 `BriefingAudioBar` 且 `:detailable="false"`。
- 验证：`npm run test:node` 预期红（实现尚未开始）。

## [x] T2 实现 `src/shared/utils/briefingCard.ts`

- 按 spec 5.1 定义 `BriefingCardModel`、`BriefingFetcher`、`BriefingFallbackOutcome`。
- 实现 `toBriefingCardModel` 与 `fetchBriefingWithFallback`。
- 复用 `shanghaiDateString` / `addCalendarDays` 时注意纯函数模块不引入 Vue。
- 验证：`npm run test:node` 中 T1 的 `briefingCard.spec.ts` 转绿。

## [x] T3 改造 `src/shared/utils/useBriefingCard.ts`

- 按 spec 5.2 替换状态结构与 `fetchData`。
- 删除旧解析导入与 `report` / `middayReport` / `summary`。
- 增加 `loadSeq` 与 `SLOT_BY_HOME_TYPE`。
- 验证：`npm run test:node` 的 `useBriefingCard.spec.ts` 转绿；`npx tsc --noEmit` 暂不要求（页面尚未改）。

## [x] T4 改造 `src/modules/home/components/MorningContent.vue`

- 按 spec 5.3 调整解构、模板分支、`goBriefing` 日期与样式。
- 删除 `isDowngradedAttribution` / `marketAnomalyText` / `summaryTags` / `briefingClueCount`。
- 验证：`npm run test:node` 的 `MorningContent.spec.ts` 通过。

## [x] T5 扩展 `BriefingAudioBar` 并改造详情页

- `src/pages-sub-app/briefing/components/BriefingAudioBar.vue`：新增 `detailable`（默认 `true`），控制「›」与根节点点击行为。
- `src/pages-sub-app/briefing-detail/index.vue`：替换内联音频条，删除重复样式与无用导入。
- 验证：`npm run test:node` 的 `briefing-detail/index.spec.ts` 通过。

## [x] T6 清理旧解析

- `BriefingSectionList.vue` 内联 `detectSentiment`。
- 删除：
  - `src/shared/utils/briefingAdapter.ts` + `briefingAdapter.spec.ts`
  - `src/shared/utils/briefingReport.ts` + `briefingReport.spec.ts`
  - `src/shared/utils/middayReport.ts` + `middayReport.spec.ts`
  - `src/shared/utils/reportCard.ts` + `reportCard.spec.ts`
- 删除前全仓检索引用；若发现未列出的引用，停止并回报。
- 验证：`npm run type-check`、`npm run test`、`npm run test:node` 全绿。

## [x] T7 全量验证与文档

- 运行：
  ```bash
  cd d:\aistock\aistock-app-frontend
  npm run type-check
  npm run test
  npm run test:node
  ```
- 检查 `AGENTS.md` 中 briefing 数据链路描述并按需更新。
- 追加 `changelog-pending.md`。
- 输出改动文件清单、测试结果、未做运行时验证的原因（如服务不可用）。

## [ ] T8 用户验收

- 汇总：首页卡数据源、详情页音频条、删除的旧文件。
- 用 AskUserQuestion 询问「满足需求 / 需要改进 / 问题未解决」。
- 验收通过后按 `git-workflow.md` 处理提交。
