"""EVENING-LINEAGE-01：evening 落库写 judgment/artifact ID，父接 review resolver。

规范 §5.7：evening 的 ``judgment_id="evening:<date>"``、``artifact_id="briefing_evening:<date>"``、
父 ``review:<date>``（必填）。父血缘不可信时 ``parent_status=parent_missing`` + 空列表 +
``relation=None``，并把 brief 显式降级（规则 9），禁止伪造父 ID。
"""

from unittest.mock import AsyncMock

import pytest

from aistock_agent.agents.workers.broadcast_dual_layer import build_evening_dual_layer
from aistock_agent.projection.briefing import build_and_persist_brief
from aistock_agent.projection.qa_briefing import run_qa_brief_chain
from aistock_agent.research.lineage import extract_judgment_id

_REPORT_DATE = "2026-12-01"


def _review_report(
    report_date: str = _REPORT_DATE,
    *,
    judgment_id: str | None = f"review:{_REPORT_DATE}",
) -> dict[str, object]:
    """构造可通过 brief.v1 三段校验的 review 落库报告。"""
    content: dict[str, object] = {
        "display_report": {
            "summary": "缩量调整，情绪退潮",
            "details": "复盘详情",
            "stocks": [],
            "sectors": [],
            "risks": [],
        },
        "schema_version": "2.0",
        "market_trace": {
            "snapshot": {
                "a_share": {
                    "sectors": {
                        "top_gainers": [{"name": "银行", "pct_change": 1.2}],
                        "top_losers": [{"name": "半导体", "pct_change": -3.1}],
                    }
                }
            },
            "trace": {
                "attribution_summary": "高位题材兑现叠加放量净流出，情绪退潮主导普跌。",
            },
        },
    }
    if judgment_id is not None:
        content["judgment_id"] = judgment_id
    return {
        "id": 31,
        "report_type": "review",
        "report_date": report_date,
        "status": "completed",
        "data_source": "review_agent",
        "created_at": f"{report_date}T18:30:00+08:00",
        "content": content,
    }


class FakeApi:
    """brief 聚合与落库替身；父解析走单独注入的 fetch。"""

    def __init__(self, review_report: dict[str, object] | None) -> None:
        self.review_report = review_report
        self.saved: dict[str, object] | None = None

    async def get_analysis_report(self, report_type: str, report_date: str):
        return self.review_report if report_type == "review" else None

    async def list_analysis_reports(self, report_type: str, report_date: str):
        return []

    async def save_analysis_report(self, **kwargs: object):
        self.saved = kwargs
        return {"id": 99}


def _fetch(review_report: dict[str, object] | None):
    async def fetch(report_type: str, report_date: str):
        return review_report if report_type == "review" else None

    return fetch


def _saved_content(api: FakeApi) -> dict[str, object]:
    assert api.saved is not None
    content = api.saved["content"]
    assert isinstance(content, dict)
    return content


@pytest.mark.asyncio
async def test_evening_persist_writes_ids_and_review_parent() -> None:
    """review 已落库且 ID 匹配 → 规范 ID + 父 ok + relation=explain。"""
    api = FakeApi(_review_report())

    saved = await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(_review_report())
    )

    assert saved is True
    content = _saved_content(api)
    assert extract_judgment_id({"content": content}) == f"evening:{_REPORT_DATE}"
    assert content["artifact_id"] == f"briefing_evening:{_REPORT_DATE}"
    assert content["parent_judgment_ids"] == [f"review:{_REPORT_DATE}"]
    assert content["parent_status"] == "ok"
    assert content["relation"] == "explain"
    assert content["degraded"] is False
    # 题目投影边界不破：items 不带血缘字段
    assert all("judgment_id" not in item for item in content["items"])


@pytest.mark.asyncio
async def test_evening_parent_missing_when_review_has_no_judgment_id() -> None:
    """review 报告存在但无 judgment_id → parent_missing + 空列表 + 显式降级。"""
    api = FakeApi(_review_report(judgment_id=None))
    review_without_id = _review_report(judgment_id=None)

    await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(review_without_id)
    )

    content = _saved_content(api)
    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "parent_missing"
    assert content["relation"] is None
    assert content["degraded"] is True


@pytest.mark.asyncio
async def test_evening_parent_missing_when_judgment_id_mismatches() -> None:
    """review 报告写的 ID 与规范值不一致 → 同样按缺失处理，禁止引用错 ID。"""
    mismatched = _review_report(judgment_id="review:2026-11-30")
    api = FakeApi(_review_report())

    await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(mismatched)
    )

    content = _saved_content(api)
    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "parent_missing"
    assert content["relation"] is None
    assert content["degraded"] is True


@pytest.mark.asyncio
async def test_evening_parent_missing_when_fetch_raises() -> None:
    """父读取异常不得阻断 brief 落库，按缺失处理。"""

    async def raising_fetch(report_type: str, report_date: str):
        raise RuntimeError("internal api down")

    api = FakeApi(_review_report())

    saved = await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=raising_fetch
    )

    assert saved is True
    content = _saved_content(api)
    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "parent_missing"
    assert content["relation"] is None


@pytest.mark.asyncio
async def test_evening_parent_missing_when_review_report_absent() -> None:
    """resolver 明确返回「上游不存在」时，evening 父必填仍需显式 parent_missing。"""
    api = FakeApi(_review_report())

    await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(None)
    )

    content = _saved_content(api)
    assert content["parent_judgment_ids"] == []
    assert content["parent_status"] == "parent_missing"
    assert content["degraded"] is True


@pytest.mark.asyncio
async def test_qa_evening_persist_reuses_same_lineage_helper() -> None:
    """QA 链覆盖同一 brief_evening 行时必须同样带血缘，防止把主链 ID 覆盖掉。"""
    api = FakeApi(_review_report())
    broadcast_runner = AsyncMock(
        return_value={
            "final_response": "[]",
            "audio_path": f"/api/agent/audio/broadcast-evening-{_REPORT_DATE}.mp3",
        }
    )

    result = await run_qa_brief_chain(
        "evening",
        _REPORT_DATE,
        "run-evening-lineage",
        api=api,
        broadcast_runner=broadcast_runner,
        parent_fetch=_fetch(_review_report()),
    )

    assert result["success"] is True
    content = _saved_content(api)
    assert extract_judgment_id({"content": content}) == f"evening:{_REPORT_DATE}"
    assert content["artifact_id"] == f"briefing_evening:{_REPORT_DATE}"
    assert content["parent_judgment_ids"] == [f"review:{_REPORT_DATE}"]
    assert content["parent_status"] == "ok"


@pytest.mark.asyncio
async def test_morning_persist_has_no_evening_lineage() -> None:
    """非目标分支回归：morning 聚合落库不新增 evening 血缘字段。"""
    api = AsyncMock()

    def _plain(report_type: str, _date: str) -> dict[str, object]:
        return {
            "id": 11,
            "report_type": report_type,
            "status": "completed",
            "data_source": "agent",
            "created_at": "2026-12-01T07:00:00+08:00",
            "content": {"display_report": {"summary": f"{report_type} 结论"}},
        }

    api.get_analysis_report.side_effect = _plain
    api.list_analysis_reports.return_value = []
    api.save_analysis_report.return_value = {"id": 99}

    await build_and_persist_brief("morning", _REPORT_DATE, api=api)

    content = api.save_analysis_report.await_args.kwargs["content"]
    assert "judgment_id" not in content
    assert "parent_judgment_ids" not in content
    assert "parent_status" not in content


@pytest.mark.asyncio
async def test_evening_persisted_content_is_consumable_by_broadcast() -> None:
    """闭环：evening 落库 content 能被广播适配器按 evening:<date> 引用。"""
    api = FakeApi(_review_report())
    await build_and_persist_brief(
        "evening", _REPORT_DATE, api=api, parent_fetch=_fetch(_review_report())
    )

    script = build_evening_dual_layer(
        dialogue_text="今日收盘播报",
        dialogue=[{"role": "host", "content": "今日收盘播报"}],
        brief_report={"content": _saved_content(api)},
        audio_path=None,
        report_date=_REPORT_DATE,
        run_id="broadcast:2026-12-01",
    )

    assert script.parent_judgment_ids == [f"evening:{_REPORT_DATE}"]
    assert script.parent_status == "ok"
    assert script.relation == "explain"
