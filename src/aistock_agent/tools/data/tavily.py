"""Tavily 客户端封装层

将 Tavily API 调用从 tools/market_tools.py 抽出，
形成独立 service 层，供 tools/search_tools.py 调用。

多供应商 failover（辩论 2026-08-18）：TavilyService.search 走统一编排
search_query，按 tavily→doubao→anysearch 顺序失败切换；返回 dict 追加
加性键 provider（真实命中源）与成功时 outcome（ok/degraded/empty）。
"""

import logging
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

from tavily import TavilyClient  # type: ignore[import-untyped]

from aistock_agent.common.key_pool import KeyPool
from aistock_agent.config import settings
from aistock_agent.tools.data.search_providers import AnySearchProvider, DoubaoProvider
from aistock_agent.tools.data.search_service import (
    ProviderName,
    RateLimited,
    SearchProvider,
    SearchResult,
    _Hit,
)

logger = logging.getLogger(__name__)

Scope = Literal["domestic", "global"]

# 按内容类型重排 provider（2026-12-01）：Tavily 国际资讯强、anysearch 中文财经强。
# 只调整「已配置成员」的相对顺序，不改变启停集合；scope=None 保持配置顺序（零回归）。
_SCOPE_ORDER: dict[str, tuple[str, ...]] = {
    "domestic": ("anysearch", "doubao", "tavily"),
    "global": ("tavily", "doubao", "anysearch"),
}


def _parse_published_date(value: object) -> datetime | None:
    """解析 Tavily 的 ``published_date``（ISO 8601 或 RFC 2822），失败返回 None。

    Tavily 文档：加 ``include_published_date``（topic=news 自动开启）后每条结果带
    ``published_date``，是其对「何时发布/最后更新」的最佳估计；抽不到时为 null。
    这里把 null / 不可解析一律归为 None —— 上层按严格 PIT 处理（无时间不入账）。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    # 纯日期（无时区）按 UTC 解释：Tavily 对「只知道到天」的结果就是 00:00 UTC
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# 模块级 KeyPool 单例缓存：按 (provider_name, key_tuple) 复用同一实例，
# 使冷却/失败计数/circuit_open 健康状态跨请求保持（评审 Finding #1）。
# 缓存规模受进程内不同 key 集合数量约束（有界），key 集合变化时自动换新池，
# 也因此天然支持测试 monkeypatch 隔离（不同 key → 不同缓存键）。
_KEY_POOL_CACHE: dict[tuple[str, tuple[str, ...]], KeyPool] = {}


class TavilyClientProvider:
    """Tavily 主源 Provider —— 必须留在 tavily.py，复用模块级 TavilyClient，
    保住 conftest/e2e 等既有 patch("aistock_agent.tools.data.tavily.TavilyClient")。
    """

    name: ProviderName = "tavily"
    # Tavily 的 published_date 已在真实 API 文档核对（topic=news 自动带，抽不到为 null）
    supports_publish_time = True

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
        # as-of 时间窗口（A2 严格 PIT）：只在调用方明确要求时才发这些参数，
        # 保证其它 worker 的既有请求逐字不变（零回归）。
        # - include_published_date：让每条结果带 published_date（topic=news 默认已开，
        #   显式打开是为了 general topic 也不丢）；
        # - end_date：服务端按发布日期截断（YYYY-MM-DD），挡住 as_of 之后才出现的稿子；
        # - filter_by_published_date：连「无发布时间」的结果也一起丢（服务端保证）。
        #   注意：``days`` 是「从**今天**往前 N 天」（SDK 默认 3 且只对 news 生效），
        #   补跑历史日期时它是错的，必须靠 end_date 校正 as_of 上界。
        time_window: dict[str, object] = {}
        if end_date is not None or filter_by_published_date:
            time_window["include_published_date"] = True
            if end_date is not None:
                time_window["end_date"] = end_date
                # Tavily API 硬约束：``days`` 与 ``start_date``/``end_date`` 互斥
                # （同时给 → 400 "When days is set, start_date or end_date cannot be
                # set"）。SDK 的 ``search()`` 签名默认 ``days=3`` 且无条件写进请求体，
                # 调用方无法省略，只能显式置 None 覆盖（2026-11-30 生产事故：
                # review 研究链的 PIT 检索因此 100% 400，研究阶段整段降级）。
                time_window["days"] = None
            if filter_by_published_date:
                time_window["filter_by_published_date"] = True
        try:
            raw = TavilyClient(api_key=api_key).search(
                query=query, topic=topic, max_results=max_results, **time_window
            )
        except Exception as exc:  # noqa: BLE001
            status = getattr(exc, "status_code", None)
            if status in (401, 429):
                raise RateLimited(str(exc)) from exc
            raise
        items = raw.get("results") if isinstance(raw, dict) else []
        hits: list[_Hit] = []
        for item in items or []:
            if isinstance(item, dict):
                hits.append(
                    _Hit(
                        title=str(item.get("title", "无标题")),
                        content=str(item.get("content", "")),
                        url=item.get("url") or None,
                        published_at=_parse_published_date(item.get("published_date")),
                    )
                )
        return SearchResult(
            provider="tavily",
            hits=hits,
            outcome="empty" if not hits else "ok",
        )


class TavilyService:
    """Tavily 搜索服务封装"""

    @staticmethod
    def search(
        query: str,
        *,
        topic: str = "news",
        max_results: int = 5,
        end_date: str | None = None,
        filter_by_published_date: bool = False,
        scope: str | None = None,
    ) -> dict[str, object]:
        """统一搜索入口，含多供应商 failover（辩论 2026-08-18）。

        返回 dict 追加加性键 ``provider``（真实命中源）与成功时 ``outcome``；
        每条结果追加 ``published_at``（ISO 字符串或 None），只读 title/content/url
        的消费端零破坏。全部失败抛异常→上层降级。

        Args:
            query: 搜索关键词
            topic: 搜索类型（news / general）
            max_results: 最大结果数
            end_date: as-of 上界（YYYY-MM-DD，按发布日期截断；A2 时间边界）
            filter_by_published_date: 是否连「无发布时间」的结果一起丢弃（严格 PIT）
            scope: 检索范围。``"domestic"`` 国内政策/产业（anysearch 优先）、
                ``"global"`` 海外市场/宏观（Tavily 优先）；None 保持配置链序。

        Returns:
            dict，含 ``results`` 及加性 ``provider``/``outcome`` 键

        Raises:
            RuntimeError: 所有 provider 均失败时抛出（由上层 @safe_tool_call 降级处理）
        """
        from aistock_agent.tools.data.search_service import search_query

        providers = _build_providers(scope)
        keys = _build_key_pools()
        result = search_query(
            query,
            providers=providers,
            keys=keys,
            budget_seconds=settings.search_budget_seconds,
            topic=topic,
            max_results=max_results,
            end_date=end_date,
            filter_by_published_date=filter_by_published_date,
        )
        if result.outcome == "error":
            raise RuntimeError(f"all search providers failed: {result.provider_errors}")
        # 评审 N 修订：任一 key 池全冷却 fail-open → 记 HIGH 告警（观测性承诺落地）
        for pool in keys.values():
            if pool.circuit_open:
                logger.warning(
                    "search_provider_circuit_open provider=%s errors=%s",
                    result.provider,
                    result.provider_errors,
                )
                break
        out: dict[str, object] = {
            "results": [
                {
                    "title": h.title,
                    "content": h.content,
                    "url": h.url or "",
                    # 加性键：不支持发布时间的 provider（doubao/anysearch）恒为 None
                    "published_at": h.published_at.isoformat() if h.published_at else None,
                }
                for h in result.hits
            ],
            "provider": result.provider,
            "outcome": result.outcome,
        }
        return out


def _build_providers(scope: str | None = None) -> list[SearchProvider]:
    # SEARCH_ENABLED_PROVIDERS 同时控制启停与顺序（2026-08-24）；
    # 空值默认按 tavily→doubao→anysearch 保底（与历史链序一致）。
    # dict.fromkeys 保持顺序并去重重复配置项（2026-08-24 复审加固）。
    configured = list(
        dict.fromkeys(
            p.strip() for p in (settings.search_enabled_providers or "").split(",") if p.strip()
        )
    ) or ["tavily", "doubao", "anysearch"]
    chain: list[SearchProvider] = []
    for name in configured:
        if name == "tavily" and (settings.tavily_api_key or settings.tavily_api_keys):
            chain.append(TavilyClientProvider())
        elif name == "doubao" and (settings.doubao_api_key or settings.doubao_api_keys):
            chain.append(DoubaoProvider())
        elif name == "anysearch" and (settings.anysearch_api_key or settings.anysearch_api_keys):
            chain.append(AnySearchProvider())
    if not chain:
        chain.append(TavilyClientProvider())  # 配置缺失时保底主源
    order = _SCOPE_ORDER.get(scope or "")
    if order and len(chain) > 1:
        # 稳定排序：不在该 scope 顺序表里的 provider 排到最后（正常不会出现）
        chain.sort(key=lambda p: order.index(p.name) if p.name in order else len(order))
    return chain


def _build_key_pools() -> dict[str, KeyPool]:
    """构建/复用模块级 KeyPool 缓存。

    KeyPool.__init__ 已过滤空串，get_*_keys 已 strip/过滤空值，
    因此缓存键 tuple 天然干净。
    """
    pools: dict[str, KeyPool] = {}
    for name, keys in (
        ("tavily", settings.get_tavily_keys()),
        ("doubao", settings.get_doubao_keys()),
        ("anysearch", settings.get_anysearch_keys()),
    ):
        if not keys:
            continue
        cache_key = (name, tuple(keys))
        pool = _KEY_POOL_CACHE.get(cache_key)
        if pool is None:
            pool = KeyPool(list(keys))
            _KEY_POOL_CACHE[cache_key] = pool
        pools[name] = pool
    return pools
