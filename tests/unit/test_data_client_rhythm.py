"""data_client 节奏大师新增方法（正常 + 降级语义）。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock

import pytest

from aistock_agent.common.http_client import HttpClientPool
from aistock_agent.tools.data.data_client import NodeApiClient


@pytest.fixture
def client() -> NodeApiClient:
    return NodeApiClient()


def _mock_request(client: NodeApiClient, result: object) -> None:
    client._request = AsyncMock(return_value=result)  # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_get_calendar_events_returns_events_list(client: NodeApiClient) -> None:
    _mock_request(client, {"events": [{"date": "2026-09-01", "title": "x"}]})
    events = await client.get_calendar_events("2026-09-01", "2026-09-05")
    assert events is not None and events[0]["title"] == "x"
    client._request.assert_called_once_with("/internal/calendar/events?dateFrom=2026-09-01&dateTo=2026-09-05")  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_get_calendar_events_non_dict_returns_none(client: NodeApiClient) -> None:
    _mock_request(client, None)
    assert await client.get_calendar_events("2026-09-01", "2026-09-05") is None


# ============ X1（2026-09-19）：日期契约 ============
# `/internal/ths/:code/daily` 硬校验 ^\d{8}$；Python 曾传 ISO 连字符 → 恒 400 →
# 取数失败被静默吞掉。约定：取数边界统一规范化为 YYYYMMDD。


@pytest.mark.asyncio
async def test_get_ths_daily_range_normalizes_iso_dates(client: NodeApiClient) -> None:
    _mock_request(client, {"rows": []})
    await client.get_ths_daily_range("886050.TI", "2026-05-11", "2026-09-18")
    client._request.assert_called_once_with(  # type: ignore[attr-defined]
        "/internal/ths/886050.TI/daily?start=20260511&end=20260918"
    )


@pytest.mark.asyncio
async def test_get_ths_daily_range_keeps_compact_dates(client: NodeApiClient) -> None:
    """回归护栏：紧凑格式（仓库既有正确写法）不得被改坏。"""
    _mock_request(client, {"rows": []})
    await client.get_ths_daily_range("886050.TI", "20260511", "20260918")
    client._request.assert_called_once_with(  # type: ignore[attr-defined]
        "/internal/ths/886050.TI/daily?start=20260511&end=20260918"
    )


@pytest.mark.asyncio
async def test_get_ths_daily_range_failure_returns_none(client: NodeApiClient) -> None:
    """取数失败必须可被上层识别为 None（与"空列表 = 数据不足"区分开）。"""
    _mock_request(client, None)
    assert await client.get_ths_daily_range("886050.TI", "20260511", "20260918") is None


@pytest.mark.asyncio
async def test_post_calendar_event_passes_body(client: NodeApiClient) -> None:
    client._post_request = AsyncMock(return_value={"id": 1, "upserted": True})  # type: ignore[method-assign]
    body: dict[str, object] = {"event_date": "2026-09-01", "title": "测试", "source": "L3"}
    out = await client.post_calendar_event(body)
    assert out is not None and out["upserted"] is True


@pytest.mark.asyncio
async def test_get_fear_greed_ok(client: NodeApiClient) -> None:
    _mock_request(
        client,
        {"index": 62.5, "label": "贪婪", "indicators": [], "history": {"dates": [], "scores": []}},
    )
    out = await client.get_fear_greed()
    assert out is not None and out["index"] == 62.5


@pytest.mark.asyncio
async def test_get_fear_greed_caches_within_ttl(client: NodeApiClient) -> None:
    client._fear_greed_cache = {}  # 重置
    calls = 0

    async def fake_request(path: str) -> object:  # noqa: ANN001
        nonlocal calls
        calls += 1
        return {"index": 50.0, "label": "中性"}

    client._request = fake_request  # type: ignore[method-assign]
    await client.get_fear_greed()
    await client.get_fear_greed()
    assert calls == 1


@pytest.mark.asyncio
async def test_get_rhythm_report_slot(client: NodeApiClient) -> None:
    _mock_request(
        client, {"report_type": "rhythm_master", "content": {"refresh_slot": "after_close"}}
    )
    out = await client.get_rhythm_report("2026-09-01", "after_close")
    assert out is not None
    client._request.assert_called_once_with("/internal/analysis-reports/rhythm_master/2026-09-01/after_close")  # type: ignore[attr-defined]


class _InternalMirrorHandler(BaseHTTPRequestHandler):
    """迷你 app-api 镜像：{ code: 200, data: {...} } 信封（C1 对齐 internal.ts 成功约定）。"""

    def do_GET(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 按 HTTP 动词命名)
        if self.path.startswith("/internal/calendar/events"):
            events = [{"date": "2026-09-01", "title": "英伟达财报", "importance": "high"}]
            body = {"code": 200, "data": {"events": events}}
        elif self.path.startswith("/internal/fear-greed"):
            body = {
                "code": 200,
                "data": {
                    "index": 62.5,
                    "label": "贪婪",
                    "indicators": [],
                    "history": {"dates": [], "scores": []},
                },
            }
        else:
            body = {"code": 404, "message": "not found"}
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: object) -> None:
        return


@pytest.mark.asyncio
async def test_real_http_unwraps_code200_envelope() -> None:
    """C1 联调锁定：真实 HTTP server + 真实 _request 解包 code==200 信封。

    app-api 侧断言 body.code===200（internalRouter/internalMirror 测试），
    本测试从消费端用真实 _request 走通 code==200 响应，双端锁定防回归。
    """
    server = ThreadingHTTPServer(("127.0.0.1", 0), _InternalMirrorHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    await HttpClientPool.init()
    try:
        c = NodeApiClient()
        c._base_url = f"http://127.0.0.1:{server.server_port}"
        c._token = "test-token"
        events = await c.get_calendar_events("2026-09-01", "2026-09-05")
        assert events is not None and events[0]["title"] == "英伟达财报"
        fg = await c.get_fear_greed()
        assert fg is not None and fg["index"] == 62.5
    finally:
        await HttpClientPool.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_get_close_snapshot_uses_dated_path(monkeypatch):
    from aistock_agent.tools.data import data_client as dc

    calls: list[str] = []

    async def fake_get_dict(self, path, *args, **kwargs):
        calls.append(path)
        return {"breadth": {"total_count": 100, "advance_count": 60}}

    # get_close_snapshot 现走 _get_dict（直接 httpx，为支持超时参数），非 self.get
    monkeypatch.setattr(dc.NodeApiClient, "_get_dict", fake_get_dict, raising=True)
    api = dc.NodeApiClient()
    out = await api.get_close_snapshot("20260911")
    assert out == {"breadth": {"total_count": 100, "advance_count": 60}}
    assert calls == ["/internal/market/close-snapshot?date=2026-09-11"]


@pytest.mark.asyncio
async def test_get_intraday_sectors_passes_60s_timeout(client: NodeApiClient) -> None:
    """宽度要逐股拉全市场，实测 31.7s，不得用连接池默认 10s（spec §3.2）。"""
    captured: dict[str, object] = {}

    async def _fake_get(path, *, timeout=None):
        captured["path"] = path
        captured["timeout"] = timeout
        return {"indexes": [], "availability": {"state": "available"}}

    client._get_dict = _fake_get  # type: ignore[method-assign]
    await client.get_intraday_sectors()
    assert captured["timeout"] == 60.0


@pytest.mark.asyncio
async def test_get_intraday_sectors_retries_once_then_succeeds(
    client: NodeApiClient,
) -> None:
    """首次超时、第二次成功 → 返回数据，不落空样本。"""
    calls = {"n": 0}

    async def _flaky_get(path, *, timeout=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("read timeout")
        return {"indexes": [], "availability": {"state": "available"}}

    client._get_dict = _flaky_get  # type: ignore[method-assign]
    result = await client.get_intraday_sectors()
    assert result is not None
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_get_intraday_sectors_returns_none_after_two_failures(
    client: NodeApiClient,
) -> None:
    async def _always_fail(path, *, timeout=None):
        raise TimeoutError("read timeout")

    client._get_dict = _always_fail  # type: ignore[method-assign]
    assert await client.get_intraday_sectors() is None
