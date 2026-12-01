# 验收清单

- [x] 首页卡数据源已收敛：`useBriefingCard` 只调用 `getBriefing(slot,date)`，不再出现 `getBrief` / `getReport('midday')` / `parseBriefingReport` / `parseMiddayReport`
- [x] 首页卡回退符合约定：非交易日/当日无报告向前回退最多 7 个自然日；某日异常继续向前，全部异常才落 error
- [x] 首页卡不再展示「证据不完整」「缺失来源」（信封无 `degraded` / `missing_sources`）
- [x] 首页卡标签与线索数来自信封：`highlight.tags` 优先、summary 切分兜底；`clueCount` 排除头条
- [x] 首页卡跳转携带类型，日期优先实际命中报告的 `card.date`
- [x] 播报详情页音频条复用共享 `BriefingAudioBar` 且 `:detailable="false"`；双人对话稿仍走 `getBroadcast`
- [x] `BriefingAudioBar` 默认 `detailable` 为 `true`，早点听列表页行为不变
- [x] 旧解析层四个文件及各自 spec 已删除，全仓无残留引用
- [x] `npm run type-check` 通过
- [x] `npm run test` 全绿
- [x] `npm run test:node` 基线一致（293/293/0）
- [x] 未修改后端接口与 `briefing.v1` 契约字段，未改动 `briefing/prototype.vue`
- [x] `AGENTS.md` / `src/modules/home/AGENTS.md` / `changelog-pending.md` 已同步
