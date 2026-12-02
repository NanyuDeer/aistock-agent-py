# 验收清单 — 风口体系改造 & 个股情报按股票筛选

> 对应 [spec.md](./spec.md) 第 9 节验收标准。每项须有可复现证据（命令输出 / 接口响应 / 代码位置）后才能勾选。

## 后端（aistock-app-api）

- [x] `RotationBoardStore.getTodayBoardRanking(limit)` 存在，盘中以同花顺 mrpm 当日榜为唯一当日源，且不写 `board_rotation_daily`（`RotationBoardStore.ts` L822-846 只读；实测 mrpm 最新交易日 2026-11-12）
- [x] 非交易日或 mrpm 日期非今日时回退 `queryRotationDaily(1)`，返回 `is_live=false` 且 `source='board_rotation_daily'`（单测 `RotationBoardStore.today.spec.ts` 9/9）
- [x] `fetchBoardRealtime` 返回值含 `date` 与 `source`，today.js 日期不等于当前交易日时不再冒充今日涨跌幅（`buildBoardRealtime` 单测覆盖 stale / last.js 缺失 / 跨周末）
- [x] `WindLeaderService.getAnalysis()` 仅在实时日期匹配时覆盖 `today_change`，并输出 `today_change_source` / `today_change_date`；不可用时为 null（`WindLeaderService.ts` L620-672；`npx tsc --noEmit` 通过）
- [x] `GET /api/cn/wind-leaders/today?limit=N` 返回契约字段（`trading_date/is_live/update_time/source/boards[]`），单板块失败不阻塞整体（路由 `index.ts` L336；controller `windLeaderController.ts` L48-69；`attachLeadingStocks` 单测 6/6）
- [x] 每小时 cron 已注册（`Asia/Shanghai`），仅交易时段执行、午休跳过、单飞防重叠、异常重试 1 次并输出 `[TodayHot]` 日志（`index.ts` L972-1001）
- [x] `extractLeadingStock` 龙头候选必须属于板块成分，排序为「涨停 → 连板 → 当日涨幅 → 成交额 → 流通市值」（`rankLeadingStockCandidates` 单测 9/9）
- [x] 龙头股输出含 `match_source`，`leading_stock` / `leading_change` legacy 字段保持兼容（`WindLeaderAnalyzerService.ts` L3303、L4168-4170）
- [x] `getEventsByUserFavorites` 支持 `stock_code`，COUNT 与 LIST 共用筛选条件（`service.ts` L218-258；`controller.ts` L138/L145）
- [x] `npx tsc --noEmit` 通过（exit 0）
- [x] 后端测试通过：monitor 目录 114/114、新增 3 个 spec 全部通过；全量 1284 个用例中仅 3 个既有 `fear-greed` 用例失败（未触碰该模块，属交易日历未加载的环境性失败）

## 前端（aistock-app-frontend）

- [x] 风口页 Tab 为「今日风口榜 / 波段风口榜 / 长线风口榜」，默认今日（`leaders.vue` L263-265）
- [x] 风口页无「短线风口」用户可见文案残留，排序说明与「近 10 日涨幅榜上榜次数」口径一致（`leaders.vue` grep 无命中）
- [x] 今日档展示泡泡图（大小 = 当日成交额）与排行卡片（名次/板块/龙头/涨跌幅/成交额/更新时间）（`leaders.vue` L39-146、L389-421）
- [x] `is_live=false` 显示「非交易日，展示最近交易日榜单」提示（`leaders.vue` L39-48）
- [x] `today_change` 为 null 时显示 `--` 且不上色（`leaders.vue` L658-666、`:highlight` 绑定）
- [x] 个股情报页可按股票筛选：漏斗筛选条 + 就地下拉菜单，「全部股票」+ 自选股（名称/代码/勾选）（`event-catcher.vue` L9-37、L150-241）
- [x] 选择股票后列表仅含该股资讯、分页重置、切换周期保留筛选、选择持久化、未登录隐藏（`event-catcher.vue` L253-307；`storage.ts` L68-69；`stock.ts` L592-598）
- [x] `npx vue-tsc --noEmit` 通过（exit 0）
- [x] Web 首页 `WindLeaderPanel.vue` 对 `today_change=null` 兼容（显示 `--`、泡泡按 0），`vue-cli-service lint` 通过

## 文档与记录

- [x] `aistock-app-api/src/modules/monitor/AGENTS.md` 已补充今日风口接口、盘中不落库、龙头股成分校验规则
- [x] `aistock-app-frontend/src/modules/market/AGENTS.md` 已更新风口 Tab 文案与个股情报筛选说明
- [x] project_memory 已追加「今日风口盘中不落库」「龙头股成分校验与领涨排序」硬约束
- [x] 两仓库 `changelog-pending.md` 已追加修改记录
- [x] spec.md / tasks.md 中 `RotationBoardStore` 路径已修正为 `src/modules/monitor/`

## 环境限制未验证（需部署/真机环境执行）

- [ ] 起服务后 `curl /api/cn/wind-leaders/today?limit=10` 的 HTTP 契约与真实响应（本机无可用 DB/Redis，且执行时为 00:15 非交易时段）
- [ ] 近 30 交易日 `board_rotation_daily.pct_change=0` 占比 SQL（本机 DB 连接超时）
- [ ] 登录账号个股情报筛选的真实接口 total / 分页（需后端 DB 与登录态）
- [ ] 真机/模拟器：三档切换、今日泡泡图布局、板块详情跳转、下拉筛选层叠与持久化
