"""投影层边界守护：brief 只承载播报内容，不携带 judgment lineage 元数据。

`brief_evening` 是投影，`judgment_id / parent_judgment_ids / relation` 属于
artifact 与 RunArchive，不能进入 broadcast 输入。若需回溯，请用 RunArchive 的
`run_id + report_date`，或在持久化 brief 的 metadata sidecar 写
`source_judgment_id`，不要写进 content。
"""

import pytest

from aistock_agent.projection.briefing import build_brief


class FakeApi:
    async def get_analysis_report(self, report_type: str, report_date: str):
        return {
            "id": 1,
            "report_type": "review",
            "status": "completed",
            "data_source": "review_agent",
            "created_at": "2026-11-30T18:30:00+08:00",
            "content": {
                "market_trace": {
                    "trace": {"confidence": "high"},
                    "snapshot": {"a_share": {"sectors": []}},
                }
            },
        }

    async def list_analysis_reports(self, report_type: str, report_date: str):
        return []


@pytest.mark.asyncio
async def test_brief_has_no_lineage() -> None:
    brief = await build_brief("evening", "2026-11-30", api=FakeApi())
    item = brief["items"][0]
    assert "lineage" not in item
    assert "judgment_id" not in item
    assert "parent_judgment_ids" not in item
    assert "relation" not in item
