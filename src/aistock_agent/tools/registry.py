"""工具注册中心 — 按 category 集中管理工具集

agent 只需声明 category，即可获取完整工具列表，
不再手动 import + 拼接。

使用方式：
    # 方式1：默认导入全部
    from aistock_agent.tools.registry import get_tools
    tools = get_tools()

    # 方式2：按 category 命名控制
    tools = get_tools("morning")

    # 方式3：按能力维度筛选（可与 category 叠加，取交集）
    tools = get_tools("morning", capabilities=["news", "quote"])

    # 方式4：直接 import 具体工具名
    from aistock_agent.tools.stock_tools import get_quote

自动注册机制：
    每个 tool 模块在底部调用 ``register("category", tool)`` 自注册。
    ``tools/__init__.py`` 导入所有 tool 模块触发注册。
    新增工具只需在定义它的 tool 文件底部加一行 ``register()``，
    **不需要编辑本文件**，避免多人合并冲突。

前端 /skills 接口暴露：
    ``register()`` 默认 ``expose=True``，工具会出现在 ``GET /api/agent/skills``。
    内部工具可设 ``expose=False``，只给 agent 用，不暴露给前端。

能力标签（C11）：
    ``register(..., capabilities=[...])`` 为工具登记受控能力标签，
    ``get_tools(..., capabilities=[...])`` 按能力维度筛选工具。
    能力筛选是新增维度，与 category 同时声明时取交集。
    合法标签见 :data:`CAPABILITIES`。
"""

from collections.abc import Sequence

from langchain_core.tools import BaseTool

# 受控能力词表 — 工具能力标签的唯一合法取值
CAPABILITIES: frozenset[str] = frozenset(
    {
        "quote",  # 取行情：实时/历史价格、资金流向等盘面数据
        "news",  # 搜新闻：资讯、快讯、研报摘要等文本来源
        "indicator",  # 算指标：趋势评分、板块预测、热度等衍生计算结果
        "relation",  # 查关系：概念图谱、产业链、行业向量匹配等关联信息
        "fundamental",  # 查基本面：业绩报告、盈利预测等公司基本数据
        "monitor",  # 查监控：盯盘监控与告警历史
    }
)

# 按工具名登记的能力标签（工具名唯一，故以 name 为键）
_TOOL_CAPABILITIES: dict[str, tuple[str, ...]] = {}

# 运行时注册表（由各 tool 模块通过 register() 填充）
_REGISTRY: dict[str, list[BaseTool]] = {}

# 暴露给前端 /skills 接口的工具（按注册顺序，自动去重）
_EXPOSED_SKILLS: list[BaseTool] = []
_EXPOSED_NAMES: set[str] = set()

# 预声明空 category（迭代 agent 无工具）
_EMPTY_CATEGORIES: set[str] = {"iterate"}


def register(
    category: str,
    tool: BaseTool,
    *,
    capabilities: Sequence[str] = (),
    expose: bool = True,
) -> None:
    """将工具注册到指定 category

    每个 tool 模块在底部调用此函数自注册。
    同一工具可注册到多个 category（如 get_quote 同时属于 stock 和 event）。
    重复注册同一工具到同一 category 会被自动忽略（去重）。

    Args:
        category: 工具分类名（如 "morning"、"stock"、"event"）
        tool: 已装饰的 ``@tool`` 工具对象
        capabilities: 能力标签，取值必须在 :data:`CAPABILITIES` 内。
                      传空（默认）时不改动已登记的能力，保持旧调用向后兼容。
        expose: 是否暴露给 ``GET /api/agent/skills`` 接口（默认 True）

    Raises:
        ValueError: 声明了非法能力标签，或同一工具名登记了不同能力集合。
    """
    # 先做能力校验，失败时不产生任何注册副作用
    if capabilities:
        invalid = [cap for cap in capabilities if cap not in CAPABILITIES]
        if invalid:
            raise ValueError(
                f"工具 {tool.name} 声明了非法能力标签: {invalid}，"
                f"合法取值: {sorted(CAPABILITIES)}"
            )
        # 去重并保留声明顺序
        normalized = tuple(dict.fromkeys(capabilities))
        existing = _TOOL_CAPABILITIES.get(tool.name)
        # 同一工具多处注册时标签必须一致，防止声明漂移
        if existing is not None and existing != normalized:
            raise ValueError(
                f"工具 {tool.name} 能力标签冲突: 已登记 {existing}，新声明 {normalized}"
            )
        _TOOL_CAPABILITIES[tool.name] = normalized

    if category not in _REGISTRY:
        _REGISTRY[category] = []
    # 去重：同一对象不重复追加
    if tool not in _REGISTRY[category]:
        _REGISTRY[category].append(tool)

    # 暴露给 /skills 接口
    if expose and tool.name not in _EXPOSED_NAMES:
        _EXPOSED_NAMES.add(tool.name)
        _EXPOSED_SKILLS.append(tool)


def get_tool_capabilities(tool: BaseTool | str) -> tuple[str, ...]:
    """获取工具的能力标签（供测试与阶段 2 筛选使用）

    Args:
        tool: 工具对象或其名称

    Returns:
        登记的能力标签元组；未登记返回 ``()``
    """
    name = tool if isinstance(tool, str) else tool.name
    return _TOOL_CAPABILITIES.get(name, ())


def get_exposed_skills() -> list[BaseTool]:
    """获取暴露给前端 /skills 接口的工具列表

    Returns:
        按注册顺序排列的去重工具列表
    """
    return _EXPOSED_SKILLS.copy()


def get_all_tools() -> list[BaseTool]:
    """获取全部工具（去重）

    Returns:
        去重后的全部工具列表，顺序按 _REGISTRY 遍历顺序
    """
    seen: set[int] = set()
    result: list[BaseTool] = []
    for tools in _REGISTRY.values():
        for tool in tools:
            if id(tool) not in seen:
                seen.add(id(tool))
                result.append(tool)
    return result


def get_tools(
    category: str | None = None,
    capabilities: Sequence[str] | None = None,
) -> list[BaseTool]:
    """获取工具集

    Args:
        category: 工具分类名（如 "morning"、"stock"、"event"）。
                  不传或传 None → 返回全部工具（去重）。
                  传具体名称 → 返回该分类的工具列表。
        capabilities: 能力标签筛选（C11 阶段 2）。
                  不传或传 None → 与旧行为逐字一致，不做能力筛选。
                  传序列 → 在候选集上保留「工具能力标签 ∩ 声明能力」非空的工具，
                  保持候选集原顺序；显式传空序列 → 返回空列表（fail-closed：
                  声明了零能力就不该拿到工具，避免筛选条件被静默忽略）。

    Returns:
        过滤后的工具列表，未知 category 返回空列表

    Raises:
        ValueError: 声明了 :data:`CAPABILITIES` 之外的标签。
    """
    if capabilities is None:
        if category is None:
            return get_all_tools()
        return _REGISTRY.get(category, [])

    # 先校验再筛选：非法标签不能被静默忽略，否则筛选范围被悄悄放大
    invalid = [cap for cap in capabilities if cap not in CAPABILITIES]
    if invalid:
        raise ValueError(
            f"声明了非法能力标签: {invalid}，合法取值: {sorted(CAPABILITIES)}"
        )

    # 显式声明零能力 → 没有任何工具能匹配
    if not capabilities:
        return []

    candidates = get_all_tools() if category is None else _REGISTRY.get(category, [])
    declared = set(capabilities)
    return [
        tool for tool in candidates if declared.intersection(get_tool_capabilities(tool))
    ]


# 预填充空 category
for _cat in _EMPTY_CATEGORIES:
    _REGISTRY[_cat] = []
