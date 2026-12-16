"""数据客户端 — httpx AsyncClient → Node.js /internal/* API

Python 服务不拥有 A 股数据，通过回调 Node.js 获取。
httpx.AsyncClient 由 ``HttpClientPool`` 全局复用（lifespan 管理）。
"""

import asyncio
import json
import time
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, cast
from urllib.parse import quote, urlencode

import httpx
import structlog

from aistock_agent.common.http_client import HttpClientPool
from aistock_agent.config import settings
from aistock_agent.memory.cache.redis_pool import RedisPool

logger = structlog.get_logger()


@dataclass(frozen=True)
class ReviewReportReadResult:
    """市场复盘工件读取结果，仅供 trace_loader 使用。"""

    status: Literal["found", "not_found", "unavailable"]
    report: dict[str, object] | None = None


HotBurstReadStatus = Literal["available", "empty", "unavailable"]


@dataclass(frozen=True)
class HotBurstReadResult:
    """机构调研热门股读取结果，区分正常空结果与数据源不可用。"""

    status: HotBurstReadStatus
    data: dict[str, object] | None = None


IndustryChainStatus = Literal[
    "found",
    "not_found",
    "authentication_failed",
    "upstream_failed",
    "timeout",
    "request_failed",
    "invalid_response",
]


@dataclass(frozen=True)
class IndustryChainReadResult:
    """IndustryKG 行业链读取结果，保留失败原因供工具层展示。"""

    status: IndustryChainStatus
    data: dict[str, object] | None = None
    source: str | None = None


def _is_valid_industry_node(
    node: object, *, requires_leading_stocks: bool = False
) -> bool:
    """验证 IndustryKG 节点的最小交付契约。"""
    if not isinstance(node, dict):
        return False

    industry_id = node.get("id")
    name = node.get("name")
    if not (
        isinstance(industry_id, str)
        and industry_id.strip()
        and isinstance(name, str)
        and name.strip()
    ):
        return False

    return not requires_leading_stocks or isinstance(node.get("leadingStocks"), list)


class NodeApiClient:
    """Node.js 内部 API 客户端"""

    #: 行情快照接口的专用超时：服务器实测 10.3~11.5s，默认 10s 会稳定超时
    #: 并让 V4 把「数据已就绪」误判成缺失（2026-11-27 实测）。
    _MARKET_SNAPSHOT_TIMEOUT_S = 30.0
    #: quick snapshot 专用超时：该接口要逐股拉腾讯全市场行情算宽度，2026-11-30
    #: 实测 34.9s（两次）。沿用 10s 默认会让 15:30 review_quick 稳定失败
    #: （日志 run_review_snapshot_failed，间隔恰好 10s），故单独放宽到 120s。
    _QUICK_SNAPSHOT_TIMEOUT_S = 120.0
    #: 盘中板块快照（/internal/market/sectors）：include_breadth 时同样要逐股拉
    #: 全市场宽度，实测稳定 ~31.7s。沿用连接池默认 10s 会必然超时，让 12:25 归档
    #: 落成空样本、midday 卡标「盘中数据不可用」（2026-11-30 实证，spec §3.2）。
    _INTRADAY_SECTORS_TIMEOUT_S = 60.0
    #: 财联社当日电报要按日期分页回放（limit=200 实测数十秒），10s 默认超时会
    #: 让 V4 把「当日有新闻」误判成缺失；与快照同档 30s。
    _NEWS_TELEGRAPH_TIMEOUT_S = 30.0

    def __init__(self) -> None:
        self._base_url = settings.node_api_base_url.rstrip("/")
        self._token = settings.internal_api_token
        self._fear_greed_cache: dict[str, object] | None = None

    async def _get_dict(
        self, path: str, *, timeout: float | None = None
    ) -> dict[str, object] | None:
        """GET 并只保留 dict 形态的 data（行情快照专用超时入口）。"""
        data = await self._request(path, timeout=timeout)
        return data if isinstance(data, dict) else None

    async def get(self, path: str) -> dict[str, object] | None:
        """GET 请求 Node.js 内部 API

        Args:
            path: 路径，如 /internal/quote/600519

        Returns:
            业务数据（已解包 `data` 字段）；请求失败或业务码非 200 返回 None。
            仅返回 dict 类型——Node.js ``data`` 为列表时返回 None，
            列表端点请用 :meth:`get_list`。
        """
        data = await self._request(path)
        return data if isinstance(data, dict) else None

    async def get_list(self, path: str) -> list[dict[str, object]] | None:
        """GET 请求 Node.js 内部 API（列表型端点）

        部分接口（如 ``/internal/monitor/:symbol``、``/internal/graph/concepts``）
        的 ``data`` 字段是数组而非对象，``get`` 会因 ``isinstance(data, dict)``
        判否返回 None。本方法专门解包列表型响应。

        Args:
            path: 路径，如 /internal/monitor/600519

        Returns:
            业务数据列表；请求失败、业务码非 200 或 data 非列表返回 None
        """
        data = await self._request(path)
        if isinstance(data, list):
            return [item for item in data if isinstance(item, dict)]
        return None

    async def get_hot_burst_data(self, path: str) -> HotBurstReadResult:
        """读取热门机构调研数据，保留成功空结果与读取失败的语义差异。"""
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token}

        try:
            client = await HttpClientPool.get_client()
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("code") != 200:
                logger.error("hot_burst_read_invalid_response", url=url)
                return HotBurstReadResult("unavailable")

            data = payload.get("data")
            if data is None:
                return HotBurstReadResult("empty")
            if not isinstance(data, dict):
                logger.error("hot_burst_read_invalid_data", url=url)
                return HotBurstReadResult("unavailable")
            return HotBurstReadResult("available", data)
        except httpx.HTTPStatusError as exc:
            logger.error(
                "hot_burst_read_http_error",
                url=url,
                status=exc.response.status_code,
            )
        except httpx.RequestError as exc:
            logger.error("hot_burst_read_request_error", url=url, error=str(exc))
        except Exception as exc:
            logger.error("hot_burst_read_unexpected_error", url=url, error=str(exc))

        return HotBurstReadResult("unavailable")

    async def post(
        self,
        path: str,
        body: dict[str, object],
        *,
        timeout: float | None = None,
        error_out: dict[str, object] | None = None,
    ) -> dict[str, object] | None:
        """POST 请求 Node.js 内部 API

        Args:
            path: 路径，如 /internal/analysis-reports
            body: JSON 请求体
            error_out: 可选出参——失败时写入 ``{"stage": ..., "detail": ...}``，供调用方把
                **真实原因**并入自己的告警。为什么需要（2026-09-18，R17 遗留）：本方法吞错
                返回 None，真实原因只在 `node_api_post_business_error` / `node_api_post_http_error`
                那几条**独立**日志里 → `attribution_chain.save_failed` 文案笼统，生产排障必须
                交叉 grep。**仅在失败时写入**（成功路径保持空 dict）。

        Returns:
            业务数据（已解包 data 字段）；请求失败或业务码非 0/200/201 返回 None。
            仅返回 dict 类型——Node.js ``data`` 为列表时返回 None。
        """
        data = await self._post_request(path, body, timeout=timeout, error_out=error_out)
        if isinstance(data, dict):
            return data
        if error_out is not None and data is not None:
            error_out["stage"] = "data_not_dict"
            error_out["detail"] = f"data 为 {type(data).__name__}（按契约应为 dict）"
        return None

    async def semantic_search_industries(
        self, embedding: list[float], threshold: float = 0.7, limit: int = 5
    ) -> list[dict[str, object]]:
        """pgvector 语义搜索行业（事件传导 Step 3 首层行业定位）

        调用 Node.js /internal/industries/semantic-search，
        在 industry_embeddings 表中做 cosine similarity 搜索。

        Args:
            embedding: 1536 维查询向量（OpenAI text-embedding-3-small）
            threshold: 相似度阈值 (0-1)，默认 0.7
            limit: 返回数量上限，默认 5

        Returns:
            匹配行业列表 [{code, name, similarity}]，失败返回空列表
        """
        data = await self.post("/internal/industries/semantic-search", {
            "embedding": embedding,
            "threshold": threshold,
            "limit": limit,
        })
        industries = data.get("industries") if data else None
        if isinstance(industries, list):
            return [item for item in industries if isinstance(item, dict)]
        return []

    async def _post_request(
        self,
        path: str,
        body: dict[str, object],
        *,
        timeout: float | None = None,
        error_out: dict[str, object] | None = None,
    ) -> object | None:
        """POST 请求 Node.js 内部 API，返回解包后的 data 字段。

        ``post`` 的共享实现：统一处理 HTTP 错误、业务码校验、payload 解包。
        `error_out`：失败分支写入 `{"stage", "detail"}`（成功不写），供调用方合并告警原因。
        """
        url = f"{self._base_url}{path}"
        headers = {
            "X-Internal-Token": self._token,
            "Content-Type": "application/json",
        }

        def _mark(stage: str, detail: str) -> None:
            """把失败原因写进出参（未传 error_out 时是 no-op）。"""
            if error_out is not None:
                error_out["stage"] = stage
                error_out["detail"] = detail

        try:
            client = await HttpClientPool.get_client()
            if timeout is None:
                resp = await client.post(url, json=body, headers=headers)
            else:
                resp = await client.post(url, json=body, headers=headers, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()

            if not isinstance(payload, dict):
                logger.error(
                    "node_api_post_unexpected_payload",
                    url=url,
                    payload=str(payload)[:200],
                )
                _mark("unexpected_payload", f"payload 非 dict：{str(payload)[:200]}")
                return None
            if payload.get("code") not in (0, 200, 201):
                logger.error("node_api_post_business_error", url=url, code=payload.get("code"),
                             message=payload.get("message"))
                _mark(
                    "business_error",
                    f"code={payload.get('code')} message={payload.get('message')}",
                )
                return None
            return payload.get("data")
        except httpx.HTTPStatusError as e:
            logger.error(
                "node_api_post_http_error",
                url=url,
                status=e.response.status_code,
                response_body=e.response.text[:500],
            )
            _mark(
                "http_error",
                f"status={e.response.status_code} body={e.response.text[:200]}",
            )
        except httpx.RequestError as e:
            logger.error("node_api_post_request_error", url=url, error=str(e))
            _mark("request_error", str(e))
        except Exception as e:
            logger.error("node_api_post_unexpected_error", url=url, error=str(e))
            _mark("unexpected_error", str(e))

        return None

    async def delete(
        self, path: str, body: dict[str, object] | None = None
    ) -> dict[str, object] | None:
        """DELETE 请求 Node.js 内部 API

        Args:
            path: 路径，如 /internal/analysis-reports/cleanup
            body: 可选 JSON 请求体（如按 (event_date,title) 删行，裁决 C2 G3）。
                None 时行为与历史保持完全一致（不携带请求体，向后兼容既有调用方，
                如 analysis-reports cleanup）；非 None 时携带 json body 与 Content-Type。

        Returns:
            业务数据（已解包 `data` 字段）；请求失败返回 None。
        """
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token}
        if body is not None:
            headers["Content-Type"] = "application/json"

        try:
            client = await HttpClientPool.get_client()
            if body is None:
                resp = await client.delete(url, headers=headers)
            else:
                # httpx 的 delete() 无 json= 参数（传则 TypeError）；接收端 app-api
                # DELETE /internal/calendar/events 读 req.body → 用 request() 承载 JSON body。
                resp = await client.request("DELETE", url, json=body, headers=headers)
            resp.raise_for_status()
            payload = resp.json()

            if not isinstance(payload, dict):
                return None
            # 对 0/200 双认：跨仓信封对齐（app-api DELETE /internal/calendar/events
            # 返回 {code:0,data:{deleted}}；memory 教训 #59——信封 code 两端不对齐
            # 会致生产恒降级），风格对齐 _post_request 的 code not in (0, 200, 201)。
            if payload.get("code") not in (0, 200):
                logger.error("node_api_delete_error", url=url, code=payload.get("code"))
                return None
            return payload.get("data") if isinstance(payload.get("data"), dict) else None
        except httpx.HTTPStatusError as e:
            logger.error("node_api_delete_http_error", url=url, status=e.response.status_code)
        except httpx.RequestError as e:
            logger.error("node_api_delete_request_error", url=url, error=str(e))
        except Exception as e:
            logger.error("node_api_delete_unexpected_error", url=url, error=str(e))

        return None

    async def patch(self, path: str, body: dict[str, object]) -> dict[str, object] | None:
        """PATCH Node 内部 API，并返回已解包的对象 data。"""
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token, "Content-Type": "application/json"}
        try:
            client = await HttpClientPool.get_client()
            response = await client.patch(url, json=body, headers=headers)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or payload.get("code") != 200:
                logger.error("node_api_patch_business_error", url=url)
                return None
            data = payload.get("data")
            return data if isinstance(data, dict) else None
        except httpx.HTTPStatusError as exc:
            logger.error("node_api_patch_http_error", url=url, status=exc.response.status_code)
        except httpx.RequestError as exc:
            logger.error("node_api_patch_request_error", url=url, error=str(exc))
        except Exception as exc:
            logger.error("node_api_patch_unexpected_error", url=url, error=str(exc))
        return None

    async def _request(
        self, path: str, *, timeout: float | None = None
    ) -> object | None:
        """GET 请求 Node.js 内部 API，返回解包后的 data 字段（dict/list/标量）。

        ``get`` / ``get_list`` 的共享实现：统一处理 HTTP 错误、业务码校验、
        payload 解包。返回原始 ``data``（可能为 dict / list / None），
        由调用方按需做类型收敛。

        ``timeout`` 为空时沿用连接池默认超时（10s）；行情快照类接口实测
        10.3~11.5s，必须显式放宽，否则会被默认超时截断成「数据缺失」。
        """
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token}

        try:
            client = await HttpClientPool.get_client()
            if timeout is None:
                resp = await client.get(url, headers=headers)
            else:
                resp = await client.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            payload = resp.json()

            # Node.js 约定返回 { code: 200, data: {...} }，解包 data 字段
            if not isinstance(payload, dict):
                logger.error("node_api_unexpected_payload", url=url, payload=str(payload)[:200])
                return None
            if payload.get("code") != 200:
                logger.error("node_api_business_error", url=url, code=payload.get("code"),
                             message=payload.get("message"))
                return None
            return payload.get("data")
        except httpx.HTTPStatusError as e:
            logger.error("node_api_http_error", url=url, status=e.response.status_code)
        except httpx.RequestError as e:
            logger.error("node_api_request_error", url=url, error=str(e))
        except Exception as e:
            logger.error("node_api_unexpected_error", url=url, error=str(e))

        return None

    # ─── Agent 分析报告持久化 ───

    async def save_analysis_report(
        self,
        report_type: str,
        report_date: str,
        content: object,
        user_id: str | None = None,
        data_source: str | None = None,
        status: str = "completed",
        generation_time_ms: int | None = None,
        model_version: str | None = None,
        error_message: str | None = None,
        update_cache: bool = True,  # P2：chat_analysis 传 False（公共列表排除，D15）
    ) -> dict[str, object] | None:
        """持久化 Agent 分析报告（upsert）

        Args:
            report_type: 报告类型 (morning/wind_leader/hot_burst/review/stock/alert/iterate)
            report_date: 报告日期 (YYYY-MM-DD)
            content: 报告内容（任意 JSON 可序列化对象）
            user_id: 用户ID（公共报告为 None）
            data_source: 数据源
            status: 状态 (completed/failed)
            generation_time_ms: 生成耗时(毫秒)
            model_version: 模型版本
            error_message: 错误信息
            update_cache: 是否同步写 Python report_cache（前端公共报告列表）。
                默认 True 保持既有行为；chat_analysis 传 False（不进公共列表，D15 覆盖语义）。

        Returns:
            Node.js 返回的 { id, report_type, report_date, created_at } 或 None
        """
        payload: dict[str, object] = {
            "report_type": report_type,
            "report_date": report_date,
            "content": content,
            "status": status,
        }
        if user_id is not None:
            payload["user_id"] = user_id
        if data_source is not None:
            payload["data_source"] = data_source
        if generation_time_ms is not None:
            payload["generation_time_ms"] = generation_time_ms
        if model_version is not None:
            payload["model_version"] = model_version
        if error_message is not None:
            payload["error_message"] = error_message

        result = await self.post("/internal/analysis-reports", payload)
        # 同步写入内存缓存（前端报告列表查询用）；chat_analysis 不进公共列表（D15 排除）
        if update_cache:
            try:
                from aistock_agent.memory.cache.report_cache import set_report  # noqa: PLC0415
                set_report(report_type, report_date, payload)
            except Exception:
                pass
        if result:
            logger.info(
                "analysis_report_saved",
                report_type=report_type,
                report_date=report_date,
                user_id=user_id,
            )
        return result

    # ---------- 节奏大师（rhythm_master）----------

    async def get_calendar_events(
        self, date_from: str, date_to: str, *, importance: str | None = None
    ) -> list[dict[str, object]] | None:
        """GET /internal/calendar/events（L1 交割日 + market_calendar_events 合并窗口）。

        importance 可选：非 None 时追加 &importance= 过滤（预期差 job 读昨日 high
        事件用，分析窗不覆盖昨日、须单独查询，spec §5.11）。
        """
        url = f"/internal/calendar/events?dateFrom={date_from}&dateTo={date_to}"
        if importance:
            url += f"&importance={importance}"
        resp = await self._request(url)
        if not isinstance(resp, dict):
            return None
        events = resp.get("events")
        return events if isinstance(events, list) else None

    async def get_economic_calendar(
        self,
        date_from: str,
        date_to: str,
        *,
        importance_min: int | None = None,
    ) -> list[dict[str, object]] | None:
        """GET /internal/calendar/economic（044 迁移 economic_calendar 表）。

        **经济日历预告**，与 ``get_calendar_events``（L1 交割日/market_calendar_events）
        是两张不同的表，不可互换。返回行字段：
        ``{id, event_key, title_raw, country, importance, event_date,
        time_precision, event_time, timezone, source}``。

        ``importance_min`` 可选（1-5）：传了只返回 >= 该级别的事件。
        失败/超时返回 None，由调用方按「无日历」降级，绝不编造事件。
        """
        url = f"/internal/calendar/economic?dateFrom={date_from}&dateTo={date_to}"
        if importance_min is not None:
            url += f"&importanceMin={importance_min}"
        resp = await self._request(url)
        if not isinstance(resp, dict):
            return None
        events = resp.get("events")
        return events if isinstance(events, list) else None

    async def get_news_telegraph(
        self, date_iso: str, *, limit: int = 200
    ) -> dict[str, object] | None:
        """GET /internal/news/telegraph — 指定交易日的财联社全量电报。

        返回 `{date, items: [{id,title,content,time,timestamp}], total, degraded}`；
        供 V4 市场溯源在快照阶段预取新闻底稿（P26）。失败/超时返回 None，
        由调用方记录缺失，绝不编造新闻。
        """
        return await self._get_dict(
            f"/internal/news/telegraph?date={date_iso}&limit={limit}",
            timeout=self._NEWS_TELEGRAPH_TIMEOUT_S,
        )

    async def get_macro_expectation_pit(
        self, indicator: str, period: str, cutoff: datetime
    ) -> dict[str, object] | None:
        """GET /internal/macro/expectation-pit — 宏观预期 PIT 台账（V1-M1）。

        ``cutoff`` **必填且必须带时区**：Node 侧刻意不设默认值，默认「现在」会让
        回放偷偷前视。裸 datetime 直接拒绝，避免隐式本地时区把截面挪几个小时。

        失败返回 ``None``，由调用方把 Q3 记为 insufficient —— 观测缺失时**不编造**。
        """
        if cutoff.tzinfo is None or cutoff.tzinfo.utcoffset(cutoff) is None:
            raise ValueError("cutoff 必须带时区（不接受裸 datetime）")
        query = urlencode(
            {"indicator": indicator, "period": period, "cutoff": cutoff.isoformat()}
        )
        return await self._get_dict(f"/internal/macro/expectation-pit?{query}")

    async def post_calendar_event(self, body: dict[str, object]) -> dict[str, object] | None:
        """POST /internal/calendar/events（L3 前瞻解析产物 upsert，§4.4/§4.8 C1）。

        body 可含 result/result_source/result_attempted_at（Task 4 后 app-api 接受）。
        """
        result = await self._post_request("/internal/calendar/events", body)
        return result if isinstance(result, dict) else None

    async def delete_calendar_event(self, event_date: str, title: str) -> bool:
        """DELETE /internal/calendar/events — 按 (event_date,title) 删行（裁决 C2 G3）。

        供候选 rejected 清场 / 种子删除；返回 False 表示不存在或删除失败（幂等）。
        """
        # 注意：self.delete() 已解包信封、只返回 data（即 {deleted: ...}），
        # 故此处**不能**再取一层 "data"——曾因多取一层导致恒返回 False，
        # 使 forward_events 的「候选 rejected 清场」计数恒为 0。
        result = await self.delete(
            "/internal/calendar/events", {"event_date": event_date, "title": title}
        )
        if not isinstance(result, dict):
            return False
        return bool(result.get("deleted"))

    async def post_event_entity(self, body: dict[str, object]) -> dict[str, object] | None:
        """POST /internal/event-entities（Event Entity 物化，spec §10.2）。

        权威 event_id 由 app-api 生成；本方法失败返回 None（调用方降级跳过，
        不阻断抓取/传导主链路）。body 契约见方案实施计划 Global Constraints 接口先决依赖。
        """
        result = await self._post_request("/internal/event-entities", body)
        return result if isinstance(result, dict) else None

    async def get_event_entities(
        self, params: dict[str, str] | None = None
    ) -> list[dict[str, object]] | None:
        """GET /internal/event-entities（status/日期过滤查询，spec §10.2）。"""
        query = "&".join(f"{k}={v}" for k, v in (params or {}).items())
        path = "/internal/event-entities" + (f"?{query}" if query else "")
        result = await self.get(path)
        if isinstance(result, dict) and isinstance(result.get("items"), list):
            return cast(list[dict[str, object]], result["items"])
        return None

    async def get_rhythm_report(
        self, target_date: str, refresh_slot: str
    ) -> dict[str, object] | None:
        """GET /internal/analysis-reports/rhythm_master/{date}/{slot}

        调用方：① `rhythm_verification.run_once`（命中率验证）；②
        `rhythm_master._compose_card`（morning/midday 读 `slot="after_close"`
        的上游卡以沿用仓位，2026-09-14 P0-2）。
        """
        result = await self._request(
            f"/internal/analysis-reports/rhythm_master/{target_date}/{refresh_slot}"
        )
        return result if isinstance(result, dict) else None

    async def get_fear_greed(self) -> dict[str, object] | None:
        """GET /internal/fear-greed 只读镜像（契约 #1）；TTL 1h 快照缓存（C 类决策）。"""
        now = time.time()
        cached = getattr(self, "_fear_greed_cache", None)
        if isinstance(cached, dict):
            ts = cached.get("ts")
            if isinstance(ts, int | float) and now - ts < 3600:
                value = cached.get("value")
                return value if isinstance(value, dict) else None
        result = await self._request("/internal/fear-greed")
        value = result if isinstance(result, dict) else None
        self._fear_greed_cache = {"ts": now, "value": value}
        return value

    async def save_token_usage(
        self,
        *,
        user_id: str,
        session_id: str | None,
        prompt_tokens: int,
        completion_tokens: int,
        total_tokens: int,
        question: str | None = None,
    ) -> dict[str, object] | None:
        """记录一次对话 token 用量（P10 线 2，ws.py 计费回调）。

        与 save_analysis_report 同模式：``post`` 已吞异常返回 None，
        调用方再包一层 try/except 记日志即可——落库失败不阻断对话
        （"永不 500"铁律）。

        Returns:
            Node 返回的 {id} 或 None（失败）。
        """
        payload: dict[str, object] = {
            "user_id": user_id,
            "session_id": session_id,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "question": question,
        }
        result = await self.post("/internal/usage/records", payload)
        if result:
            logger.info(
                "token_usage.saved",
                user_id=user_id,
                session_id=session_id,
                total_tokens=total_tokens,
            )
        return result

    async def put(self, path: str, body: dict[str, object]) -> dict[str, object] | None:
        """PUT Node 内部 API，并返回已解包的对象 data。

        D4（2026-09-03）：与 post/patch/delete 不同，put 仅用于预测验证回写，调用方
        （run_once/backfill）依赖异常感知真实写失败以正确计数与告警——HTTP/请求/业务
        失败一律**抛出**，不再吞错返回 None（吞 5xx 曾致 updated 虚增、D1 生产被静默）。
        """
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token, "Content-Type": "application/json"}
        try:
            client = await HttpClientPool.get_client()
            response = await client.put(url, json=body, headers=headers)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPStatusError, httpx.RequestError):
            raise  # 让调用方 try/except 感知回写失败
        except Exception as exc:
            raise RuntimeError(f"node_api_put_unexpected_error url={url}: {exc}") from exc
        if not isinstance(payload, dict) or payload.get("code") != 200:
            code = payload.get("code") if isinstance(payload, dict) else "?"
            raise RuntimeError(f"node_api_put_business_error url={url} code={code}")
        data = payload.get("data")
        return data if isinstance(data, dict) else None

    # ─── 预测能力落库与验证（大盘溯源预测 → prediction_records）───

    async def save_prediction(self, payload: dict[str, object]) -> dict[str, object] | None:
        """持久化预测记录（POST /internal/predictions）。

        与 save_analysis_report 同模式：``post`` 已吞异常返回 None，
        调用方再包 try/except——落库失败不阻断溯源报告（"永不 500"）。
        """
        result = await self.post("/internal/predictions", payload)
        if result:
            logger.info(
                "prediction.saved",
                source_type=payload.get("source_type"),
                source_id=payload.get("source_id"),
            )
        return result

    async def list_pending_predictions(
        self, limit: int = 200, before_id: int | None = None
    ) -> list[dict[str, object]]:
        """读取 pending 预测记录（游标分页，H8：防全量扫描）。

        before_id：只取 id < before_id 的记录（按 id 倒序）；None 取最新一批。"""
        path = f"/internal/predictions?status=pending&limit={limit}"
        if before_id is not None:
            path += f"&before_id={before_id}"
        return await self.get_list(path) or []

    async def list_verified_predictions(self, limit: int = 500) -> list[dict[str, object]]:
        """读取已验证预测记录（统计出口 D3，GET /internal/predictions?status=verified）。"""
        return await self.get_list(f"/internal/predictions?status=verified&limit={limit}") or []

    async def list_all_predictions(self, limit: int = 200) -> list[dict[str, object]]:
        """D3（2026-09-03）：全部预测记录（pending 游标分页 + verified 存量）供档位级扫描。

        Node 判定 status=verified 需 short/mid/long 全档完结（long 到期 2027），画像/统计
        若只读 verified 将数月恒空；画像数据源改为扫全部记录中含 result 的档位
        （short/mid 到期写入即计入），status 保留全档完结语义，仅消费侧解耦。
        """
        records: list[dict[str, object]] = []
        cursor: int | None = None
        while True:
            batch = await self.list_pending_predictions(limit=limit, before_id=cursor)
            if not batch:
                break
            records.extend(batch)
            last_id = batch[-1].get("id")
            if isinstance(last_id, str) and last_id.isdigit():
                cursor = int(last_id)
            elif isinstance(last_id, int):
                cursor = last_id
            else:
                break
            if len(batch) < limit:
                break
        records.extend(await self.list_verified_predictions(limit=500))
        return records

    async def get_index_kline(
        self, code: str, days: int = 130,
        start_date: str | None = None, end_date: str | None = None,
    ) -> list[dict[str, object]] | None:
        """指数日 K（GET /internal/index/:code/kline）。
        可选区间参数：start_date/end_date 存在时按区间拉取。

        返回 [{trade_date, open, high, low, close, pct_chg, vol, amount}, ...]
        （日期升序，Tushare index_daily；vol=手、amount=千元，缺失为 null，
        2026-09-05 核实修复后接口透传 vol/amount）或 None（接口失败/无数据）。"""
        path = f"/internal/index/{code}/kline?days={days}"
        if start_date is not None:
            path += f"&start_date={start_date}"
        if end_date is not None:
            path += f"&end_date={end_date}"
        result = await self.get(path)
        if isinstance(result, dict) and isinstance(result.get("rows"), list):
            return cast(list[dict[str, object]], result["rows"])
        return None

    async def get_stock_kline(
        self, code: str, days: int = 120,
        start_date: str | None = None, end_date: str | None = None,
    ) -> list[dict[str, object]] | None:
        """个股日 K（GET /internal/quote/:code/kline）。
        可选区间参数：start_date/end_date 存在时按区间过滤（Node 端复用 TushareKlineService）。
        返回 [{trade_date, open, high, low, close, pct_chg, vol, amount}, ...]（日期升序）
        或 None（接口失败/无数据）。"""
        path = f"/internal/quote/{code}/kline?days={days}"
        if start_date is not None:
            path += f"&start_date={start_date}"
        if end_date is not None:
            path += f"&end_date={end_date}"
        result = await self.get(path)
        if isinstance(result, dict) and isinstance(result.get("rows"), list):
            return cast(list[dict[str, object]], result["rows"])
        return None

    # ── 阶段 2：自选股洞察轻量预判（2026-09-03）──

    async def get_quote(self, symbol: str) -> dict[str, object] | None:
        """个股实时行情（GET /internal/quote/:symbol，腾讯中文键字段集；预判盘口输入）。"""
        return await self.get(f"/internal/quote/{symbol}")

    async def get_stock_flow(self, symbol: str) -> dict[str, object] | None:
        """个股主力资金流（GET /internal/flow/:symbol；预判盘口输入，失败降级跳过）。"""
        return await self.get(f"/internal/flow/{symbol}")

    async def get_ths_index_map(self) -> list[dict[str, object]] | None:
        """板块名→885 全表（GET /internal/ths/index-map）。失败/异常返回 None。"""
        result = await self.get("/internal/ths/index-map")
        if isinstance(result, dict) and isinstance(result.get("ts_codes"), list):
            return cast(list[dict[str, object]], result["ts_codes"])
        return None

    async def resolve_ths_name(self, name: str) -> dict[str, object] | None:
        """板块名三级匹配（GET /internal/ths/resolve?name=）。未命中/失败返回 None。"""
        from urllib.parse import quote
        result = await self.get(f"/internal/ths/resolve?name={quote(name)}")
        if isinstance(result, dict):
            return cast(dict[str, object] | None, result.get("matched") or None)
        return None

    async def get_ths_daily_range(
        self, code: str, start: str, end: str,
    ) -> list[dict[str, object]] | None:
        """板块区间日 K（GET /internal/ths/{code}/daily?start&end）。
        返回升序 [{trade_date, pct_chg, close, vol, amount}]（T9 `edb9941` 起透传
        close/vol 供 condition_met 技术位判定；amount 上游 ths_daily 无此字段 → 恒 null，
        缺失为 null 不丢行）。失败/异常返回 None。"""
        result = await self.get(
            # 路由 /internal/ths/:code/daily 硬校验 ^\d{8}$（X1：传 ISO 连字符恒 400，
            # 失败又被 get() 归为 None → 候选取数被误记为"序列不足"）。故在此收口归一。
            f"/internal/ths/{code}/daily"
            f"?start={start.replace('-', '')}&end={end.replace('-', '')}"
        )
        if isinstance(result, dict) and isinstance(result.get("rows"), list):
            return cast(list[dict[str, object]], result["rows"])
        return None

    async def get_attribution_chain(self, date: str) -> dict[str, object] | None:
        """读取当日大盘归因链树（GET /api/agent/attribution-chain/{date}，Task 3.1）。

        路径与信封两点与 /internal/* 惯例不同，均为 Node 侧既定事实（已核对
        `aistock-app-api/src/core/routes/attributionChainRouter.ts:180` + `src/index.ts:164`）：
        ① 该路由挂在 ``/api`` 下（``GET /api/agent/attribution-chain/:date``），base_url
           不含 /api，故路径必须带 /api 前缀（对齐 tools/market_tools.py 的 /api/gb/... 先例）——
           chain 写入路径同理（Task 3.1b 已补为 ``/api/internal/attribution-chain``，此前缺
           /api 前缀导致生产恒 404、链从未落库）；
        ② 响应为**裸体** ``{date, chain|null}``（非 ``{code,data}`` 信封），不能走 self.get
           的信封解包（会恒返回 None）。此处直接发请求并容忍裸体/信封两种形状。

        无链（chain=null / 空对象）与请求失败均返回 None——调用方据 None 省略注入键。
        """
        url = f"{self._base_url}/api/agent/attribution-chain/{date}"
        headers = {"X-Internal-Token": self._token}
        try:
            client = await HttpClientPool.get_client()
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            payload = resp.json()
        except httpx.HTTPStatusError as exc:
            logger.error(
                "attribution_chain_read_http_error", url=url, status=exc.response.status_code
            )
            return None
        except httpx.RequestError as exc:
            logger.error("attribution_chain_read_request_error", url=url, error=str(exc))
            return None
        except Exception as exc:  # noqa: BLE001
            logger.error("attribution_chain_read_unexpected_error", url=url, error=str(exc))
            return None
        if not isinstance(payload, dict):
            logger.error(
                "attribution_chain_read_invalid_payload", url=url, payload=str(payload)[:200]
            )
            return None
        data = payload.get("data") if payload.get("code") == 200 else payload
        chain = data.get("chain") if isinstance(data, dict) else None
        return chain if isinstance(chain, dict) and chain else None

    async def list_predictions(self, source_id: str) -> list[dict[str, object]]:
        """按 source_id 查询预测记录（GET /internal/predictions?source_id=...）。

        供 Python 端"已验证拒覆盖"防御查询（PR-A/T5）：app-api GET
        /internal/predictions 支持 source_id 过滤后，返回该 source_id 下
        的全部记录行；失败/无记录返回空列表（``get_list`` 已吞异常）。
        source_id 形如 ``review:2026-08-14``，冒号为 URL query 安全字符，无需编码。
        """
        return await self.get_list(f"/internal/predictions?source_id={source_id}") or []

    async def list_predictions_strict(self, source_id: str) -> list[dict[str, object]]:
        """按 source_id 查询预测记录，**不吞失败**（fail-closed 入口）。

        与 :meth:`list_predictions` 的区别：后者在请求失败/响应非列表时被
        ``get_list`` 折叠为 ``[]``（"查不到" 与 "无记录" 不可区分）。对
        "已验证拒覆盖 (SPEC S6)" 这类安全防御，把失败当作"无记录"会放行落库，
        进而让 app-api upsert 覆盖已 verified 记录的正文——故此处显式抛出，
        调用方（from-stock-info 端点）据此返回 502 拒绝落库（宁可不写也不覆盖验证结果）。

        Args:
            source_id: 幂等键，如 ``stock_info:300750:2026-10-08``。

        Returns:
            该 source_id 下的全部记录行；**查询失败时抛 ``RuntimeError``**（不返回 None/[]）。
        """
        data = await self.get_list(f"/internal/predictions?source_id={source_id}")
        if data is None:
            raise RuntimeError(f"list_predictions 查询失败（fail-closed）: source_id={source_id}")
        return data

    async def update_prediction_verification(
        self,
        prediction_id: int,
        horizon: str,
        entry: dict[str, object],
    ) -> dict[str, object] | None:
        """回写单档位到期验证结果（PUT /internal/predictions/:id/verification）。

        D5（2026-09-03）：jsonb key 恒用 horizon 参数，entry 自带 horizon 字段不得覆盖——
        condition 路径 key=c{i} 而 entry.horizon=anchor 档位（short/mid），两者语义不同；
        此前 body.update(entry) 使 condition 全部错位写到 anchor 档位键下并互相覆盖。
        anchor 档位经 anchor_horizon 透传，Node 端写回 entry.horizon 供统计按档位分桶。
        """
        body: dict[str, object] = dict(entry)
        body["horizon"] = horizon
        if isinstance(entry.get("horizon"), str) and entry["horizon"] != horizon:
            body["anchor_horizon"] = entry["horizon"]
        return await self.put(f"/internal/predictions/{prediction_id}/verification", body)

    async def get_analysis_report(
        self,
        report_type: str,
        report_date: str,
        user_id: str | None = None,
    ) -> dict[str, object] | None:
        """查询 Agent 分析报告

        Args:
            report_type: 报告类型
            report_date: 报告日期 (YYYY-MM-DD)
            user_id: 用户ID（公共报告为 None）

        Returns:
            报告数据 dict（含 content, status 等字段）或 None（不存在）
        """
        if user_id:
            path = f"/internal/analysis-reports/{report_type}/{report_date}/{user_id}"
        else:
            path = f"/internal/analysis-reports/{report_type}/{report_date}"

        return await self.get(path)

    async def list_insights(
        self,
        openid: str,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]] | None:
        """自选股洞察列表（阶段 2.1 读层：涨停雷达/价格异动归因结果，只读）。

        Args:
            openid: 登录用户 openid（user_stocks 归属过滤）
            symbol: 可选 6 位代码（只查单只股票的洞察）
            limit: 条数上限（默认 50，Node 侧上限 100）

        Returns:
            洞察事件列表（含 attribution_status/primary_driver 等）或 None（失败/非列表）
        """
        path = f"/internal/insight/events?openid={openid}"
        if symbol:
            path += f"&symbol={symbol}"
        if limit and limit != 50:
            path += f"&limit={limit}"
        return await self.get_list(path)

    async def list_stock_traces(
        self,
        openid: str,
        symbol: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, object]] | None:
        """自选股异动溯源列表（阶段 2.2 读层：价格异动/涨停雷达归因结果，只读）。

        Args:
            openid: 登录用户 openid（user_stocks 归属过滤）
            symbol: 可选 6 位代码（只查单只股票的溯源事件）
            limit: 条数上限（默认 50，Node 侧上限 100）

        Returns:
            溯源事件列表（含 analysis_status/primary_cause 等）或 None（失败/非列表）
        """
        path = f"/internal/stock-trace/events?openid={openid}"
        if symbol:
            path += f"&symbol={symbol}"
        if limit and limit != 50:
            path += f"&limit={limit}"
        return await self.get_list(path)

    async def get_analysis_report_quiet(
        self,
        report_type: str,
        report_date: str,
        user_id: str | None = None,
    ) -> dict[str, object] | None:
        """查询 Agent 分析报告（404 静默，供"空库是常态"的探测场景）。

        与 get_analysis_report 的区别：报告不存在（HTTP 404）时返回 None 且
        不打 error 级日志（调用方自行决定日志级别）。仅新增专用方法，不改
        _request/get 的全局 404 行为，避免影响依赖 error 告警的其他调用方。
        其他错误（业务码非 200 / HTTP 5xx / 网络异常）仍记 error 后返回 None。
        """
        if user_id:
            path = f"/internal/analysis-reports/{report_type}/{report_date}/{user_id}"
        else:
            path = f"/internal/analysis-reports/{report_type}/{report_date}"
        url = f"{self._base_url}{path}"
        headers = {"X-Internal-Token": self._token}

        try:
            client = await HttpClientPool.get_client()
            resp = await client.get(url, headers=headers)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                logger.error("node_api_unexpected_payload", url=url, payload=str(payload)[:200])
                return None
            if payload.get("code") != 200:
                logger.error("node_api_business_error", url=url, code=payload.get("code"),
                             message=payload.get("message"))
                return None
            return payload.get("data")
        except httpx.HTTPStatusError as e:
            logger.error("node_api_http_error", url=url, status=e.response.status_code)
        except httpx.RequestError as e:
            logger.error("node_api_request_error", url=url, error=str(e))
        except Exception as e:
            logger.error("node_api_unexpected_error", url=url, error=str(e))

        return None

    async def list_analysis_reports(
        self,
        report_type: str,
        report_date: str,
    ) -> list[dict[str, object]]:
        """读取同一交易日、同一类型的全部已持久化报告。"""
        path = f"/internal/analysis-reports/{report_type}/{report_date}/list"
        return await self.get_list(path) or []

    async def get_quick_snapshot(self) -> dict[str, object] | None:
        """拉取 Node 端 quick snapshot（15:30 腾讯实时行情版）。

        Returns:
            dict（snapshot_kind='quick'），或 None（未就绪/服务不可用）。
            与 get("/internal/market/close-snapshot") 不同，此接口 15:30 后立即可用。

        必须显式放宽超时：接口内部逐股聚合全市场宽度，实测 34.9s（2026-11-30），
        用 10s 默认超时会让 review_quick 稳定拿到 None。
        """
        return await self._get_dict(
            "/internal/market/quick-snapshot",
            timeout=self._QUICK_SNAPSHOT_TIMEOUT_S,
        )

    async def get_intraday_sectors(
        self, *, include_breadth: bool = True
    ) -> dict[str, object] | None:
        """拉取盘内板块快照（午间报机会/风险候选源）。

        走 GET /internal/market/sectors（腾讯源，绕开 15:30 门禁），供 midday
        agent 在 12:05 取得当日真实板块/指数/宽度数据，用于机会/风险数据锚定。

        超时 **必须 60s**：``include_breadth=True`` 时服务端要逐股拉全市场宽度，
        实测稳定 31.7s；用连接池默认 10s 会必然超时，落成空归档（spec §3.2，
        2026-11-30 两份归档即因此为空）。

        失败重试一次：超时多为抖动，重试可救回大部分；两次都失败才返回 None，
        由调用方落「数据不可用」样本。

        Args:
            include_breadth: 是否请求全市场宽度。宽度需对全市场逐股批量拉取，
                V4 早午晚报只消费 indexes/gainers/losers，传 False 可压到秒级；
                但节奏卡的宽度判定需要它，不得关闭。

        Returns:
            dict（indexes/breadth/gainers/losers/availability）；两次都失败返回 None。
        """
        suffix = "" if include_breadth else "?include_breadth=false"
        for attempt in range(2):
            try:
                # 用 _get_dict 而非 get：只有它透传 timeout（get 走连接池默认 10s）
                return await self._get_dict(
                    f"/internal/market/sectors{suffix}",
                    timeout=self._INTRADAY_SECTORS_TIMEOUT_S,
                )
            except Exception:  # noqa: BLE001
                if attempt == 0:
                    await asyncio.sleep(3)
                    continue
                logger.warning(
                    "intraday_sectors_fetch_failed",
                    include_breadth=include_breadth,
                    attempts=2,
                    exc_info=True,
                )
        return None

    async def get_last_close_snapshot(self) -> dict[str, object] | None:
        """拉取最近一个已完成交易日的收盘快照（跳过时钟门禁）。

        在盘中或开盘前（如凌晨）需要昨日收盘数据时调用，close-snapshot
        返回 409 时可降级到此接口。

        Returns:
            dict（status='complete'），或 None（数据不可用/服务异常）。
        """
        return await self._get_dict(
            "/internal/market/last-close-snapshot",
            timeout=self._MARKET_SNAPSHOT_TIMEOUT_S,
        )

    async def get_close_snapshot(
        self, snapshot_date: str
    ) -> dict[str, object] | None:
        """拉取**指定交易日**的收盘快照（G1：证据日同源）。

        snapshot_date 为 YYYYMMDD（Tushare K 线 trade_date 格式），内部转
        YYYY-MM-DD 拼 query。Node 端点 GET /internal/market/close-snapshot?date=
        对已收盘交易日返回 status='complete'；未收盘/非交易日返回 409 语义
        （_get_dict 归一为 None）。

        Returns:
            dict（含 breadth），或 None（未就绪/非交易日/服务异常）。
        """
        ymd = str(snapshot_date).replace("-", "")
        if len(ymd) != 8 or not ymd.isdigit():
            logger.warning("close_snapshot_invalid_date", snapshot_date=snapshot_date)
            return None
        iso = f"{ymd[0:4]}-{ymd[4:6]}-{ymd[6:8]}"
        return await self._get_dict(
            f"/internal/market/close-snapshot?date={iso}",
            timeout=self._MARKET_SNAPSHOT_TIMEOUT_S,
        )

    async def get_review_analysis_report(
        self,
        report_date: date,
    ) -> ReviewReportReadResult:
        """读取已持久化的 review 工件并保留不存在与服务失败的差异。

        该接口故意只接受 ``datetime.date``，并通过 ``isoformat`` 固定构造路径，
        防止调用方输入进入 URL 路径后发生目录穿越。它不改变通用
        :meth:`get_analysis_report` 的 ``None`` 兼容语义。
        """
        if type(report_date) is not date:
            raise TypeError("report_date 必须是 datetime.date")

        url = (
            f"{self._base_url}/internal/analysis-reports/review/"
            f"{report_date.isoformat()}"
        )
        headers = {"X-Internal-Token": self._token}

        try:
            client = await HttpClientPool.get_client()
            response = await client.get(url, headers=headers)
        except httpx.RequestError as exc:
            logger.error("review_report_read_request_error", url=url, error=str(exc))
            return ReviewReportReadResult("unavailable")
        except Exception as exc:
            logger.error("review_report_read_unexpected_error", url=url, error=str(exc))
            return ReviewReportReadResult("unavailable")

        if response.status_code == 404:
            return ReviewReportReadResult("not_found")
        if response.status_code != 200:
            logger.error(
                "review_report_read_http_error",
                url=url,
                status=response.status_code,
            )
            return ReviewReportReadResult("unavailable")

        try:
            payload = response.json()
        except Exception as exc:
            logger.error("review_report_read_invalid_json", url=url, error=str(exc))
            return ReviewReportReadResult("unavailable")

        if not isinstance(payload, dict) or payload.get("code") != 200:
            logger.error("review_report_read_invalid_response", url=url)
            return ReviewReportReadResult("unavailable")
        report = payload.get("data")
        if not isinstance(report, dict):
            logger.error("review_report_read_invalid_data", url=url)
            return ReviewReportReadResult("unavailable")
        return ReviewReportReadResult("found", report)

    async def get_industry_graph_full(self) -> dict[str, object] | None:
        """读取 IndustryKG 全图快照（B-5，裁决书 B 论题：GET /internal/industry/graph）。

        返回 Node payload（含 chains/graph_update_time 等）或 None（端点未就绪/
        HTTP 失败/结构非法）。三时间戳与 posterior_exposure 标记由调用方补充
        （build_iterate_cases 采集处注入 event_time 与采集时刻）。
        """
        url = f"{self._base_url}/internal/industry/graph"
        try:
            client = await HttpClientPool.get_client()
            response = await client.get(
                url, headers={"X-Internal-Token": self._token}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("industry_graph_full_request_error", error=str(exc))
            return None
        if response.status_code != 200:
            logger.warning(
                "industry_graph_full_http_error", status=response.status_code
            )
            return None
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            logger.warning("industry_graph_full_invalid_json")
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            logger.warning("industry_graph_full_invalid_payload")
            return None
        return cast("dict[str, object]", payload["data"])

    async def get_industry_chain(self, industry_name: str) -> IndustryChainReadResult:
        """读取 IndustryKG 行业链，并保留 HTTP 与响应结构的失败分类。"""
        encoded_name = quote(industry_name, safe="")
        url = f"{self._base_url}/internal/industry/{encoded_name}/chain?depth=1"
        headers = {"X-Internal-Token": self._token}

        try:
            client = await HttpClientPool.get_client()
            response = await client.get(url, headers=headers)
            if response.status_code == 404:
                return IndustryChainReadResult("not_found")
            if response.status_code == 403:
                return IndustryChainReadResult("authentication_failed")
            if response.status_code != 200:
                logger.error(
                    "industry_chain_read_http_error",
                    url=url,
                    status=response.status_code,
                )
                return IndustryChainReadResult("upstream_failed")

            payload = response.json()
            if not isinstance(payload, dict) or payload.get("code") != 200:
                logger.error("industry_chain_read_invalid_response", url=url)
                return IndustryChainReadResult("invalid_response")

            data = payload.get("data")
            if not isinstance(data, dict):
                logger.error("industry_chain_read_invalid_data", url=url)
                return IndustryChainReadResult("invalid_response")

            source = data.get("source")
            industry = data.get("industry")
            upstream = data.get("upstream")
            downstream = data.get("downstream")
            if (
                source != "IndustryKGService"
                or not isinstance(upstream, list)
                or not isinstance(downstream, list)
                or not _is_valid_industry_node(industry)
                or not all(
                    _is_valid_industry_node(item, requires_leading_stocks=True)
                    for item in upstream
                )
                or not all(
                    _is_valid_industry_node(item, requires_leading_stocks=True)
                    for item in downstream
                )
            ):
                logger.error("industry_chain_read_invalid_data", url=url)
                return IndustryChainReadResult("invalid_response")

            return IndustryChainReadResult("found", data, source)
        except httpx.TimeoutException as exc:
            logger.error("industry_chain_read_timeout", url=url, error=str(exc))
            return IndustryChainReadResult("timeout")
        except httpx.RequestError as exc:
            logger.error("industry_chain_read_request_error", url=url, error=str(exc))
            return IndustryChainReadResult("request_failed")
        except Exception as exc:
            logger.error("industry_chain_read_invalid_response", url=url, error=str(exc))
            return IndustryChainReadResult("invalid_response")

    async def get_user_profile(self, user_id: str) -> dict[str, object] | None:
        """按 user_id 拉取用户画像（Phase 4-3 全局用户记忆）。

        调用 Node.js ``GET /internal/user-profile/{user_id}``；Redis TTL 5min
        缓存（``user_profile:{user_id}``，JSON 序列化），防对话每轮重复拉取。

        Args:
            user_id: 用户 openid（P0 可信 user_id）。

        Returns:
            profile dict（nickname / investment_preferences / risk_tolerance /
            updated_at）；空画像返回 ``{}``（区别于拉取失败）；失败返回 None
            （"永不 500"：对话入口失败仅 warning 不阻断）。
        """
        cache_key = f"user_profile:{user_id}"
        try:
            client = await RedisPool.get_client()
            cached = await client.get(cache_key)
            if cached:
                raw = cached.decode() if isinstance(cached, bytes) else str(cached)
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
        except Exception:
            logger.debug("get_user_profile_cache_miss", exc_info=True)

        data = await self.get(f"/internal/user-profile/{user_id}")
        if not isinstance(data, dict):
            logger.warning("get_user_profile_failed", user_id=user_id)
            return None

        try:
            client = await RedisPool.get_client()
            await client.setex(
                cache_key, _USER_PROFILE_TTL_SECONDS, json.dumps(data, ensure_ascii=False)
            )
        except Exception:
            logger.debug("get_user_profile_cache_write_failed", exc_info=True)
        return data

    async def get_user_profile_inferences(
        self, user_id: str
    ) -> list[dict[str, object]] | None:
        """按 user_id 拉取自动挖掘的画像推断（用户画像自动挖掘一期）。

        调用 Node.js ``GET /internal/user-profile-inferences/{user_id}``；Redis
        TTL 5min 缓存（``user_profile_inferences:{user_id}``，JSON 序列化），
        与 ``get_user_profile`` 同 db / 同 TTL。

        Args:
            user_id: 用户 openid（P0 可信 user_id）。

        Returns:
            推断列表（每项含 dimension / value / confidence / sample_size /
            window_days / inferred_at）；``[]`` = 已确认无推断（写缓存，区别于
            拉取失败）；失败返回 None（不写缓存，仅 warning；"永不阻断主流程"）。
        """
        cache_key = f"user_profile_inferences:{user_id}"
        try:
            client = await RedisPool.get_client()
            cached = await client.get(cache_key)
            if cached:
                raw = cached.decode() if isinstance(cached, bytes) else str(cached)
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [item for item in parsed if isinstance(item, dict)]
        except Exception:
            logger.debug("get_user_profile_inferences_cache_miss", exc_info=True)

        data = await self.get_list(f"/internal/user-profile-inferences/{user_id}")
        if data is None:
            logger.warning("get_user_profile_inferences_failed", user_id=user_id)
            return None

        try:
            client = await RedisPool.get_client()
            await client.setex(
                cache_key,
                _USER_PROFILE_INFERENCES_TTL_SECONDS,
                json.dumps(data, ensure_ascii=False),
            )
        except Exception:
            logger.debug(
                "get_user_profile_inferences_cache_write_failed", exc_info=True
            )
        return data


# 用户画像缓存 TTL（5 分钟；失败/空画像同样缓存，避免每轮重复拉取）
_USER_PROFILE_TTL_SECONDS = 300
# 画像推断缓存 TTL（5 分钟；与 user_profile 对齐同 db / 同窗口）
_USER_PROFILE_INFERENCES_TTL_SECONDS = 300


# 全局单例
node_api = NodeApiClient()
