"""AgentState — LangGraph 图的状态定义

所有数据通过 AgentState 流转，禁止节点间隐式传递。
"""

from typing import Annotated, NotRequired

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


def judgment_single_writer(
    existing: dict[str, object] | None,
    new: dict[str, object],
) -> dict[str, object]:
    """judgment_layer 的状态层单写规则。

    依据 north-star §3.4「最终判断由统一的单写者生成」——该条是**工程判据**，
    不是用户原话。

    语义：
        - 首写 / 空写（``existing`` 为 None 或 {}）：允许，直接返回 ``new``。
        - 非授权重复覆盖：抛 ``ValueError``。注意首写由 LangGraph 直接落值，
          不会经过本 reducer；因此本 reducer 的实际职责是**拦截第二次及以后的
          非授权覆盖**，从机制上杜绝「谁后到谁覆盖」。
        - 受控解锁（回改携带 ``_revision_event``）属阶段 2 范围，本阶段不实现，
          仅在冲突消息中保留契约提示。

    Args:
        existing: 当前已落库的 judgment_layer（首写时为 None）。
        new: 本次节点返回的 judgment_layer。

    Returns:
        首写 / 空写时返回 ``new``。

    Raises:
        ValueError: 已存在 judgment_layer 且本次覆盖未携带 ``_revision_event``。
    """
    if not existing:
        return new
    raise ValueError("judgment_layer 单写冲突：重复覆盖需带 _revision_event 解锁")


class AgentState(TypedDict):
    """LangGraph 全局状态

    Attributes:
        messages: 对话历史（add_messages reducer，追加不覆盖）
        session_id: 会话ID
        user_id: 用户ID（可选，未登录用户为 None）
        favorites: 用户自选股列表
        intent: 路由意图，由 supervisor 写入
        symbol: 提取的股票代码
        tag_code: 提取的板块代码
        analysis_reports: 多步分析报告累积（key=报告类型, value=内容）
        wind_leaders_data: 长线风口数据（Python入口预加载，wind_leader_agent读取）
        institution_research_data: 机构调研数据（Python入口预加载）
        trigger_source: 触发来源（scheduler=定时任务, user=用户对话）
        report_date: 报告日期（YYYY-MM-DD，scheduler 写入，Agent 持久化用）
        final_response: 最终响应文本
    """

    messages: Annotated[list[BaseMessage | dict[str, str]], add_messages]
    session_id: str
    user_id: str | None
    favorites: list[str]
    # 路由信息（supervisor 写入）
    # stock | sector | event | morning | wind_leader | broadcast | hot_burst | general
    intent: str | None
    symbol: str | None
    tag_code: str | None
    # 分析报告累积（broadcast_agent读取）
    analysis_reports: dict[str, object]
    # 预加载字段（Python入口写入，Agent读取）
    # 长线风口数据（通过工具按需加载，非入口预加载）
    wind_leaders_data: NotRequired[dict[str, object] | None]
    # 机构调研数据（通过工具按需加载，非入口预加载）
    institution_research_data: NotRequired[dict[str, object] | None]
    # 持久化控制（scheduler 写入，Agent 读取判断是否写数据库）
    trigger_source: NotRequired[str | None]  # "scheduler" | "user"
    report_date: NotRequired[str | None]  # YYYY-MM-DD
    brief_type: NotRequired[str | None]  # "morning" | "evening"
    trace_id: NotRequired[str | None]  # 个股或市场触发链路关联 ID
    # 节奏大师：三时点刷新槽位（after_close/morning/midday）与落库目标日。
    # scheduler 运行期注入（state["refresh_slot"]/state["target_date"]），
    # rhythm_master.run 读取；缺省由 slot 推导。
    refresh_slot: NotRequired[str | None]
    target_date: NotRequired[str | None]
    # 研究内核三层（P1 骨架，渐进迁移；NotRequired 兼容旧节点，旧 analysis_reports 保留）。
    # 契约（总纲 3.3 变化 1）：
    #   - fact_layer：事实（worker 可写，累积性质，不强制单写）
    #   - hypothesis_layer：假设（worker 可写，累积性质，不强制单写）
    #   - judgment_layer：裁决（仅 judgment_writer 可写）。状态层挂
    #     judgment_single_writer reducer：首写允许，第二次及以后的非授权覆盖
    #     抛冲突。依据 north-star §3.4「单写者」工程判据（非用户原话）。
    fact_layer: NotRequired[dict[str, object] | None]
    hypothesis_layer: NotRequired[dict[str, object] | None]
    judgment_layer: NotRequired[
        Annotated[dict[str, object] | None, judgment_single_writer]
    ]
    # 证据账本（A2 按需搜索）：本次 run 内 append-only 的检索记录，每条含
    # query / 结果摘要 / 来源 / 发布时间 / 检索时刻（north-star §3.1）。
    # 只在 review 的按需搜索链路（feature flag review_on_demand_search）下写入；
    # 跨 run 持久化属记忆层（六类记忆 FACT），不在本轮范围。
    evidence_ledger: NotRequired[list[dict[str, object]] | None]
    # 局部回改留痕（A1）：反证触发改口时写入，每项含 RevisionEvent + RevisionDecision
    # （改口前后 / 触发证据 / 振荡标记 / 受影响下游）。只在 review_local_revision 开启时写。
    revision_events: NotRequired[list[dict[str, object]] | None]
    # 最终响应
    final_response: str | None
