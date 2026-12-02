# 今日风口榜重设计 Checklist

## A. 设计确认（用户）

- [x] 今日榜点板块进入与波段 / 长线**完全一样**的详情页（复用 `sector-detail.vue`）
- [x] 榜单参考另两档，前端只显示前 8
- [x] 榜单 3 列：今日涨幅 / 成交额 / 领涨股涨幅，**并写出领涨股名称**
- [x] 删除今日榜单独那一行龙头股（仅今日榜无该行）
- [x] 泡泡大小线性 20→50px（按前 8 最大成交额归一）
- [x] 泡泡颜色 9 红 + 9 绿 + 1 灰 = 19 档，每 1% 一档
- [x] 泡泡点击进入详情
- [ ] 待确认：本次只改 App 端，Web 端（`aistock-frontend`）是否同步
- [x] 待确认：spec 与 tasks 是否批准进入实现（用户已批准）

## B. 后端实现检查

- [x] `resolveLeadingStock` 返回 `{ code, name, change_pct }`，缺失为 `null`
- [x] 今日榜缓存 key 升到 `wind_leaders_today_v2`（读写 warm 三处一致）
- [x] `getBoardConstituents` 已导出且实现未改
- [x] `readTodaySnapshot()` 被列表与详情共用
- [x] `getTodayHotSpotDetail` 支持 code 优先、name 兜底、未命中 `null`
- [x] 成分股失败被吞掉，接口仍 200
- [x] 详情结果缓存 `wind_leaders_today_detail_v1:{date}:{code}`，TTL 300s
- [x] 控制器：缺 code/name → 400，未命中 → 404，异常 → 500
- [x] 路由 `GET /api/cn/wind-leaders/today/detail` 已注册
- [x] 未写入 `board_rotation_daily`

## C. 前端实现检查

- [x] `TodayHotSpotStock` 增加 `change_pct?`；新增 `TodayHotSpotDetail` 与 `getTodayHotSpotDetail`
- [x] 今日榜单与泡泡共用 `todayVisibleBoards`（前 8）
- [x] 泡泡半径为线性映射，最大 50 / 最小 20
- [x] 泡泡颜色：0 / null 灰，涨红 9 档，跌绿 9 档，8–9% 第 9 档、≥9% 封顶
- [x] 今日泡泡半径 < 30px 时只显示名称（两行截断）
- [x] 今日榜卡片 3 列，第三列 label「领涨股涨幅」、subtitle 为领涨股名称
- [x] 今日卡片已无 `leader-mini-row`
- [x] 榜单卡片与泡泡点击都跳 `sector-detail?code=&name=&source=today`
- [x] 波段 / 长线档 diff 为零（除共用的泡泡样式）
- [x] `sector-detail` 今日分支统计为今日涨幅 / 成交额 / 领涨股涨幅
- [x] 今日来源不再出现 `+0.00%` 假均涨幅
- [x] AI 分析 / 个股列表 / K 线在无数据时不渲染、不阻塞

## D. 验证证据

- [x] `aistock-app-api`: `npx tsc --noEmit` 通过（EXITCODE=0）
- [x] `aistock-app-api`: `node --import tsx --test src/modules/monitor/__tests__/windLeaderTodayDetail.spec.ts src/modules/monitor/__tests__/windLeaderTodayHotSpots.spec.ts` 全绿（14 passed / 0 failed）
- [x] `aistock-app-frontend`: `npx vue-tsc --noEmit` 通过（EXITCODE=0）
- [x] `aistock-app-frontend`: `npx vitest run src/modules/market/utils/windLeaderBubble.spec.ts` 全绿（6 passed）
- [ ] H5 手测 5 项（榜单 8 个 / 名称可见 / 卡片与泡泡可进详情 / 统计无假值 / 另两档无变化）——**未执行**：本地后端/DB 不可用
- [ ] 真实快照验证 mrpm `board_code` 可用于成分股与 K 线；不可用则确认降级表现——**待线上验证**：本地无真实今日快照

## E. 文档与记录

- [x] `src/modules/market/AGENTS.md` 已更新
- [x] `aistock-app-frontend/changelog-pending.md` 已追加
- [x] `aistock-app-api/changelog-pending.md` 已追加
