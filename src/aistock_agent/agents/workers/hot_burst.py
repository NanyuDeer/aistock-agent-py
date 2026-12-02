"""Hot Burst Agent — 机构调研热门股 AI 解读（v2.0 双层输出） · 层2编排"""

import json
import re
from collections.abc import Mapping
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import structlog
from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.hot_burst_ranking import (
    HISTORY_SOURCE,
    SLICE_FIELD,
    build_hot_burst_ranking,
    freeze_hot_burst_snapshot,
    parse_timestamp,
    snapshot_is_complete,
)
from aistock_agent.common.replay_mode import is_replay_mode
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.prompts.workers.hot_burst import HOT_BURST_ANALYST_PROMPT
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.hot_burst_tools import get_hot_burst_report_history
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.utils.date import shanghai_now
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.report_parser import (
    is_dual_layer_valid,
    parse_dual_layer_response,
    repair_dual_layer_with_llm,
)

logger = structlog.get_logger()

_HOT_BURST_CHECK_PATH = (
    f"/{HISTORY_SOURCE}"
    "?days=1&min_resonance=2&limit=50&offset=0"
)
_PODCAST_BRIEF_MIN = 150
_PODCAST_BRIEF_MAX = 200
_PODCAST_BRIEF_FALLBACK = (
    "机构调研热门股播报摘要暂时不完整，本次未生成可直接播报的有效内容。"
    "请以完整报告中的热门程度、板块逻辑、持续性判断和风险提示为准，并结合最新机构调研信息及市场数据进行复核。"
    "市场热点可能快速变化，个股表现也会受到行业景气、资金情绪、公司基本面和整体市场环境等因素影响。"
    "请注意控制风险，以上内容仅供参考，不构成投资建议。"
)
_EMPTY_PODCAST_BRIEF = (
    "今日机构调研热门股扫描暂未发现满足条件的标的。当前统计周期内没有形成需要重点解读的热门结果，"
    "这属于正常空数据，并不代表市场不存在机会或风险。后续仍需关注机构调研频次、板块消息、资金反馈和公司基本面变化；"
    "若数据更新，热门程度与持续性判断也可能随之调整。市场热点变化较快，请注意控制风险，"
    "以上内容仅供参考，不构成投资建议。"
)
_SOURCE_UNAVAILABLE_MESSAGE = "机构调研热门股数据源暂时不可用，未生成可追溯报告"


def _has_hot_burst_data(data: dict[str, object]) -> bool:
    """判断历史预检结果是否包含可供分析的热门股记录。"""
    records = data.get("records")
    return isinstance(records, list) and len(records) > 0


def _empty_report_content() -> dict[str, object]:
    """构建正常空数据报告，避免为空结果调用 LLM。"""
    return {
        "display_report": {
            "summary": "今日暂无机构调研热门股",
            "details": (
                "当前统计周期内暂未发现满足条件的机构调研热门股。"
                "这是正常空数据，请等待后续机构调研、板块消息和市场反馈更新。"
            ),
            "stocks": [],
            "risks": ["空数据不代表市场不存在机会或风险，仍需关注后续变化"],
        },
        "podcast_brief": _EMPTY_PODCAST_BRIEF,
        "schema_version": "2.0",
    }


def _parse_hot_burst_response(final_response: str) -> dict[str, object]:
    """Extract a valid hot-burst report when the model adds a JSON code block."""
    for block in re.findall(
        r"```(?:json)?\s*([\s\S]*?)```",
        final_response,
        flags=re.IGNORECASE,
    ):
        try:
            content = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(content, dict) and isinstance(content.get("display_report"), dict):
            return content
    return parse_dual_layer_response(final_response)


def _normalize_report(content: dict[str, object]) -> dict[str, object]:
    """确保展示层结构稳定，且播报摘要满足 150-200 字约束。"""
    display = content.get("display_report")
    if isinstance(display, dict):
        content["display_report"] = {
            "summary": str(display.get("summary", "")),
            "details": str(display.get("details", "")),
            "stocks": display.get("stocks", []) if isinstance(display.get("stocks"), list) else [],
            "risks": display.get("risks", []) if isinstance(display.get("risks"), list) else [],
        }
    else:
        content["display_report"] = {
            "summary": "",
            "details": str(display) if display else "",
            "stocks": [],
            "risks": [],
        }

    content["schema_version"] = "2.0"
    brief = content.get("podcast_brief")
    if not isinstance(brief, str) or not (
        _PODCAST_BRIEF_MIN <= len(brief.strip()) <= _PODCAST_BRIEF_MAX
    ):
        logger.warning(
            "hot_burst_podcast_brief_invalid",
            length=len(brief.strip()) if isinstance(brief, str) else 0,
        )
        content["podcast_brief"] = _PODCAST_BRIEF_FALLBACK
    else:
        content["podcast_brief"] = brief.strip()
    return content


async def _persist_report(
    state: AgentState, report_date: str, content: dict[str, object]
) -> None:
    """scheduler 触发时按日期持久化公共报告。"""
    if state.get("trigger_source") != "scheduler":
        return
    await node_api.save_analysis_report(
        report_type="hot_burst",
        report_date=report_date,
        data_source="hot_burst_agent",
        content={
            **content,
            "judgment_id": f"hot_burst:{report_date}",
            "artifact_id": f"ranking_hot_burst:{report_date}",
            "parent_judgment_ids": [],
            "parent_status": "ok",
            "relation": None,
        },
    )


def _interactive_analysis_mode() -> str:
    try:
        manifest = load_manifest("hot_burst")
    except (OSError, ValueError):
        return "off"
    return resolve_capability(settings, "hot_burst", "interactive_analysis", manifest)


def _legacy_items(content: dict[str, object] | None) -> list[str]:
    display = content.get("display_report") if content else None
    stocks = display.get("stocks") if isinstance(display, dict) else None
    if not isinstance(stocks, list):
        return []
    return list(dict.fromkeys(
        symbol.strip() for symbol in stocks if isinstance(symbol, str) and symbol.strip()
    ))


async def replay(state: Mapping[str, object]) -> dict[str, object]:
    """Score the frozen case without invoking the live worker or any IO."""
    snapshot = state.get(SLICE_FIELD)
    as_of = parse_timestamp(snapshot.get("as_of")) if isinstance(snapshot, dict) else None
    structured: dict[str, object] = {"status": "insufficient"}
    if isinstance(snapshot, dict) and as_of is not None:
        report_date = as_of.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()
        if snapshot.get("total") == 0:
            structured = {"status": "empty", "items": []}
        elif _interactive_analysis_mode() == "shadow":
            artifact = build_hot_burst_ranking(
                snapshot, report_date=report_date, run_id=f"hot_burst:{report_date}:replay"
            )
            if artifact is not None:
                structured = artifact.model_dump(mode="json")
        elif snapshot.get("legacy_items"):
            structured = {"status": "ok", "items": snapshot["legacy_items"]}
    return {"final_response": json.dumps(structured, ensure_ascii=False), "structured": structured}


def _maybe_archive_shadow(
    *,
    report_date: str,
    as_of: datetime,
    source_data: dict[str, object] | None,
    final_response: str,
    content: dict[str, object] | None,
) -> None:
    try:
        # The historical trigger takes a date label but its live query still uses today's window.
        if report_date != as_of.date().isoformat() or _interactive_analysis_mode() != "shadow":
            return
        run_id = f"hot_burst:{report_date}:{uuid4().hex}"
        snapshot = freeze_hot_burst_snapshot(source_data, as_of) if source_data is not None else None
        artifact = (
            build_hot_burst_ranking(snapshot, report_date=report_date, run_id=run_id)
            if snapshot is not None else None
        )
        empty = snapshot is not None and snapshot_is_complete(snapshot) and snapshot["total"] == 0
        baseline = ShadowSide(
            variant="legacy_hot_burst",
            content_type="dual_layer" if content is not None else "markdown",
            content=content if content is not None else final_response or None,
        )
        candidate = ShadowSide(
            variant="hot_burst_ranking_v1",
            content_type="json",
            content=(
                artifact.model_dump(mode="json") if artifact is not None
                else {"status": "empty", "items": []} if empty else None
            ),
            status="valid" if artifact is not None or empty else "insufficient",
        )
        comparison: dict[str, object] = {
            "input": "institution_research_history_first_page",
            "source_total": snapshot["total"] if snapshot is not None else None,
            "snapshot_complete": snapshot["complete"] if snapshot is not None else None,
        }
        if snapshot is not None:
            comparison["window_before"] = {
                SLICE_FIELD: {
                    **snapshot,
                    "legacy_items": _legacy_items(content),
                    "legacy_as_of": shanghai_now().isoformat(),
                }
            }
        envelope = ShadowComparisonEnvelope(
            feature_id="hot_burst",
            profile="hot_burst",
            report_date=report_date,
            run_id=run_id,
            as_of=as_of.isoformat(),
            baseline=baseline,
            candidate=candidate,
            evidence_count=len(artifact.evidence_ids) if artifact is not None else 0,
            comparison=comparison,
        )
        path = write_run_archive(
            profile="hot_burst",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("hot_burst_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:
        logger.warning("hot_burst_judgment_shadow_failed", report_date=report_date, exc_info=True)


async def run(state: AgentState) -> dict[str, object]:
    """机构调研热门股分析节点（v2.0 双层输出）"""
    if is_replay_mode():
        return await replay(state)

    as_of = shanghai_now()
    report_date = state.get("report_date") or as_of.date().isoformat()
    shadow_source: dict[str, object] | None = None
    content: dict[str, object] | None = None
    final_response = ""
    try:
        source_result = await node_api.get_hot_burst_data(_HOT_BURST_CHECK_PATH)
        as_of = shanghai_now()
        if source_result.status == "unavailable":
            logger.warning("hot_burst_source_unavailable")
            final_response = _SOURCE_UNAVAILABLE_MESSAGE
            return {
                "analysis_reports": {
                    **state.get("analysis_reports", {}),
                    "hot_burst": _SOURCE_UNAVAILABLE_MESSAGE,
                },
                "final_response": _SOURCE_UNAVAILABLE_MESSAGE,
            }

        source_data = source_result.data or {"records": []}
        shadow_source = (
            {"records": [], "total": 0} if source_result.status == "empty" else source_result.data
        )
        if not _has_hot_burst_data(source_data):
            report_date = state.get("report_date") or as_of.date().isoformat()
            empty_content = _empty_report_content()
            await _persist_report(state, report_date, empty_content)
            empty_response = json.dumps(empty_content, ensure_ascii=False)
            content = empty_content
            final_response = empty_response
            return {
                "analysis_reports": {
                    **state.get("analysis_reports", {}),
                    "hot_burst": empty_response,
                },
                "final_response": empty_response,
            }

        llm = get_deep_think()
        tools = [get_hot_burst_report_history]
        agent = create_react_agent(llm, tools)

        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("hot_burst_agent"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=HOT_BURST_ANALYST_PROMPT),
                        *state.get("messages", [])[-5:],
                    ]
                }
            )

        final_response = extract_final_ai_response(result.get("messages", []))
        report_date = state.get("report_date") or shanghai_now().date().isoformat()

        if final_response:
            # 解析双层输出
            dual = _normalize_report(_parse_hot_burst_response(final_response))
            if not is_dual_layer_valid(dual):
                logger.info("hot_burst_dual_layer_repair_attempt")
                repaired = await repair_dual_layer_with_llm(final_response)
                if repaired:
                    dual = _normalize_report(repaired)
                    logger.info("hot_burst_dual_layer_repair_success")
                else:
                    logger.warning("hot_burst_dual_layer_repair_failed")

            # 缓存到本地（前端报告列表查询用）— 仅 scheduler 写入，
            # 防止对话结果污染前端"机构调研"报告列表（D7 语义一致）
            if state.get("trigger_source") == "scheduler":
                try:
                    from aistock_agent.memory.cache.report_cache import set_report
                    set_report("hot_burst", report_date, dual)
                except Exception:
                    pass

            await _persist_report(state, report_date, dual)
            content = dual

        return {
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                "hot_burst": final_response,
            },
            "final_response": final_response,
        }
    except Exception as e:
        logger.error(
            "agent_run_failed",
            agent="hot_burst_agent",
            error=str(e),
            exc_info=True,
        )
        degraded = "机构调研热门股分析暂时不可用，请稍后重试"
        final_response = degraded
        return {
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                "hot_burst": degraded,
            },
            "final_response": degraded,
        }
    finally:
        _maybe_archive_shadow(
            report_date=report_date,
            as_of=as_of,
            source_data=shadow_source,
            final_response=final_response,
            content=content,
        )
