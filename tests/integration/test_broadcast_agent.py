"""播报 Agent 集成测试

覆盖：提示词占位符替换 + 响应提取 + 异常降级
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage

from aistock_agent.agents.workers.broadcast import run
from aistock_agent.config import settings
from aistock_agent.prompts.workers.broadcast import EVENING_BROADCAST_ANALYST_PROMPT
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope

_GET_DEEP_THINK = "aistock_agent.agents.workers.broadcast.get_deep_think"
_NODE_API = "aistock_agent.agents.workers.broadcast.node_api"


def _make_mock_llm(response_content: str) -> MagicMock:
    """构造 mock LLM，ainvoke 返回单个 AIMessage"""
    mock_llm = MagicMock()
    mock_llm.ainvoke = AsyncMock(return_value=AIMessage(content=response_content))
    return mock_llm


def test_evening_prompt_forbids_morning_language_and_requires_fixed_disclaimer():
    """收盘播报必须排除盘前语境，并以标准投资风险提示结束。"""
    assert "早上好" in EVENING_BROADCAST_ANALYST_PROMPT
    assert "隔夜外围" in EVENING_BROADCAST_ANALYST_PROMPT
    assert "仅供参考，不构成投资建议" in EVENING_BROADCAST_ANALYST_PROMPT


@pytest.mark.asyncio
async def test_broadcast_prompt_placeholders_replaced():
    """验证提示词占位符被正确替换"""
    mock_llm = _make_mock_llm("播报内容")
    with patch(_GET_DEEP_THINK, return_value=mock_llm):
        await run({
            "messages": [],
            "analysis_reports": {"morning": "晨报内容", "wind_leader": "风口内容"},
        })

    invoke_args = mock_llm.ainvoke.call_args[0][0]
    system_msg = invoke_args[0]
    assert "晨报内容" in system_msg.content
    assert "风口内容" in system_msg.content


@pytest.mark.asyncio
async def test_broadcast_default_placeholders():
    """验证无分析结果时占位符使用默认值"""
    mock_llm = _make_mock_llm("播报内容")
    with patch(_GET_DEEP_THINK, return_value=mock_llm):
        await run({"messages": [], "analysis_reports": {}})

    invoke_args = mock_llm.ainvoke.call_args[0][0]
    system_msg = invoke_args[0]
    assert "暂无晨报" in system_msg.content
    assert "暂无长线风口分析" in system_msg.content


@pytest.mark.asyncio
async def test_evening_broadcast_uses_controlled_evening_brief_in_prompt():
    """晚报仅将受控 brief_evening 条目作为模型事实输入。"""
    mock_llm = _make_mock_llm("播报内容")
    mock_node_api = MagicMock()
    evening_brief = {
        "content": {
            "schema_version": "brief.v1",
            "items": [
                {"title": "收盘复盘", "conclusion": "沪指收涨，成交额温和放大。"},
                {"title": "市场快照", "conclusion": "科技板块领涨，资金分化延续。"},
                {"title": "迭代分析", "conclusion": "关注量能能否持续改善。"},
            ],
        },
    }

    async def get_evening_brief(report_type: str, report_date: str):
        assert report_type == "brief_evening"
        assert report_date == "2026-07-31"
        return evening_brief

    mock_node_api.get_analysis_report = AsyncMock(side_effect=get_evening_brief)

    with (
        patch(_GET_DEEP_THINK, return_value=mock_llm),
        patch(_NODE_API, mock_node_api),
    ):
        await run({
            "messages": [],
            "analysis_reports": {},
            "trigger_source": "scheduler",
            "report_date": "2026-07-31",
            "brief_type": "evening",
        })

    invoke_args = mock_llm.ainvoke.call_args[0][0]
    system_msg = invoke_args[0]
    assert "收盘播报" in system_msg.content
    assert "收盘复盘：沪指收涨，成交额温和放大。" in system_msg.content
    assert "市场快照：科技板块领涨，资金分化延续。" in system_msg.content
    assert "迭代分析：关注量能能否持续改善。" in system_msg.content
    assert "晨报：" not in system_msg.content


@pytest.mark.asyncio
async def test_evening_broadcast_keeps_closing_context_when_brief_is_missing():
    """晚报 brief 缺失时仍保留收盘提示词和事实不足声明。"""
    mock_llm = _make_mock_llm('[{"role":"host","content":"收盘数据暂不足。"}]')
    mock_node_api = MagicMock()
    mock_node_api.get_analysis_report = AsyncMock(return_value=None)
    mock_node_api.save_analysis_report = AsyncMock(return_value=None)
    mock_node_api.post = AsyncMock()

    with (
        patch(_GET_DEEP_THINK, return_value=mock_llm),
        patch(_NODE_API, mock_node_api),
    ):
        await run({
            "messages": [],
            "analysis_reports": {},
            "trigger_source": "scheduler",
            "report_date": "2026-07-31",
            "brief_type": "evening",
        })

    system_msg = mock_llm.ainvoke.call_args[0][0][0]
    assert "收盘播报" in system_msg.content
    assert "晚报事实输入暂不可用；请明确说明当前数据不足以判断。" in system_msg.content
    assert mock_node_api.get_analysis_report.await_args_list[0].args == (
        "brief_evening", "2026-07-31"
    )


@pytest.mark.asyncio
async def test_broadcast_response_extraction():
    """验证 final_response 正确提取"""
    expected = "主持人：大家好...分析师：今日风口..."
    mock_llm = _make_mock_llm(expected)
    with patch(_GET_DEEP_THINK, return_value=mock_llm):
        result = await run({
            "messages": [],
            "analysis_reports": {"morning": "晨报", "wind_leader": "风口"},
        })

    assert result["final_response"] == expected


@pytest.mark.asyncio
async def test_broadcast_persists_text_then_triggers_audio():
    """播报稿入库成功后，才调用 Node.js 生成音频。

    契约要求：保存 broadcast.v1 schema（含 dialogue 数组 + source_brief），
    report_type 为 broadcast_{brief_type}，generate-audio 携带 brief_type。
    """
    expected = "主持人：大家好。分析师：今天关注市场主线。"
    mock_llm = _make_mock_llm(expected)
    mock_node_api = MagicMock()
    # 模拟 brief_morning 报告存在
    mock_node_api.get_analysis_report = AsyncMock(return_value={
        "id": 42,
        "content": {
            "as_of": "2026-07-11T00:00:00+08:00",
            "degraded": False,
            "missing_sources": [],
        },
    })
    mock_node_api.save_analysis_report = AsyncMock(return_value={"id": 1})
    mock_node_api.post = AsyncMock(return_value={"audio_path": "/audio.mp3"})

    with (
        patch(_GET_DEEP_THINK, return_value=mock_llm),
        patch(_NODE_API, mock_node_api),
    ):
        result = await run({
            "messages": [],
            "analysis_reports": {},
            "trigger_source": "scheduler",
            "report_date": "2026-07-11",
            "brief_type": "morning",
        })

    # 校验保存的 report_type 和 content schema
    save_call = mock_node_api.save_analysis_report.await_args
    assert save_call.kwargs["report_type"] == "broadcast_morning"
    assert save_call.kwargs["report_date"] == "2026-07-11"
    assert save_call.kwargs["data_source"] == "broadcast_agent"
    content = save_call.kwargs["content"]
    assert content["schema_version"] == "broadcast.v1"
    assert content["brief_type"] == "morning"
    assert isinstance(content["dialogue"], list) and len(content["dialogue"]) >= 1
    assert all(d["role"] in ("host", "analyst") for d in content["dialogue"])
    assert content["source_brief"]["id"] == 42
    assert content["source_brief"]["report_type"] == "brief_morning"
    assert content["degraded"] is False
    mock_node_api.post.assert_awaited_once_with(
        "/internal/briefing/generate-audio",
        {"date": "2026-07-11", "brief_type": "morning"},
        timeout=300.0,
    )
    assert result["audio_path"] == "/audio.mp3"


@pytest.mark.asyncio
async def test_broadcast_does_not_generate_audio_when_persistence_fails():
    mock_llm = _make_mock_llm("播报内容")
    mock_node_api = MagicMock()
    mock_node_api.get_analysis_report = AsyncMock(return_value=None)
    mock_node_api.save_analysis_report = AsyncMock(return_value=None)
    mock_node_api.post = AsyncMock()

    with (
        patch(_GET_DEEP_THINK, return_value=mock_llm),
        patch(_NODE_API, mock_node_api),
    ):
        await run({
            "messages": [],
            "analysis_reports": {},
            "trigger_source": "scheduler",
            "report_date": "2026-07-11",
        })

    mock_node_api.save_analysis_report.assert_awaited_once()
    mock_node_api.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_broadcast_exception_degradation():
    """验证 LLM 异常时返回降级文本"""
    with patch(_GET_DEEP_THINK, side_effect=Exception("LLM error")):
        result = await run({"messages": [], "analysis_reports": {}})

    assert result["final_response"] == "播报生成暂时不可用，请稍后重试"


# ── BROADCAST-EVENING-01：契约影子归档 ───────────────────────


def _valid_brief(**overrides: object) -> dict[str, object]:
    evidence = {
        "report_type": "review",
        "id": "42",
        "data_source": "review_agent",
        "created_at": "2026-07-31T16:00:00+08:00",
    }

    def item(title: str) -> dict[str, object]:
        return {
            "title": title,
            "conclusion": f"{title} 结论",
            "evidence": [evidence],
            "as_of": "2026-07-31T16:00:00+08:00",
            "confidence": "medium",
            "uncertainty": "数据源有限",
        }

    brief: dict[str, object] = {
        "schema_version": "brief.v1",
        "brief_type": "evening",
        "as_of": "2026-07-31T18:00:00+08:00",
        "items": [item("归因结论"), item("市场快照"), item("收盘复盘")],
        "degraded": False,
        "missing_sources": [],
    }
    brief.update(overrides)
    return brief


def _enable_shadow(monkeypatch) -> None:
    monkeypatch.setattr(settings, "all_agent_rollout", True)
    monkeypatch.setattr(settings, "agent_overrides_json", "{}")
    monkeypatch.setattr(settings, "briefing_contract_mode", "shadow")


def _evening_api(brief: dict[str, object] | None) -> MagicMock:
    api = MagicMock()
    api.get_analysis_report = AsyncMock(return_value={"id": 7, "content": brief})
    api.save_analysis_report = AsyncMock(return_value={"id": 1})
    api.post = AsyncMock(return_value={"audio_path": "/audio.mp3"})
    return api


_EVENING_STATE = {
    "messages": [],
    "analysis_reports": {},
    "trigger_source": "scheduler",
    "report_date": "2026-07-31",
    "brief_type": "evening",
}


@pytest.mark.asyncio
async def test_evening_shadow_off_skips_archive(monkeypatch):
    """capability off（默认）→ 不写影子档案。"""
    monkeypatch.setattr(settings, "briefing_contract_mode", "off")
    writer = MagicMock(return_value=Path("a.json"))
    api = _evening_api(_valid_brief())

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm('[{"role":"host","content":"收盘。"}]')),
        patch(_NODE_API, api),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        await run(dict(_EVENING_STATE))

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_evening_shadow_archives_dual_layer(monkeypatch):
    """shadow → 写统一影子信封，候选为 DualLayerScript(dual_layer)。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))
    dialogue = '[{"role":"host","content":"收盘指数分化。"},{"role":"analyst","content":"量能不足。"}]'
    api = _evening_api(_valid_brief())

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm(dialogue)),
        patch(_NODE_API, api),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        result = await run(dict(_EVENING_STATE))

    writer.assert_called_once()
    kwargs = writer.call_args.kwargs
    assert kwargs["profile"] == "broadcast"
    assert kwargs["report_date"] == "2026-07-31"
    assert kwargs["run_id"].startswith("broadcast:2026-07-31:evening:")

    envelope = ShadowComparisonEnvelope.model_validate(kwargs["payload"])
    assert envelope.feature_id == "broadcast"
    assert envelope.slot == "post"
    assert envelope.baseline.content_type == "json"
    assert envelope.candidate.content_type == "dual_layer"
    assert envelope.candidate.status == "valid"
    assert envelope.candidate.content["status"] == "ok"
    assert envelope.candidate.content["audio_path"] == "/audio.mp3"
    assert envelope.candidate.content["parent_status"] == "parent_missing"
    assert result["audio_path"] == "/audio.mp3"


@pytest.mark.asyncio
async def test_evening_shadow_archives_for_manual_trigger(monkeypatch):
    """manual/interactive evening（有 report_date）同样写影子，不因非 scheduler 静默跳过。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))
    api = _evening_api(_valid_brief())
    state = {
        "messages": [],
        "analysis_reports": {},
        "trigger_source": "manual",
        "report_date": "2026-07-31",
        "brief_type": "evening",
    }

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm('[{"role":"host","content":"收盘。"}]')),
        patch(_NODE_API, api),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        result = await run(state)

    writer.assert_called_once()
    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.content["status"] == "ok"
    assert envelope.candidate.content["audio_path"] is None
    assert result["audio_path"] is None
    api.save_analysis_report.assert_not_awaited()


@pytest.mark.asyncio
async def test_evening_shadow_logs_exception_when_report_date_missing(monkeypatch, capsys):
    """evening 但缺 report_date：无法确定性归档 → 显式告警，不静默跳过。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))
    state = {"messages": [], "analysis_reports": {}, "brief_type": "evening"}

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm("播报内容")),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        await run(state)

    writer.assert_not_called()
    # structlog 走 PrintLogger（不进 stdlib logging），用 capsys 断言事件名与原因
    output = capsys.readouterr().out
    assert "broadcast_shadow_skipped" in output
    assert "report_date_missing" in output


@pytest.mark.asyncio
async def test_evening_shadow_insufficient_when_brief_missing(monkeypatch):
    """brief 缺失 → 候选契约可校验但标 insufficient，不伪造父判断。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))
    api = _evening_api(None)
    api.save_analysis_report = AsyncMock(return_value=None)

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm('[{"role":"host","content":"收盘。"}]')),
        patch(_NODE_API, api),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        await run(dict(_EVENING_STATE))

    envelope = ShadowComparisonEnvelope.model_validate(writer.call_args.kwargs["payload"])
    assert envelope.candidate.status == "insufficient"
    assert envelope.candidate.content["status"] == "insufficient"
    assert envelope.candidate.content["parent_judgment_ids"] == []


@pytest.mark.asyncio
async def test_morning_branch_writes_no_archive(monkeypatch):
    """scope 之外：morning 分支即使开 shadow 也不归档。"""
    _enable_shadow(monkeypatch)
    writer = MagicMock(return_value=Path("a.json"))

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm("播报内容")),
        patch("aistock_agent.agents.workers.broadcast.write_run_archive", writer),
    ):
        await run({"messages": [], "analysis_reports": {}})

    writer.assert_not_called()


@pytest.mark.asyncio
async def test_evening_shadow_writer_exception_does_not_break_broadcast(monkeypatch):
    """归档异常只告警：播报稿与音频仍正常返回。"""
    _enable_shadow(monkeypatch)
    api = _evening_api(_valid_brief())

    with (
        patch(_GET_DEEP_THINK, return_value=_make_mock_llm('[{"role":"host","content":"收盘。"}]')),
        patch(_NODE_API, api),
        patch(
            "aistock_agent.agents.workers.broadcast.write_run_archive",
            MagicMock(side_effect=RuntimeError("boom")),
        ),
    ):
        result = await run(dict(_EVENING_STATE))

    assert result["final_response"] == '[{"role":"host","content":"收盘。"}]'
    assert result["audio_path"] == "/audio.mp3"
