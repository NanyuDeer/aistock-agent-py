# Agent 框架升级 部署清单（2026-11-18）

发微信给组长：**请按本清单顺序执行**。这不是"拉代码 + 重启"就能完成的批次 ——
第一批动作是**依赖大版本升级**（langgraph 0.2→1.2、langchain-core 0.3→1.8、openai 1.109→3.55），
必须先换 venv 再启服务，顺序错了会起不来。

- 仓库：仅 `aistock-agent-py`（前端 / app-api **无改动，不用发版**）
- 服务器路径：`/home/aistock/aistock-agent-py`
- pm2 进程：`aistock-agent`（venv 为 `./.venv`，配置文件 `.env.production`）
- 预计停机窗口：**5–10 分钟**（依赖安装占大头）

---

## 0. 前置（顺序不能乱）

- [x] 5 个提交已推送，并锁定为 tag `agent-framework-20261119` +
      分支 `release/agent-framework-20261119`（均指向 `a62c9fc`）
- [x] 原 Draft PR #172 已关闭（改到周末部署，避开交易日风险窗口）
- [ ] 从 **`release/agent-framework-20261119`** 开 PR → `main`
      （**不要用 `changer`**：changer 是共享集成分支，周末前还会进其他开发，
      从它开 PR 会把这批次之外的东西一起带上来）
- [ ] **PR 合并**（合并与 §2 换 venv 必须同一窗口，理由见下方警告）
- [ ] 服务器 `git pull` 到该合并提交
- [ ] **部署窗口：周末（非交易日）**。周末仍有非交易日任务（事件抓取 08:30 / 12:00 /
      18:00 / 22:00），避开这四个时点前后 10 分钟即可，无需等深夜。

> ### 🚫 不能"先合并、后找时间升级"
>
> 本批次代码与**旧 venv 不兼容**：删掉了 `_ensure_aiosqlite_compat` 补丁，而旧环境是
> checkpoint-sqlite **2.0.11**（`setup()` 会调 `aiosqlite` 没有的 `conn.is_alive()`），
> `get_checkpointer()` 只捕获 `ImportError` → `AttributeError` 冒到 chat 调用链。
>
> **所以：合并、pull、换 venv、重启必须在同一次窗口里连续做完。**
> 中间态（新代码 + 旧 venv）下任何一次重启都会让对话功能挂掉。
>
> ### ⚠️ 顺序陷阱：必须"先 pull 代码，再换 venv"
>
> 换 venv 时会执行 `uv sync`，它读的是**工作区里的 `uv.lock`**。
> 如果先换 venv 后 pull，装进去的是旧锁文件（langgraph 0.2.74），pull 完就变成
> "代码要 1.2.22、环境里是 0.2.74" 的错配，服务起不来，而且现场很难一眼看出原因。
>
> **正确顺序**：`git pull` → 确认 pyproject 已是新版本 → 换 venv → `uv sync`。
>
> pull 完先自检这三条，任一条不符说明拉错了提交，别往下走：
>
> ```bash
> cd /home/aistock/aistock-agent-py
> git log -1 --oneline                      # 应为本批次合并提交
> grep -n 'langgraph==\|langgraph-checkpoint-sqlite==' pyproject.toml
> # 期望：langgraph==1.2.22 且 langgraph-checkpoint-sqlite==3.1.3
> ls uv.lock                                # 必须存在（本次随代码一起提交）
> ```
>
> - [ ] `git log -1` 是本批次提交
> - [ ] `pyproject.toml` 显示 `langgraph==1.2.22`
> - [ ] `uv.lock` 存在

---

## 1. 备份（不可跳过）

```bash
cd /home/aistock/aistock-agent-py
cp .langgraph.db .langgraph.db.bak-20261118
cp .env.production .env.production.bak-20261118
du -sh .venv && echo "记下 venv 大小，回滚时要对比"
```

- [ ] `.langgraph.db` 已备份（**31MB 级别的会话检查点，升级后要验证能否续读**）
- [ ] `.env.production` 已备份

> 新增的 `task_runs.db` 不用备份 —— 它是本次才建的，不存在历史数据。

---

## 2. 换 venv + 装依赖（核心步骤）

> 前提：§0 的 `git pull` 与自检**已完成**。这一步必须在 pull 之后做，理由见 §0 的顺序陷阱。

**推荐：新建 venv 再切换**（不污染旧环境，回滚就是换回去）。

```bash
cd /home/aistock/aistock-agent-py
pm2 stop aistock-agent

# 先确认服务器有 uv；没有就装：curl -LsSf https://astral.sh/uv/install.sh | sh
uv --version

mv .venv .venv.bak-20261118
uv venv .venv --python 3.11
uv sync            # 生产不带 dev 依赖；解析以仓库内 uv.lock 为准
```

若服务器**没有 uv**，用 pip 等价路径（pins 已写在 `pyproject.toml` 里，同样确定）：

```bash
python3.11 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install .
```

**装完必须核对这四个版本**（低于/高于都说明拉到了缓存或残留）：

```bash
.venv/bin/python - <<'PY'
import importlib.metadata as md
for p in ["langgraph","langchain","langchain-core","langchain-openai",
          "langgraph-checkpoint","langgraph-checkpoint-sqlite","openai"]:
    try: print(f"{p:32s}{md.version(p)}")
    except Exception: print(f"{p:32s}MISSING")
PY
```

期望值：

| 包 | 期望版本 |
|---|---|
| langgraph | 1.2.22 |
| langchain | 1.5.0 |
| langchain-core | 1.8.2 |
| langchain-openai | 1.8.1 |
| langgraph-checkpoint | 4.3.2 |
| langgraph-checkpoint-sqlite | 3.1.3 |
| openai | 3.55.0 |

- [ ] 四个 Lang 包 + checkpoint 均为上表版本
- [ ] `openai` 为 3.55.0（**大版本跨越，从 1.x 直升 3.x**）

> 为什么 openai 也变了：`langchain-openai 1.8.1` 依赖 openai SDK 3.x。
> 已核对全仓唯一直接用法 `tools/industry_vector_search.py` 的
> `OpenAI(...)` + `.embeddings.create(...)`，在 3.55 下构造与方法签名均正常。

---

## 3. 验证检查点库能续读（**关键，别跳过**）

```bash
.venv/bin/python - <<'PY'
import asyncio, aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

async def main():
    conn = await aiosqlite.connect(".langgraph.db")
    saver = AsyncSqliteSaver(conn)
    await saver.setup()          # 老库建表幂等；报错=格式不兼容，立即回滚
    n = 0
    async for cp in saver.alist(None, limit=3):
        n += 1
        print("thread:", cp.config["configurable"]["thread_id"], "ts:", cp.checkpoint.get("ts"))
    print("readable checkpoints:", n)
    await conn.close()

asyncio.run(main())
PY
```

- [ ] 打印出 `readable checkpoints: 3`（或更多），且 thread_id 是旧的
- [ ] 若抛异常 / 打印 0 → **停止部署**，按 §7 回滚

> 我在本地用同样方法验证过 31MB 存量库（2026-11-10 的 thread 可正常读出）。

---

## 4. 新增环境变量（默认值即"行为不变"）

编辑 `/home/aistock/aistock-agent-py/.env.production`，追加：

```ini
# 定时任务执行记录库（相对 cwd，即 /home/aistock/aistock-agent-py/task_runs.db）
TASK_RUNS_PATH=task_runs.db

# 定时任务统一执行外壳：默认关闭 = 改造前行为
SCHEDULER_TASK_RUNNER_ENABLED=false
# 灰度白名单（逗号分隔 job id）；开关打开后为空=全部
SCHEDULER_TASK_RUNNER_TASKS=
```

- [ ] 三项已写入
- [ ] `TASK_RUNS_PATH` 所在目录**可写**（`touch /home/aistock/aistock-agent-py/task_runs.db` 试一下再删掉）

---

## 5. 启动 + 冒烟

```bash
pm2 start aistock-agent
pm2 logs aistock-agent --lines 60 --nostream | tail -40
```

- [ ] 启动无 ImportError / SyntaxError
- [ ] 日志出现 `checkpointer_initialized backend=sqlite`
- [ ] `curl -s localhost:8080/health` 返回正常

```bash
TOKEN=$(grep '^INTERNAL_API_TOKEN=' .env.production | cut -d= -f2)
# 记录接口（此时可能还没有数据，返回 count:0 即为通过）
curl -s -H "X-Internal-Token: $TOKEN" \
  "localhost:8080/api/agent/internal/tasks/runs?limit=5"
```

- [ ] 返回 `{"success": true, "count": 0, "runs": []}` 结构
- [ ] 日志无 `task_runner.init_store_failed`

**对话链路冒烟**（确认 chat 子图没被升级打断）：打开 App 问一句
「今天大盘怎么样」，应正常出答复与过程标签。

- [ ] 对话正常出内容，无重复内容（重复=流式事件名漂移，见 §7）

---

## 6. 灰度开启（**不要一次全开**）

按用户最关心、最容易"静默没跑"的顺序逐个开。每次只加一个，等它跑过一次再放下一个。

```ini
SCHEDULER_TASK_RUNNER_ENABLED=true
SCHEDULER_TASK_RUNNER_TASKS=rhythm_master_after_close
```

```bash
pm2 restart aistock-agent
```

次日核验：

```bash
curl -s -H "X-Internal-Token: $TOKEN" \
  "localhost:8080/api/agent/internal/tasks/runs?task_id=rhythm_master_after_close&limit=3"
```

- [ ] 出现一行 `status=ok`，`duration_ms` 合理（不是 0 也不是超大）
- [ ] **产出物 diff**：今天的节奏卡档位/仓位与昨天形态一致，没有变空或缺字段

确认无误后再扩白名单，建议顺序：

1. `rhythm_master_after_close`
2. `rhythm_master_morning,rhythm_master_midday,rhythm_master_tail`
3. `morning_briefing`
4. `review_full`
5. `midday_briefing,midday_broadcast`
6. `iterate`

全部验收通过后，把白名单清空（`SCHEDULER_TASK_RUNNER_TASKS=`）= 全量生效。

> 播报链路（`_run_broadcast_task`，串 5 个 agent）与数据类任务（情绪温度 / 盘中快照 /
> 日历 / 事件抓取）**本次未接入**，仍走原路径，不在灰度范围内。

---

## 7. 回滚

| 出问题的环节 | 回滚动作 | 影响 |
|---|---|---|
| 执行外壳导致产出物异常 | `.env.production` 改 `SCHEDULER_TASK_RUNNER_ENABLED=false` → `pm2 restart` | 立即回到改造前行为，不动代码 |
| 依赖升级起不来 / 检查点不兼容 | `pm2 stop` → `mv .venv .venv.new-bad && mv .venv.bak-20261118 .venv` → `cp .langgraph.db.bak-20261118 .langgraph.db` → `pm2 start` | 回到旧版本，检查点保留升级前状态 |
| 代码逻辑问题 | `git revert <合并提交>` → 换回 `.venv.bak` → 重启 | 同上 |
| 顺序错配（先换 venv 后 pull） | 按 §0 顺序重做：`git pull` → `uv sync` → 重启。**不要手动改 pyproject 凑版本** | 环境与代码重新对齐 |

> 所有改动都从 git 来，**服务器上不需要手改任何代码或配置版本**。
> 唯一需要手写的是 §4 那三行环境变量。

**流式重复内容**（§5 冒烟项）专属处理：这是 `api/ws.py` 的 token 流白名单与新节点名
不匹配的典型症状。本次未改任何节点名，若真出现，先 `git revert` 再排查，不要线上打补丁。

---

## 8. 验收打勾

- [ ] 版本表 7 项全对
- [ ] `.langgraph.db` 旧 thread 可读
- [ ] `/health` 正常、pm2 无重启循环（`pm2 describe aistock-agent | grep restarts`）
- [ ] 对话出答复、过程标签正常、无重复内容
- [ ] `/internal/tasks/runs` 返回正常结构
- [ ] 灰度首个任务出现 `status=ok` 记录 + 产出物无变化

---

## 附：本批次不涉及

- 前端 / app-api：零改动，不用发版
- 数据库迁移：无（`task_runs.db` 首次运行自动建表）
- 外部服务：无新增（不依赖 Redis / PG 新能力）
- App 打包：不涉及
