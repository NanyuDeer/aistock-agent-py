"""趋势评分报告持久化测试。"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import AIMessage


@pytest.mark.asyncio
async def test_scheduler_persists_trend_score_with_data_source(monkeypatch):
    """调度触发时，趋势评分报告必须记录生成数据源。"""
    from aistock_agent.agents.workers import trend_score

    agent = MagicMock()
    agent.ainvoke = AsyncMock(
        return_value={
            "messages": [AIMessage(content='{"display_report": {"summary": "趋势结论"}}')]
        }
    )
    save_report = AsyncMock()
    monkeypatch.setattr(trend_score, "get_deep_think", MagicMock())
    # get_tools 现接受 capabilities 关键字（C11），打桩需兼容任意签名
    monkeypatch.setattr(trend_score, "get_tools", lambda *_, **__: [])
    monkeypatch.setattr(trend_score, "create_react_agent", lambda *_: agent)
    monkeypatch.setattr(trend_score, "_archive_trend_score", lambda _: None)
    # 必须 patch 类方法：实例属性还原会在 node_api 单例上留下遮蔽类属性的实例属性（污染回放隔离）
    monkeypatch.setattr(
        type(trend_score.node_api),
        "get_list",
        AsyncMock(return_value=[{"symbol": "600519"}]),
    )
    monkeypatch.setattr(type(trend_score.node_api), "save_analysis_report", save_report)

    await trend_score.run({
        "messages": [],
        "analysis_reports": {},
        "trigger_source": "scheduler",
        "report_date": "2026-07-10",
    })

    assert save_report.await_args.kwargs["data_source"] == "trend_score_agent"
