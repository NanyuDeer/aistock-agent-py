# app-api 未接线处理方案

> 调研范围：`d:\aistock\aistock-app-api`（Node/TypeScript），交叉核实 `aistock-agent-py`、`aistock-frontend`、`aistock-app-frontend`、`aistock-api`。
> 纪律：只读调研 + 本文件；未改动任何生产代码。每条结论带 `文件:行号`，无法验证的标「未核实」。

## 结论先行

**整个 `src/modules/brain-v4/` 建议整体删除（6 项全为 A 类）**：V4 已在 2026-11-27/28 从 Python 侧整体废弃并物理删除，新架构用本地 JSON（`common/run_archive.py`）替代 V4 影子归档，Node 侧这 6 项没有任何生产消费方、快照取数也从未接线；唯一需要人工决策的是**数据库里可能残留的 3 张表要不要 DROP**，代码删除可独立先做。

## 汇总

| 分类 | 数量 |
|---|---|
| A 应删除 | 6 |
| B 应接线 | 0 |
| C 设计预留 | 0 |

> 说明：不存在「接线后有价值」的项——接线需要有 Python 生产调用方，而 Python 侧已不存在 V4 运行链，接任何一端都只是给死代码通电。

## 核实结果

### Python 侧是否还调用 brain-v4

**不调用。** `aistock-agent-py/src` 全目录 grep `brain-v4|brain_v4` 共 19 处命中，**全部是 docstring / 注释 / 异常消息**，无 import、无 HTTP 调用：

| 证据 | 内容摘要 |
|---|---|
| `aistock-agent-py/AGENTS.md:584-586` | 「状态（2026-11-28）：`brain_v4/` 与 `brain_v4_evals/` 已整体删除（总纲决定不重建 V4）」 |
| `aistock-agent-py/AGENTS.md:203` | 「`services/`、`state/`、`brain_v4/` 已于 2026-11-27 迁移删除」 |
| `aistock-agent-py/src/aistock_agent/research/profiles.py:171` | 仅剩 `raise KeyError(f"unknown brain_v4 profile: …")` 文案 |
| `aistock-agent-py/src/aistock_agent/verification/__init__.py:6` | 「从 brain_v4/verification 实体化（brain_v4 后续删除）」 |
| `aistock-agent-py/src/aistock_agent/tools/data/data_client.py`（全文） | Python 唯一 Node 数据客户端的 `/internal/*` 调用清单中**无任何 brain-v4 路径** |

**替代实现（关键证据）**：新架构的 run 归档改成本地 JSON 文件，明确不落库：

- `aistock-agent-py/src/aistock_agent/common/run_archive.py:3-4` —「把一次运行的影子/正式产物落为可审计 JSON……**不写数据库、不参与线上读取**」
- `run_archive.py:26` — 默认根 `docs/agent-outputs/runs`，路径 `<date>/<profile>/<run_id>.json`

即：V4 影子 run / 对比 的职责已由本地文件承担，`brain_v4_runs` / `brain_v4_comparisons` 在架构上被取代。
（附注：本地 `docs/agent-outputs/runs` 目录当前不存在，说明该影子链也尚无本地产出；线上是否有产出「未核实」。）

### 前端是否调用

**不调用。** 两个前端 grep `brain-v4|brain_v4`：

- `aistock-frontend/src` → 0 匹配
- `aistock-app-frontend/src` → 0 匹配
- 旧后端 `aistock-api/src`（.ts/.js 全递归）→ 0 匹配

另外全仓 `*.sh / *.yml / *.yaml / *.json / *.conf / *.service` 扫描：无任何部署脚本、cron、Caddy/PM2 配置调用 `/internal/brain-v4/*`；命中的只有架构清单产出物与历史文档（`aistock-agent-py/docs/架构清单/_render.json:13408-13436` 等）。

### 表中是否有历史数据

**未核实。** 本地核对结果：

- `127.0.0.1:5432` 不通，环境无 `psql`，`backups/` 下无 SQL dump（仅 `*.tar.gz` / `*.bundle` git 备份）
- `aistock-app-api/.env.production` 只有键名 `DATABASE_URL`（未读取值），无本地可连库

代码路径推演（可作决策参考，不等于事实）：

- `brain_v4_runs` 的唯一写入者是 `POST /internal/brain-v4/archive` → `BrainV4ArchiveService.archiveRun`（`BrainV4ArchiveService.ts:144-197`），该端点零调用方
- `brain_v4_comparisons` 的唯一写入者是同端点 → `archiveComparison`（`BrainV4ArchiveService.ts:285-340`）
- 因此**除非有人手工执行过 SQL**，两张表应为空。是否建过表同样「未核实」（037 迁移靠人工 psql，本仓无启动自动执行器：`.superpowers/sdd/task-1-brief.md:113`「本仓 migrations 无启动自动执行器」）

上线核查 SQL（只读，建议在服务器执行）：

```sql
-- 1) V4 影子表是否存在 / 是否有数据
SELECT 'brain_v4_runs' AS t, to_regclass('public.brain_v4_runs') IS NOT NULL AS exists,
       (SELECT count(*) FROM brain_v4_runs) AS rows_total WHERE to_regclass('public.brain_v4_runs') IS NOT NULL
UNION ALL
SELECT 'brain_v4_comparisons', to_regclass('public.brain_v4_comparisons') IS NOT NULL,
       (SELECT count(*) FROM brain_v4_comparisons) WHERE to_regclass('public.brain_v4_comparisons') IS NOT NULL;

-- 2) 旧 brain_run_archives 是否存在 / 是否有数据（注意单独执行，表可能不存在）
SELECT to_regclass('public.brain_run_archives') AS exists;
SELECT count(*) FROM brain_run_archives;  -- 若上一步为 NULL 会报错，属预期
```

## 逐项分析

### 1. registerSnapshotFetcher（A 应删除）

- 定义：`src/modules/brain-v4/snapshotController.ts:36`；注册表 `:33`；兜底抛错 `:40-46`（`no production fetcher registered for tool`）；handler 映射 502 `:110`
- 全仓零调用：`registerSnapshotFetcher` 仅出现在定义处 + 模块 `AGENTS.md:18`；`productionFetchers` 恒为空
- 结果：即使有人调 `POST /internal/brain-v4/snapshots`，任何 `tool` 都会 502——**生产取数从未接线**
- `aistock-agent-py/CHANGELOG.md:49` 已记录该结论：「`registerSnapshotFetcher` 零调用（app-api 快照录制生产取数未接线，POST /snapshots 走 502）」
- 处置：随模块删除，不值得为已废弃的 V4 快照逐 tool 实现 fetcher

### 2. POST /internal/brain-v4/archive（A 应删除）

- 定义：`src/modules/brain-v4/internalRouter.ts:110`；挂载 `src/index.ts:116, 692`
- 调用方：app-api `src` 内 0、agent-py `src` 内 0（除测试与文档）
- 唯一副作用是写影子表；无写入者 → 影子表无生产来源
- 处置：删除路由 + 删除 `BrainV4ArchiveService`（`archiveRun` / `archiveComparison` 只剩测试用）

### 3. POST /internal/brain-v4/snapshots（A 应删除）

- 定义：`src/core/routes/internal.ts:3673`（GET 回放 `:3679`，import `:55`）
- 调用方：0；且因第 1 项，逻辑上必 502
- 处置：删除 `internal.ts:55` 的 import 与 `:3667-3679` 整段路由注释块（`json()` 中间件在 `:2165/:2225/:2867/:3559` 仍在用，可保留 import）

### 4. GET /internal/brain-v4/briefings（A 应删除）

- 定义：`src/modules/brain-v4/internalRouter.ts:125`；服务 `BrainV4ArchiveService.getBriefing`（`:215-247`）
- 唯一消费者是模块测试（`__tests__/internalRouter.spec.ts:435-499`）
- 公开简报出口走的是另一条链：`/api/agent/briefing/:slot/:date`（`aistock-app-api/AGENTS.md` §7.3）读 `agent_analysis_reports`，不读 `brain_v4_runs`（`docs/架构清单/_render.json:14042`）
- 处置：删除

### 5. GET /runs、/runs/:v4RunId、/comparisons/:comparisonId（A 应删除）

- 定义：`internalRouter.ts:148 / 161 / 179`；服务 `listRuns`（`:250`）、`getRun`（`:200`）、`getComparison`（`:273`）
- 仅测试覆盖；无生产读链（`_render.json:14015-14018`）
- 台账/对比的现行替代是 Python 本地 `run_archive.py` 的 JSON + 影子评测台
- 处置：删除

### 6. brain_run_archives 表（A 应删除；表 DROP 需人工决策）

> **修正上游条目的证据位置**：`src/db/migrations/037_brain_v4_shadow.sql:4` 只是注释「绝不复用或写入已删除的 `brain_run_archives`」，**该文件不创建 `brain_run_archives`**。037 创建的是 `brain_v4_runs`（`:11`）与 `brain_v4_comparisons`（`:46`）。

- `brain_run_archives` 的真实 DDL 是 `src/db/migrations/030_brain_run_archives.sql`，**该文件已不在仓库**，仅存在于 2026-11-27 的快照备份：`_brain_archive/2026-11-27-task0/aistock-app-api/untracked-brain-files/src/db/migrations/030_brain_run_archives.sql:17-28`
- 它当时是**未跟踪文件**（同目录 `status-porcelain.txt` 中为 `??`），配套的 `src/modules/brain/BrainRunArchiveService.ts` 也从未提交；现工作区已无 `src/modules/brain/`、也无 `/internal/brain-runs` 路由（全仓 grep `brain-runs|BrainRunArchive` = 0）
- 当前仓库对 `brain_run_archives` 只剩「禁止触达」注释与测试断言：`BrainV4ArchiveService.ts:5`、`AGENTS.md:49`、`__tests__/internalRouter.spec.ts:305,498`
- 结论：**代码侧已无任何读写，属于已清理干净的遗留**；剩下的只有生产库里可能存在的空表
- 处置：代码无需再动；表是否 DROP 见下节

## 删除方案

### 要删的文件清单（7 个文件）

```
src/modules/brain-v4/AGENTS.md
src/modules/brain-v4/BrainV4ArchiveService.ts
src/modules/brain-v4/internalRouter.ts
src/modules/brain-v4/snapshotController.ts
src/modules/brain-v4/snapshotService.ts
src/modules/brain-v4/__tests__/internalRouter.spec.ts
src/modules/brain-v4/__tests__/snapshot.spec.ts
```
（目录 `src/modules/brain-v4/` 整体删除即可覆盖以上 7 个文件）

### 要摘的路由注册（3 处）

| 文件 | 位置 | 动作 |
|---|---|---|
| `src/index.ts` | `:116` | 删 `import brainV4InternalRouter from './modules/brain-v4/internalRouter';` |
| `src/index.ts` | `:691-692` | 删注释 + `app.use('/internal/brain-v4', brainV4InternalRouter);` |
| `src/core/routes/internal.ts` | `:55` | 删 `import { snapshotHandlers } from '../../modules/brain-v4/snapshotController'` |
| `src/core/routes/internal.ts` | `:3667-3679` | 删 `/brain-v4/snapshots` + `/brain-v4/snapshots/:snapshotId` 两条路由与注释块 |

删除后 `/internal/brain-v4/*` 全部 404——因无调用方，属预期。

### migration 处置建议

现状：`037_brain_v4_shadow.sql` 全部语句为 `CREATE TABLE/INDEX IF NOT EXISTS`，可重复执行；本仓 migration 靠人工 psql，**删代码与删表可以解耦**。

建议两段式：

1. **先只删代码，保留 037 文件**（不改历史迁移，保证历史可追溯、回滚有依据）。表即使存在也无害：无任何 SQL 读它。
2. **再按决策写一条 forward 迁移**（建议编号 `039_drop_brain_v4_shadow.sql`，当前最大为 `038_margin_purge.sql`），内容示意：

```sql
-- 039: 清理 V4 废弃影子表（需先备份行数与数据）
DROP TABLE IF EXISTS brain_v4_comparisons;
DROP TABLE IF EXISTS brain_v4_runs;
-- 旧 brain 模块遗留表（若存在）
DROP TABLE IF EXISTS brain_run_archives;
```

> 不要直接删 037 文件：文件删了而表还在，会让「库里有表、仓库查不到来源」更难追溯。

### 风险

| 风险 | 评估 |
|---|---|
| 历史影子数据丢失 | 存在前提是有人手工写过（代码无写入者，未核实）；如需要留档，DROP 前先 `\copy ... TO ...csv` |
| 测试同步 | `package.json:10` 的 test glob 覆盖 `src/**/__tests__/**/*.spec.ts`，目录删掉即不再执行，无需改脚本；删完应跑 `npx tsc --noEmit` + `pnpm test` |
| 文档一致性 | `aistock-agent-py/AGENTS.md:598-599` 把 `aistock-app-api/src/modules/brain-v4/`、`aistock-app-api/src/db/migrations/*brain_v4*` 列为**红区**（§577-620）。删除后这两条需同步摘除，否则红区指针指向不存在路径 |
| 架构清单失真 | `aistock-agent-py/docs/架构清单/_render.json:13320-14048` 记录了 brain-v4 的模块/符号/边；应重跑 `normalize.py`/`gen_html.py` 而不是手改 |
| 历史文档仍描述该模块 | `aistock-agent-py/docs/archive/2026-11/brain-v4/evaluation-console-plan.md:25-28`、`evaluation-console-spec.md:53-54` 写有「修改 app-api brain-v4 / 使用 /internal/brain-v4/runs」；属归档态文档，建议标注失效即可，不新建文档 |
| 红区流程 | 上述红区清单在 `aistock-agent-py/AGENTS.md`，删除该类路径按 §604-611 需先建 packet（`docs/brain-v4/packets/YYYY-MM-DD-brain-v4-<id>.md`，含 allowed_files 与先失败测试）。**这是流程要求，需组长确认是否豁免**（本次为纯删死代码，无行为变化） |

### 如果坚持不删（仅作对照，不推荐）

要让它「有意义」必须同时满足：

1. Python 新链路重新产生 V4 影子 run 并 `POST /archive`——但新架构已改为本地 JSON，且 `team-integration-spec.md:82` 明确 agent-py「禁止直接写正式数据库」，等于要推翻现行归档方案；
2. 给快照每个 `tool` 写生产 fetcher（`registerSnapshotFetcher`），否则 POST /snapshots 永远 502；
3. 有界面或脚本消费 `GET /briefings`、`GET /runs`、`GET /comparisons`。

三条都无需求方支撑，收益为 0、维持成本（红区目录 + 表 + 测试）持续存在，故不建议保留。

## 需要人工决策的项

1. **生产库数据核查**：运行上节 SQL，确认 `brain_v4_runs` / `brain_v4_comparisons` / `brain_run_archives` 是否存在、是否有行（当前「未核实」）。
2. **是否写 drop migration**：保留空表只删代码（低风险、可回滚）vs 写 `039_drop_brain_v4_shadow.sql` 彻底清理（需 DROP 权限，属「删数据」强制人审类）。
3. **历史影子数据是否需要导出留档**：若第 1 步查出行数 > 0，先导出 CSV 再谈 DROP。
4. **红区流程如何走**：`aistock-agent-py/AGENTS.md:598-599` 将 app-api brain-v4 与 migration 列为红区，需组长裁定是走 packet 还是以「删除废弃路径」豁免；同时确认由谁同步摘除这两条红区条目。
5. **架构清单重生成**：删除合并后由谁跑 `normalize.py` / `gen_html.py`，避免文档长期失真。
