"""非 Tavily 的搜索引擎 Provider — 把外部 API 结果归一到 SearchResult/_Hit。

Doubao 走火山引擎 search-infinity Global 版 /search_api/global_search（Bearer），
AnySearch 走 https://api.anysearch.com/v1/search（Bearer，每日 1000 次、finance 垂直域）。
429/401 抛 RateLimited（触发固定窗口冷却）。Tavily 的 provider 在
services/tavily.py 内（需保住 conftest 对 TavilyClient 的 patch 目标）。
"""

import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx

from aistock_agent.tools.data.search_service import ProviderName, RateLimited, SearchResult, _Hit

_ANYSEARCH_ENDPOINT = "https://api.anysearch.com/v1/search"
_SHANGHAI = ZoneInfo("Asia/Shanghai")

# AnySearch 在每条结果 content 末尾附加 ``date: ...`` 元数据（2026-12-01 官方 API
# 实测：``Oct 12, 2026`` / ``Nov 30, 2026`` / ``5 days ago``）。只认这个锚点：
# 正文里提到的历史日期不等于发布时间，误判会让 as_of 之后发布的稿件混进 PIT
# 证据（前视偏差）。解析不到 → None，由研究层严格 PIT 账本剔除。
_ANYSEARCH_DATE_FIELD_RE = re.compile(r"date:\s*([^\n]{1,40})", re.IGNORECASE)
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "sept": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_ABS_DATE_RE = re.compile(r"^([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s*(\d{4})$")
_ISO_DATE_RE = re.compile(r"^(20\d{2})-(\d{1,2})-(\d{1,2})(?:[ T](\d{2}):(\d{2}))?$")
_REL_DATE_RE = re.compile(r"^(\d+)\s+(minute|minutes|hour|hours|day|days)\s+ago$", re.IGNORECASE)


def _parse_anysearch_published_at(content: str, *, now: datetime | None = None) -> datetime | None:
    """解析 AnySearch 结果 ``content`` 末尾的 ``date:`` 元数据。

    精度处理（严格 PIT 保守口径）：只知道到天 → 取上海当日 23:59:59，否则等于
    假装「当天 00:00 就拿得到」，收盘后发布的稿件会被误放行。相对时间
    （``N days ago``）按调用时刻换算；补跑历史日期时算出的时间会晚于 as_of，
    仍会被账本剔除（安全失败）。
    """
    if not content:
        return None
    matches = _ANYSEARCH_DATE_FIELD_RE.findall(content)
    if not matches:
        return None
    # 元数据在末尾；正文出现 "date: ..." 的概率极低，取最后一个更稳
    raw = matches[-1].strip().rstrip(".")

    m = _ABS_DATE_RE.match(raw)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        if month is None:
            return None
        try:
            return datetime(int(m.group(3)), month, int(m.group(2)), 23, 59, 59, tzinfo=_SHANGHAI)
        except ValueError:
            return None

    m = _ISO_DATE_RE.match(raw)
    if m:
        try:
            if m.group(4):
                return datetime(
                    int(m.group(1)),
                    int(m.group(2)),
                    int(m.group(3)),
                    int(m.group(4)),
                    int(m.group(5)),
                    tzinfo=_SHANGHAI,
                )
            return datetime(
                int(m.group(1)), int(m.group(2)), int(m.group(3)), 23, 59, 59, tzinfo=_SHANGHAI
            )
        except ValueError:
            return None

    m = _REL_DATE_RE.match(raw)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        base = now or datetime.now(UTC)
        if unit.startswith("minute"):
            return base - timedelta(minutes=amount)
        if unit.startswith("hour"):
            return base - timedelta(hours=amount)
        return base - timedelta(days=amount)

    return None


class AnySearchProvider:
    """AnySearch（anysearch.com）— 每日 1000 次日更、中文友好、finance 垂直域。

    走 `POST /v1/search`，鉴权 `Authorization: Bearer <key>`（API 本身支持无 key
    匿名调用、限流更低；但链路惰性注册要求配置 ANYSEARCH_API_KEY(S) 才会入链，
    故匿名模式在链上不可达）。body: `{query, max_results, domain:"finance",
    content_types:["web","news"], zone:"cn"}`（finance 垂直域 + cn 区，适配 A 股）。
    返回每结果含 snippet/content。429/401 → RateLimited；其余非 2xx → raise。
    """

    name: ProviderName = "anysearch"
    # 发布时间能力：结果 content 末尾带 ``date: ...`` 元数据（2026-12-01 官方 API
    # 实测），解析后填 _Hit.published_at。注意这不是服务端时间过滤——请求层无法
    # 下推 as-of 窗口；晚于 as_of / 无 date 的结果仍由研究层严格 PIT 账本剔除。
    # 声明 True 后，带窗口的检索不再跳过本 provider（Tavily 故障时可接管）。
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
        # as-of 参数在请求层不生效（general 搜索无时间过滤参数）；发布时间由
        # ``_parse_anysearch_published_at`` 从结果 content 的 date 元数据解析。
        headers = {
            "Authorization": f"Bearer {api_key}" if api_key else "",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "max_results": max_results,
            "domain": "finance",
            "content_types": ["web", "news"],
            "zone": "cn",
        }
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(_ANYSEARCH_ENDPOINT, headers=headers, json=payload)
        if resp.status_code in (401, 429):
            raise RateLimited(f"{resp.status_code}: {resp.text[:80]}")
        resp.raise_for_status()
        data = resp.json()
        # 真实 API 返回 {code,message,data:{results:[...]}} 双层结构；旧实现只取
        # 顶层 results 后把 data 字典当 list 遍历键名，导致 hits 恒空（2026-08-28
        # 服务器实测：anysearch 搜索全空、触发熔断、快照新闻证据缺失）。
        # 兼容两层：顶层 results 优先，否则取 data.results。
        items = data.get("results") if isinstance(data, dict) else None
        if not isinstance(items, list) and isinstance(data, dict):
            inner = data.get("data")
            items = inner.get("results") if isinstance(inner, dict) else None
        hits: list[_Hit] = []
        for it in items or []:
            if not isinstance(it, dict):
                continue
            raw_content = str(it.get("content") or "")
            raw_snippet = str(it.get("snippet") or "")
            hits.append(
                _Hit(
                    title=str(it.get("title") or it.get("Title") or "无标题"),
                    # 入账正文仍优先短 snippet（省 token）；date 元数据只在完整
                    # content 末尾，故解析用 raw_content。
                    content=raw_snippet or raw_content,
                    url=it.get("url") or it.get("Url") or it.get("link") or None,
                    published_at=_parse_anysearch_published_at(raw_content or raw_snippet),
                )
            )
        return SearchResult(
            provider="anysearch",
            hits=hits,
            outcome="empty" if not hits else "ok",
        )


class DoubaoProvider:
    """豆包搜索（火山引擎 search-infinity）— 中文/全球搜索兜底。

    走 Global 版 `POST /search_api/global_search`，响应字段已核准：
    `Result.Documents[].Title/Url/Snippet[].Text`。Custom 版 `web_search`
    响应字段未在当前文档核对，留作后续切换点。免费额度=火山账号每月 500 次
    （每月 1 日重置、优先消耗），另有订阅套餐（轻量 1000 次/月、每日限 50 次）。
    429/401 → RateLimited；接口层 Error → RuntimeError。
    """

    name: ProviderName = "doubao"
    # 未核实到发布时间字段 → 声明不具备 PIT 能力（带 as-of 窗口的检索会跳过它）
    supports_publish_time = False
    _ENDPOINT = "https://open.feedcoopapi.com/search_api/global_search"
    _AUTH = "Bearer"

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
        # 本 provider 不支持按发布时间过滤（无 published_date 字段）：
        # 接受 as-of 参数但不生效，hits 的 published_at 恒为 None。
        # 严格 PIT 下这类结果不会被入账（见 research/on_demand_search.py）。
        headers = {"Authorization": f"{self._AUTH} {api_key}", "Content-Type": "application/json"}
        payload = {"Query": query, "DocCount": max(max_results, 1), "MaxSnippetLength": 500}
        with httpx.Client(timeout=8.0) as client:
            resp = client.post(self._ENDPOINT, headers=headers, json=payload)
        if resp.status_code in (401, 429):
            raise RateLimited(f"{resp.status_code}: {resp.text[:80]}")
        resp.raise_for_status()
        data = resp.json()
        meta = data.get("ResponseMetadata") if isinstance(data, dict) else None
        if isinstance(meta, dict) and meta.get("Error"):
            raise RuntimeError(f"doubao error: {meta['Error']}")
        result_obj = data.get("Result") if isinstance(data, dict) else None
        docs = result_obj.get("Documents") if isinstance(result_obj, dict) else []
        hits: list[_Hit] = []
        for d in docs or []:
            if not isinstance(d, dict):
                continue
            snippets = d.get("Snippet") or []
            text = ""
            for s in snippets:
                if isinstance(s, dict) and s.get("Type") == "text":
                    text = str(s.get("Text") or "")
                    break
            hits.append(
                _Hit(title=str(d.get("Title", "无标题")), content=text, url=d.get("Url") or None)
            )
        return SearchResult(
            provider="doubao",
            hits=hits,
            outcome="empty" if not hits else "ok",
        )
