# LAYER-MIGRATION-S1 执行包

- **packet_id**：`LAYER-MIGRATION-S1`
- 日期：2026-11-28
- 仓库：`aistock-agent-py`（main）
- `prerequisite_commit`：`c7d3dde`（阶段1 绿区提交：services 低耦合文件迁出六层）
- 范围：仅修 `brain_v4/tools/node_client.py` 的 2 行 import 路径，使其在
  `services/data_client.py` 迁移到 `tools/data/data_client.py` 后仍可解析。
  **不改任何逻辑、契约、白名单、参数校验与输出结构。**

## 1. 目标

阶段1 目录迁移把 `services/data_client.py` 移到 `tools/data/data_client.py`。
`node_client.py` 有两处 `from aistock_agent.services.data_client import ...`，
迁移后该模块已不存在，`NodeToolClient.client` 惰性取数时崩溃。

本包只做「把旧模块路径指向新位置」，恢复迁移前行为，不引入任何新行为。

## 2. allowed_files（精确路径）

修改：

- `src/aistock_agent/brain_v4/tools/node_client.py`
  - 第 21 行（`if TYPE_CHECKING:` 块内）：
    `from aistock_agent.services.data_client import NodeApiClient`
    → `from aistock_agent.tools.data.data_client import NodeApiClient`
  - 第 74 行（`client` property 内惰性导入）：
    `from aistock_agent.services.data_client import (` →
    `from aistock_agent.tools.data.data_client import (`

新增：

- `docs/brain-v4/packets/2026-11-28-brain-v4-LAYER-MIGRATION-S1.md`（本文件）

## 3. forbidden_paths

- `src/aistock_agent/brain_v4/contracts/**`
- `src/aistock_agent/brain_v4/graph/**`
- `src/aistock_agent/brain_v4/controller/**`
- `src/aistock_agent/brain_v4/deliberation/**`
- `src/aistock_agent/brain_v4/generated/**`、`registry.py`
- `brain_v4_evals/contracts.py`、`brain_v4_evals/ab/**`
- `src/aistock_agent/brain_v4/runtime/**`、`analysts/**`（已在 `c7d3dde` 绿区提交，本包不再动）
- 任何 `tools/data/**`、`services/**` 业务实现（只允许改 import 指向，不改实现）

## 4. 契约

- **消费契约**：`aistock_agent.tools.data.data_client.NodeApiClient`，公开成员
  `get` / `post` / `get_list` 等签名与语义不变（阶段1 只移动文件，未改代码）。
- **产出契约**：`NodeToolClient.client` 返回 `NodeApiClient` 实例，行为与迁移前一致；
  `tools/node_client.py` 的白名单、参数校验、`ToolClientResult` 结构均不变。

## 5. 先失败的测试（失败证据）

迁移后、本包修复前，惰性取数路径崩溃。复现命令：

```bash
uv run python -c "
import importlib
mc = importlib.import_module('aistock_agent.brain_v4.tools.node_client')
print(type(mc.NodeToolClient().client).__name__)
"
```

实测输出（2026-11-28，`c7d3dde`）：

```
ModuleNotFoundError: No module named 'aistock_agent.services.data_client'
```

补充：`tests/unit/brain_v4/test_node_tool_client.py` 17 个用例在旧路径下**仍通过**
（测试注入了假 client，未触发惰性导入），因此既有测试不能作为本改动的门禁，
必须用上面的显式复现作为失败证据。

## 6. 实现步骤

1. 确认 `c7d3dde` 已包含 `src/aistock_agent/tools/data/data_client.py`。
2. 改 `node_client.py` 两处 import 前缀：`aistock_agent.services.data_client`
   → `aistock_agent.tools.data.data_client`。
3. 不改其他任何行（含注释、`noqa` 标记保留）。
4. 跑验证命令。

## 7. 验证命令

```bash
# 1) 失败点已修复
uv run python -c "
import importlib
mc = importlib.import_module('aistock_agent.brain_v4.tools.node_client')
print('client OK:', type(mc.NodeToolClient().client).__name__)
"
# 期望：client OK: NodeApiClient

# 2) 单元测试零回归（迁移基线 5034 passed, 1 skipped）
uv run pytest tests/unit -q

# 3) 确认本包只动了允许范围
git diff --name-only HEAD~1 | grep -v -E '^(src/aistock_agent/brain_v4/tools/node_client\.py|docs/brain-v4/packets/)' || true
```

## 8. 完成证据格式

提交信息正文包含 `Packet: LAYER-MIGRATION-S1`，并附：

- 修复后 `client OK: NodeApiClient` 的实际输出；
- `uv run pytest tests/unit -q` 的汇总行（须为 `5034 passed, 1 skipped`）；
- `git diff` 证明仅 2 行 import 前缀变化，无逻辑改动；
- 回滚方式：`git revert <该提交>` 即可恢复旧 import（但需同时回滚 `c7d3dde`，
  否则旧路径无对应模块）。
