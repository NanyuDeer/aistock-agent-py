"""Langfuse 观测接入（2026-12-01）—— 第三套计量，默认关闭。

三条计量互不替代（硬约束）：
- ``research/token_meter.TokenMeter``：review 的阶段账本与硬预算；
- ``model/token_usage``：chat 单轮计费上下文；
- 本模块：跨 feature / 模型 / 时段的观测归因（Langfuse），**不参与任何计费判定**。

为什么用 ``var_child_runnable_config`` 而不是挂到 ``ChatOpenAI(callbacks=...)``：
LangChain 每次 runnable 调用都会 ``ensure_config`` 合并该 ContextVar，所以在 run
入口写一次，图 / agent / 直调 LLM 全部继承 —— 不必改 40+ 处调用点。反过来，
挂在模型实例上会让每次 LLM 调用各自成为一条独立 trace，丢失图节点层级。

边界：显式传 ``callbacks`` 的调用点（ws 图、review 研究 agent 的
``meter_config``）会覆盖 ContextVar，故这些位置用 ``with_langfuse_callbacks`` 合并。

降级纪律：SDK 未安装 / key 缺失 / 初始化异常一律「不观测」，绝不打断业务链路。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, cast

import structlog
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables.config import var_child_runnable_config

from aistock_agent.config import settings

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

logger = structlog.get_logger()

# 进程级单例：客户端与 handler 都必须唯一。多实例会各自建 exporter，
# 且同一事件被多个 handler 记录时会重复上报。
_client: Any | None = None
_handler: BaseCallbackHandler | None = None
_build_failed = False
_missing_keys_warned = False

#: HTTP 路径 → 业务 feature 名（Langfuse trace 的归因维度）。
#: 只映射「直接跑 agent 的入口」，其余请求不观测，避免健康检查/普通查询产生噪声 trace。
_PATH_FEATURES: tuple[tuple[str, str], ...] = (
    ("/api/agent/admin/trigger/review", "review"),
    ("/api/agent/admin/trigger/morning", "morning"),
    ("/api/agent/admin/trigger/midday", "midday"),
    ("/api/agent/admin/trigger/evening", "evening"),
    ("/api/agent/admin/trigger/broadcast", "broadcast"),
    ("/api/agent/admin/trigger/rhythm", "rhythm"),
    ("/api/agent/briefing/rhythm-master", "rhythm"),
    ("/chat/", "chat"),
    ("/api/chat/", "chat"),
)


def is_enabled() -> bool:
    """开关打开且 key 齐全才启用；缺 key 只告警一次（避免每次调用刷日志）。"""
    global _missing_keys_warned
    if not settings.langfuse_enabled:
        return False
    if not settings.langfuse_public_key or not settings.langfuse_secret_key:
        if not _missing_keys_warned:
            _missing_keys_warned = True
            logger.warning(
                "langfuse_disabled_missing_keys",
                hint="LANGFUSE_ENABLED=true 但 LANGFUSE_PUBLIC_KEY/SECRET_KEY 未配置",
            )
        return False
    return True


def feature_from_path(path: str) -> str | None:
    """把请求路径映射成 feature 名；未命中的路径返回 None（不观测）。"""
    normalized = path.rstrip("/") or "/"
    for prefix, feature in _PATH_FEATURES:
        if normalized.startswith(prefix):
            return feature
    return None


def _build_client() -> Any:
    """按配置构造 Langfuse 客户端（构造即注册进程级单例，供 get_client 复用）。"""
    from langfuse import Langfuse

    return Langfuse(
        public_key=settings.langfuse_public_key,
        secret_key=settings.langfuse_secret_key,
        host=settings.langfuse_host,
        tracing_enabled=True,
    )


def _build_handler() -> BaseCallbackHandler:
    global _client
    if _client is None:
        _client = _build_client()
    from langfuse.langchain import CallbackHandler

    return cast("BaseCallbackHandler", CallbackHandler(public_key=settings.langfuse_public_key))


def get_handler() -> BaseCallbackHandler | None:
    """惰性取 handler；任何失败都降级为 None 并只尝试一次。"""
    global _handler, _build_failed
    if _build_failed or not is_enabled():
        return None
    if _handler is None:
        try:
            _handler = _build_handler()
        except Exception as exc:  # noqa: BLE001 —— 观测层不得打断业务
            _build_failed = True
            logger.warning("langfuse_handler_init_failed", error=str(exc))
            return None
    return _handler


def with_langfuse_callbacks(
    callbacks: list[BaseCallbackHandler],
) -> list[BaseCallbackHandler]:
    """在显式 config 的 callbacks 上追加 handler；关闭时原样返回（零回归）。

    幂等：同一个 handler 已在列表里就不再追加 —— 重复挂载会把每个事件记两遍。
    """
    handler = get_handler()
    if handler is None:
        return callbacks
    if any(cb is handler for cb in callbacks):
        return callbacks
    return [*callbacks, handler]


def _propagate_attributes(**kwargs: Any) -> Any:
    """Langfuse 顶层上下文管理器（单独抽出，便于测试替换）。"""
    from langfuse import propagate_attributes

    return propagate_attributes(**kwargs)


def _root_span(name: str, metadata: dict[str, Any]) -> Any:
    """开一个 run 级 root span（单独抽出，便于测试替换）。

    为什么需要：没有 active span 时，LangChain handler 会把**每个** LLM 调用当成
    一条独立 trace —— 一次 review 碎成 N 条，看不到节点层级，也无法按 run 汇总成本。
    有了 root span，全部 observation 挂同一条 trace 下（2026-12-01 实测 4 条碎 trace 后补）。
    """
    client = _client
    if client is None:
        return nullcontext()
    try:
        return client.start_as_current_observation(
            name=name, as_type="span", metadata=metadata
        )
    except Exception as exc:  # noqa: BLE001 —— 观测层不得打断业务
        logger.warning("langfuse_root_span_failed", error=str(exc), feature_id=name)
        return nullcontext()


@contextmanager
def run_scope(
    *,
    feature_id: str,
    run_id: str,
    profile: str | None = None,
    as_of: str | None = None,
) -> Iterator[None]:
    """给一次 run 打上 trace 归因（feature / run / profile / as_of）。

    通过 ContextVar 下发，异步任务创建时自动继承；``asyncio.create_task`` 与
    LangGraph 节点内部调用都能读到，无需逐层传参。

    trace 级属性用 SDK 的 ``propagate_attributes``（官方口径）：它把 session_id /
    trace_name / tags 写到 OTel 上下文，root span 创建时读取，避免手写
    ``langfuse_session_id`` 元数据时被 JSON 序列化成带引号的值。
    """
    handler = get_handler()
    if handler is None:
        yield
        return

    metadata: dict[str, Any] = {
        "feature_id": feature_id,
        "run_id": run_id,
    }
    if profile:
        metadata["profile"] = profile
    if as_of:
        metadata["as_of"] = as_of

    parent = var_child_runnable_config.get()
    config: dict[str, Any] = dict(parent) if parent else {}
    existing = config.get("callbacks")
    if existing is None:
        config["callbacks"] = [handler]
    elif isinstance(existing, list):
        config["callbacks"] = [*existing, handler]
    else:
        # CallbackManager 形态无法安全合并：保留原 manager，放弃本层挂载，
        # 由外层 with_langfuse_callbacks 负责（不静默丢弃既有回调）。
        logger.debug("langfuse_scope_callbacks_manager_skipped", feature_id=feature_id)
    config["metadata"] = {**(config.get("metadata") or {}), **metadata}

    with _propagate_attributes(
        trace_name=feature_id,
        session_id=run_id,
        tags=[feature_id],
        metadata=metadata,
    ):
        with _root_span(feature_id, metadata):
            token = var_child_runnable_config.set(cast("RunnableConfig", config))
            try:
                yield
            finally:
                var_child_runnable_config.reset(token)


def flush() -> None:
    """主动刷出待发送的 trace（脚本/验证用；生产由 SDK 后台线程定时刷）。"""
    if _client is None:
        return
    try:
        _client.flush()
    except Exception as exc:  # noqa: BLE001 —— 观测层不得打断业务
        logger.warning("langfuse_flush_failed", error=str(exc))


def reset_state_for_tests() -> None:
    """清空进程级缓存（测试隔离用；生产不调用）。"""
    global _client, _handler, _build_failed, _missing_keys_warned
    _client = None
    _handler = None
    _build_failed = False
    _missing_keys_warned = False
