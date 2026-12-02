"""SearchService 契约与请求级 failover 编排。

辩论（2026-08-18）裁决：编排层只做 failover 与低质闸门，不抛异常；
对外异常语义由 TavilyService.search 决定。provider 值域仅在此封顶。
"""

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol

from aistock_agent.common.key_pool import KeyPool
from aistock_agent.observability.metrics import get_metrics_collector

ProviderName = Literal["tavily", "doubao", "anysearch"]
_MIN_AVG_CHARS = 50


class RateLimited(Exception):  # noqa: N818 — 名称由 search 契约固定（B1 修订），不采用 Error 后缀
    """429/401：限流或鉴权失败，触发固定窗口冷却而非指数退避。

    单一公共异常类（评审 B1 修订）：provider（search_providers/tavily）抛它，
    编排层 `search_query` 用 isinstance 识别限流。禁止各模块另立同名类。
    """


@dataclass(frozen=True)
class _Hit:
    title: str
    content: str
    url: str | None = None
    # 发布时间（provider 能给就给，给不了为 None）。A2 时间边界（北极星 §3.1）
    # 靠它做「published_at > as_of 不得入账」的精确判定，不再从正文猜日期。
    # Tavily：topic=news 的 published_date（服务端时间过滤）；anysearch：结果
    # content 末尾的 date 元数据（客户端解析，无服务端过滤）；doubao 无此字段。
    published_at: datetime | None = None


@dataclass(frozen=True)
class SearchResult:
    provider: ProviderName
    hits: list[_Hit]
    outcome: Literal["ok", "degraded", "empty", "error"]
    provider_errors: list[tuple[str, str]] = field(default_factory=list)


class SearchProvider(Protocol):
    name: ProviderName

    #: 是否能给出发布时间（PIT 能力）。带 as-of 窗口的检索只会路由到
    #: ``supports_publish_time=True`` 的 provider——不具备能力的 provider 即使
    #: 返回结果，也无法证明「as_of 前存在」，严格 PIT 下必然全被丢弃，
    #: 那等于用一次调用换一份不可用证据（还会让 failover 假装成功）。
    supports_publish_time: bool

    def search(
        self,
        query: str,
        *,
        topic: str,
        max_results: int,
        api_key: str,
        end_date: str | None = None,
        filter_by_published_date: bool = False,
    ) -> SearchResult:
        """检索。``end_date`` / ``filter_by_published_date`` 是 **as-of 时间窗口**
        （A2 严格 PIT）：Tavily 在服务端按发布时间过滤；anysearch 接受参数但
        不生效，改为客户端解析结果自带的 date 元数据；doubao 的 published_at
        恒为 None（无能力，会被能力路由跳过）。
        """
        ...


class Budget:
    def __init__(self, deadline: float) -> None:
        self.deadline = deadline

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def expired(self) -> bool:
        return time.monotonic() >= self.deadline


def is_low_quality(result: SearchResult, *, min_avg_chars: int = _MIN_AVG_CHARS) -> bool:
    if not result.hits:
        return True
    lengths = [
        len(h.content.strip()) for h in result.hits if h.content and h.content.strip()
    ]
    if not lengths:
        return True
    if any(not h.url for h in result.hits):
        return True
    return sum(lengths) / len(lengths) < min_avg_chars


def search_query(
    query: str,
    *,
    providers: Sequence[SearchProvider],
    keys: dict[str, KeyPool],
    budget_seconds: float = 10.0,
    topic: str = "news",
    max_results: int = 5,
    end_date: str | None = None,
    filter_by_published_date: bool = False,
) -> SearchResult:
    budget = Budget(time.monotonic() + budget_seconds)
    errors: list[tuple[str, str]] = []
    first_provider = providers[0].name if providers else "tavily"
    metrics = get_metrics_collector()
    requires_pit = end_date is not None or filter_by_published_date
    for provider in providers:
        if budget.expired():
            errors.append((provider.name, "budget_exhausted"))
            metrics.record_search_budget_exhausted()
            break
        if requires_pit and not getattr(provider, "supports_publish_time", False):
            # 能力感知路由：不浪费一次调用去换「全部无法入账」的证据
            errors.append((provider.name, "skipped_no_publish_time_capability"))
            continue
        key_pool = keys.get(provider.name)
        if key_pool is None or not key_pool._keys:
            errors.append((provider.name, "no_keys_configured"))
            continue
        api_key = key_pool.select_key()
        try:
            metrics.record_search_attempt(provider.name)
            # as-of 窗口只在明确要求时下推：既有的 provider 桩/实现不接这两个参数
            # 也不会被改变；不支持窗口的 provider 其 hits 无 published_at，
            # 严格 PIT 会拒绝入账（不会静默泄漏越界证据）。
            window: dict[str, Any] = {}
            if end_date is not None or filter_by_published_date:
                window["end_date"] = end_date
                window["filter_by_published_date"] = filter_by_published_date
            result = provider.search(
                query,
                topic=topic,
                max_results=max_results,
                api_key=api_key,
                **window,
            )
            if result.outcome == "error":
                errors.append((provider.name, "provider_error"))
                metrics.record_search_failed(provider.name)  # provider 返回 error 也计失败
                key_pool.report_error(api_key, is_circuit=True)
                continue
            key_pool.report_success(api_key)
            if result.outcome == "empty":
                metrics.record_search_empty()
            if provider.name != first_provider:
                degraded = is_low_quality(result)
                return SearchResult(
                    provider=result.provider,
                    hits=result.hits,
                    outcome="degraded" if degraded else result.outcome,
                    provider_errors=errors,
                )
            return result
        except Exception as exc:  # noqa: BLE001
            is_quota = isinstance(exc, RateLimited)
            errors.append((provider.name, type(exc).__name__))
            metrics.record_search_failed(provider.name)
            key_pool.report_error(api_key, is_circuit=not is_quota)
    return SearchResult(
        provider=first_provider,
        hits=[],
        outcome="error",
        provider_errors=errors,
    )
