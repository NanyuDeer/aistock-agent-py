"""AgentState — LangGraph 图的状态定义

所有数据通过 AgentState 流转，禁止节点间隐式传递。
"""

from collections.abc import Mapping
from typing import Annotated, Final, NotRequired

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

#: A1 ``RevisionEvent`` 的必填字段（镜像自 research/contracts/research.py）。
#: 为什么不在 L4 直接导入 L2 的契约做 model_validate：六层守卫规定 memory 不得
#: 依赖 research（tests/unit/test_architecture_layering.py，BASELINE 为空）。
#: 本层只做「凭证身份」结构校验，字段集合由测试与真实契约对齐，防契约漂移。
_REVISION_EVENT_REQUIRED_FIELDS: Final[tuple[str, ...]] = (
    "revision_id",
    "run_id",
    "action",
    "target_refs",
    "triggering_evidence_ids",
    "reason",
    "case_version",
    "created_at",
)
#: 契约的可选字段（有默认值）；与必填字段合起来构成允许键全集。
_REVISION_EVENT_OPTIONAL_FIELDS: Final[tuple[str, ...]] = (
    "impacted_hypothesis_refs",
    "impacted_claim_ids",
)
_REVISION_EVENT_FIELDS: Final[frozenset[str]] = frozenset(
    _REVISION_EVENT_REQUIRED_FIELDS + _REVISION_EVENT_OPTIONAL_FIELDS
)


def _normalize_revision_event(raw: object) -> dict[str, object]:
    """把受控解锁凭证规范化成 JSON dict，并按 A1 契约的字段集合校验。

    校验口径（镜像 ``RevisionEvent``，测试锁死字段集合）：
    - 必须是映射；
    - 必填字段齐全、无未知字段（契约 ``extra="forbid"``）；
    - ``revision_id`` / ``run_id`` / ``reason`` 为非空字符串；
    - ``case_version`` 为 ≥1 的整数。

    Raises:
        ValueError: 凭证不符合 A1 ``RevisionEvent`` 的字段/类型口径。
    """
    if not isinstance(raw, Mapping):
        raise ValueError(
            "judgment_layer 单写冲突：_revision_event 不是合法 RevisionEvent（必须是映射）"
        )
    missing = [key for key in _REVISION_EVENT_REQUIRED_FIELDS if key not in raw]
    if missing:
        raise ValueError(
            "judgment_layer 单写冲突：_revision_event 不是合法 RevisionEvent"
            f"（缺少字段：{','.join(missing)}）"
        )
    unknown = sorted(str(key) for key in raw if str(key) not in _REVISION_EVENT_FIELDS)
    if unknown:
        raise ValueError(
            "judgment_layer 单写冲突：_revision_event 不是合法 RevisionEvent"
            f"（未知字段：{','.join(unknown)}）"
        )
    for key in ("revision_id", "run_id", "reason"):
        value = raw.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                "judgment_layer 单写冲突：_revision_event 不是合法 RevisionEvent"
                f"（{key} 必须是非空字符串）"
            )
    case_version = raw.get("case_version")
    if not isinstance(case_version, int) or isinstance(case_version, bool) or case_version < 1:
        raise ValueError(
            "judgment_layer 单写冲突：_revision_event 不是合法 RevisionEvent"
            "（case_version 必须是 ≥1 的整数）"
        )
    return {str(key): value for key, value in raw.items()}


def judgment_single_writer(
    existing: dict[str, object] | None,
    new: dict[str, object],
) -> dict[str, object]:
    """judgment_layer 的状态层单写规则（含阶段 2 受控解锁）。

    依据 north-star §3.4「最终判断由统一的单写者生成」——该条是**工程判据**，
    不是用户原话。

    语义：
        - 首写 / 空写（``existing`` 为 None 或 {}）：允许，直接返回 ``new``。
        - 非授权重复覆盖：抛 ``ValueError``。注意首写由 LangGraph 直接落值，
          不会经过本 reducer；因此本 reducer 的实际职责是**拦截第二次及以后的
          非授权覆盖**，从机制上杜绝「谁后到谁覆盖」。
        - 受控解锁：回改时 ``new`` 携带 ``_revision_event``（A1 ``RevisionEvent``
          的 JSON dict）。本层按契约字段集合做结构校验（不在 L4 导入 L2，见上方
          常量注释），合法才放行；放行后 ``data`` 被本次覆盖（``new`` 未给
          ``data`` 则保留旧值），并把 revision 追加到 ``_revision_events``，
          与 A1 回改留痕咬合，使「单写」不等于「写死」。

    Args:
        existing: 当前已落库的 judgment_layer（首写时为 None）。
        new: 本次节点返回的 judgment_layer。

    Returns:
        首写 / 空写时返回 ``new``；受控解锁时返回合并后的 dict。

    Raises:
        ValueError: 已存在 judgment_layer 且本次覆盖未携带合法 ``_revision_event``。
    """
    if not existing:
        return new
    if not isinstance(new, Mapping):
        raise ValueError("judgment_layer 单写冲突：重复覆盖需带 _revision_event 解锁")
    raw_revision = new.get("_revision_event")
    if raw_revision is None:
        raise ValueError("judgment_layer 单写冲突：重复覆盖需带 _revision_event 解锁")

    revision = _normalize_revision_event(raw_revision)
    merged = dict(existing)
    merged.pop("_revision_event", None)
    merged["data"] = new.get("data", existing.get("data"))
    existing_events = existing.get("_revision_events")
    if not isinstance(existing_events, list):
        existing_events = []
    merged["_revision_events"] = [*existing_events, revision]
    return merged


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
    alert_event: NotRequired[dict[str, object]]  # 权威事件 ID、触发修订和分析版本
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
