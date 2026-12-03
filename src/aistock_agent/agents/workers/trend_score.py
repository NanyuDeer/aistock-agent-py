"""趋势股评分 Agent — K线趋势分析 + 4维度评分解读 · 层2编排

工具集：get_trend_score, get_trend_score_detail, get_trend_top_stocks
模型：deep_think（多维度趋势研判）
归档：docs/agent-outputs/trend_score/YYYY-MM-DD-HHMM-analysis.md

T19（2026-12-03，1 档 D1）：RankingArtifact 契约适配（trend_score_ranking）、
capability `INTERACTIVE_ANALYSIS_MODE`（默认 off）+ 影子归档 + 回放接线
（is_replay_mode 只读切片、不跑 LLM）+ 落库规范 ID/血缘（§5.7/§5.8）。
"""

import hashlib
import json
from datetime import datetime
from pathlib import Path

from langchain_core.messages import SystemMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.trend_score_ranking import (
    build_trend_score_ranking_artifact,
)
from aistock_agent.common.replay_mode import is_replay_mode
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.observability.logging import get_logger
from aistock_agent.prompts.workers.trend_score import TREND_SCORE_ANALYST_PROMPT
from aistock_agent.research.contracts.artifact import ParentStatus
from aistock_agent.research.contracts.shadow import ShadowComparisonEnvelope, ShadowSide
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.tools.registry import get_tools
from aistock_agent.utils.date import shanghai_now, shanghai_today
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.report_parser import (
    is_dual_layer_valid,
    parse_dual_layer_response,
    repair_dual_layer_with_llm,
)

logger = get_logger(__name__)

# 趋势股分析归档目录
TREND_SCORE_OUTPUT_DIR = Path("docs/agent-outputs/trend_score")
PERSISTED_TRIGGER_SOURCES = frozenset({"manual", "scheduler"})

# C11 阶段 2：趋势评分只依赖衍生指标类工具
TOOL_CAPABILITIES: tuple[str, ...] = ("indicator",)

#: 趋势榜单端点（回放切片读取与实时预检共用路径，忽略 query 精确匹配）
TREND_TOP_PATH = "/internal/trend/top"


def _interactive_analysis_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("trend_score")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "trend_score", "interactive_analysis", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"trend_score:{report_date}:{digest}"


def _attach_trend_score_lineage(
    content: dict[str, object],
    report_date: str,
    parent_status: ParentStatus,
) -> dict[str, object]:
    """落库前加性写入规范 ID（§5.7/§5.8）。

    返回副本，不改 ``dual_layer_content``（影子 baseline）与 ``final_response``；
    用户可见字段保持不变。trend_score 默认无强制父（可选 sector/review，
    上游读取待 D2 接线），一律空 parent 列表 + ``ok``，不伪造 ``parent_missing``。
    """
    persisted = dict(content)
    persisted.setdefault("judgment_id", f"trend_score:{report_date}")
    persisted.setdefault("artifact_id", f"scorecard_trend:{report_date}")
    persisted["parent_judgment_ids"] = []
    persisted["parent_status"] = parent_status
    persisted["relation"] = None
    return persisted


async def _build_replay_structured(
    *, report_date: str, dual_layer_content: dict[str, object] | None
) -> dict[str, object]:
    """回放态结构化回传：payload → RankingArtifact（不依赖 LLM 与影子 flag）。

    只读切片数据（node_api.get_list 已被 replay_layer 隔离为切片读取）；
    榜单缺失时返回 ``{"status": "insufficient"}``，让 flag_gate 的退化证据
    保护 fail-closed，绝不用空榜单骗分。
    """
    payload: object = None
    try:
        payload = await node_api.get_list(f"{TREND_TOP_PATH}?limit=50")
    except Exception:  # noqa: BLE001 — 回放取数失败按缺失处理
        logger.warning("trend_score_replay_payload_failed", exc_info=True)
    artifact = build_trend_score_ranking_artifact(
        payload=payload,
        dual_layer_content=dual_layer_content,
        report_date=report_date,
        run_started_at=shanghai_now(),
        run_id=f"trend_score:{report_date}:replay",
    )
    if artifact is None:
        return {"status": "insufficient"}
    return artifact.model_dump(mode="json")


async def _maybe_archive_trend_score_shadow(
    *,
    final_response: str,
    dual_layer_content: dict[str, object] | None,
    report_date: str,
    insufficient: bool = False,
    dual_layer_degraded: bool = False,
) -> None:
    """T19 影子归档：仅 capability=shadow 时写统一影子信封。

    只写审计 JSON（baseline=旧链输出 / candidate=RankingArtifact），不改变返回给
    用户的内容、不写数据库；任何异常只告警，绝不阻断趋势评分主流程。
    """
    if _interactive_analysis_mode() != "shadow":
        return
    try:
        run_started_at = shanghai_now()
        payload: object = None
        if not insufficient:
            try:
                payload = await node_api.get_list(f"{TREND_TOP_PATH}?limit=50")
            except Exception:  # noqa: BLE001 — 取数失败按 insufficient 归档
                logger.warning("trend_score_shadow_payload_failed", exc_info=True)

        seed = json.dumps(
            {
                "final_response": final_response,
                "payload": payload or [],
                "dual_layer": dual_layer_content or {},
                "insufficient": insufficient,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = _shadow_run_id(report_date, seed)
        artifact = (
            None
            if insufficient
            else build_trend_score_ranking_artifact(
                payload=payload,
                dual_layer_content=dual_layer_content,
                report_date=report_date,
                run_started_at=run_started_at,
                run_id=run_id,
                dual_layer_degraded=dual_layer_degraded,
            )
        )

        if dual_layer_content and is_dual_layer_valid(dual_layer_content):
            baseline = ShadowSide(
                variant="legacy_trend_score",
                content_type="dual_layer",
                content=dict(dual_layer_content),
            )
        else:
            baseline = ShadowSide(
                variant="legacy_trend_score",
                content_type="markdown",
                content=final_response or None,
            )

        if artifact is not None:
            candidate = ShadowSide(
                variant="trend_score_ranking_v1",
                content_type="json",
                content=artifact.model_dump(mode="json"),
                status="valid",
            )
            evidence_count = len(artifact.items)
            as_of = artifact.as_of.isoformat()
            notes = [f"status={artifact.status}", f"items={len(artifact.items)}"]
        else:
            candidate = ShadowSide(
                variant="trend_score_ranking_v1",
                content_type="json",
                content=None,
                status="insufficient",
            )
            evidence_count = 0
            as_of = run_started_at.isoformat()
            notes = ["insufficient: no usable items"]

        envelope = ShadowComparisonEnvelope(
            feature_id="trend_score",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="trend_score",
            as_of=as_of,
            baseline=baseline,
            candidate=candidate,
            token=None,
            timings=None,
            evidence_count=evidence_count,
            comparison={"changed": True, "notes": notes},
        )
        path = write_run_archive(
            profile="trend_score",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("trend_score_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "trend_score_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


async def run(state: AgentState) -> dict[str, object]:
    """趋势股评分分析：4维度评分 + K线趋势解读"""
    report_date = state.get("report_date") or shanghai_today().isoformat()
    if is_replay_mode():
        # D2 回放：只读切片 + 确定性适配，不跑 LLM（省 token、结果可重复）
        structured = await _build_replay_structured(
            report_date=report_date, dual_layer_content=None
        )
        return {
            "final_response": f"[replay] {json.dumps(structured, ensure_ascii=False)}",
            "structured": structured,
        }
    try:
        # 预检：scheduler 触发时确保趋势评分 Top 数据可用
        # 用户实时请求不预检（避免等待），工具本身有空数据降级处理
        # 注意：/internal/trend/top 返回列表，用 get_list 而非 get（get 仅接受 dict）
        # 不重试不刷新：趋势评分是每日预计算的，无按需刷新接口
        if state.get("trigger_source") == "scheduler":
            top_data = await node_api.get_list(f"{TREND_TOP_PATH}?limit=5")
            if not top_data:
                logger.warning("trend_score_data_unavailable")
                degraded = "趋势股评分分析暂时不可用：评分数据尚未生成，请稍后重试"
                await _maybe_archive_trend_score_shadow(
                    final_response=degraded,
                    dual_layer_content=None,
                    report_date=report_date,
                    insufficient=True,
                )
                return {"final_response": degraded}

        llm = get_deep_think()
        tools = get_tools("trend_score", capabilities=TOOL_CAPABILITIES)
        agent = create_react_agent(llm, tools)

        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("trend_score_agent"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=TREND_SCORE_ANALYST_PROMPT),
                        *state.get("messages", [])[-5:],
                    ]
                }
            )

        final_response = extract_final_ai_response(result.get("messages", []))

        # 归档到文件（供后续复盘分析使用）
        dual_layer_content: dict[str, object] | None = None
        if final_response:
            _archive_trend_score(final_response)
            dual_layer_degraded = False
            # 持久化到数据库（手动或 scheduler 触发时，供 broadcast_agent 等下游读取）
            if state.get("trigger_source") in PERSISTED_TRIGGER_SOURCES:
                dual_layer_content = parse_dual_layer_response(final_response)
                if not is_dual_layer_valid(dual_layer_content):
                    logger.info("trend_score_dual_layer_repair_attempt")
                    repaired = await repair_dual_layer_with_llm(final_response)
                    if repaired:
                        dual_layer_content = repaired
                        logger.info("trend_score_dual_layer_repair_success")
                    else:
                        # repair 失败时降级：用 LLM 原文填充 summary，保证前端能渲染
                        logger.warning("trend_score_dual_layer_repair_failed_fallback_to_text")
                        dual_layer_degraded = True
                        dual_layer_content = {
                            "display_report": {
                                "summary": "趋势股评分分析（结构异常，详见下文）",
                                "details": final_response,
                            },
                            "podcast_brief": "",
                            "schema_version": "2.0",
                        }
                # §5.8：落库前写规范 ID；只写副本，旧链内存对象不变
                await node_api.save_analysis_report(
                    report_type="trend_score",
                    report_date=report_date,
                    content=_attach_trend_score_lineage(
                        dual_layer_content, report_date, "ok"
                    ),
                    data_source="trend_score_agent",
                )
            else:
                # 交互请求无落库，但仍解析旧链结构供影子对比
                dual_layer_content = parse_dual_layer_response(final_response)
            await _maybe_archive_trend_score_shadow(
                final_response=final_response,
                dual_layer_content=dual_layer_content,
                report_date=report_date,
                dual_layer_degraded=dual_layer_degraded,
            )

        # 写入 analysis_reports 供 broadcast_agent 使用
        return {
            "final_response": final_response,
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                "trend_score": final_response,
            },
        }
    except Exception as e:
        logger.error("agent_run_failed", agent="trend_score", error=str(e), exc_info=True)
        degraded = "趋势股评分分析暂时不可用，请稍后重试"
        await _maybe_archive_trend_score_shadow(
            final_response=degraded,
            dual_layer_content=None,
            report_date=report_date,
            insufficient=True,
        )
        return {"final_response": degraded}


def _archive_trend_score(content: str) -> None:
    """将趋势股分析报告归档到文件（供后续复盘分析使用）"""
    try:
        TREND_SCORE_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y-%m-%d-%H%M")
        filepath = TREND_SCORE_OUTPUT_DIR / f"{timestamp}-analysis.md"
        filepath.write_text(content, encoding="utf-8")
        logger.info("trend_score_archived", path=str(filepath))
    except Exception as e:
        # 归档失败不阻塞主流程
        logger.warning("trend_score_archive_failed", error=str(e))
