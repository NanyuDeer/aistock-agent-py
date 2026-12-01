"""播报 Agent — 双人对话播报生成 · 层2编排

从数据库（scheduler 链路）或 state.analysis_reports（实时请求）集合各 Agent 分析结果，
生成 host + analyst 对话，并通过 Node.js 内部接口生成双人语音。
模型：deep_think（对话式播报生成）
"""

import json
import re
from typing import Literal

from langchain_core.messages import SystemMessage

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.agents.workers.broadcast_dual_layer import build_evening_dual_layer
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think
from aistock_agent.observability.logging import get_logger
from aistock_agent.prompts.workers.broadcast import (
    BROADCAST_ANALYST_PROMPT,
    EVENING_BROADCAST_ANALYST_PROMPT,
)
from aistock_agent.research.contracts.shadow import (
    ShadowComparisonEnvelope,
    ShadowSide,
    ShadowStatus,
)
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.utils.message import extract_final_ai_response
from aistock_agent.utils.report_parser import extract_display_report, extract_podcast_brief

logger = get_logger(__name__)


def _scheduled_brief_type(state: AgentState) -> Literal["morning", "evening"]:
    """Return the scheduler brief type, defaulting invalid values to morning."""
    return "evening" if state.get("brief_type") == "evening" else "morning"


def _briefing_contract_mode() -> str:
    """读取 capability 枚举（§6.3）：manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("broadcast")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "broadcast", "briefing_contract", manifest)


def _shadow_run_id(report_date: str, seed: str) -> str:
    """同日不同内容使用不同 run_id，避免影子档案互相覆盖。"""
    import hashlib

    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()[:8]
    return f"broadcast:{report_date}:evening:{digest}"


def _maybe_archive_broadcast_shadow(
    *,
    dialogue_text: str,
    brief_report: dict[str, object] | None,
    audio_path: str | None,
    report_date: str,
    audio_expected: bool,
) -> None:
    """BROADCAST-EVENING-01 影子归档：仅 evening 分支 + capability=shadow 时写。

    只写审计 JSON（baseline=旧链 broadcast.v1 / candidate=DualLayerScript），不改变
    落库内容、音频生成与返回文本；任何异常只告警，绝不阻断播报主流程。
    """
    if _briefing_contract_mode() != "shadow":
        return
    try:
        dialogue = _parse_dialogue(dialogue_text)
        legacy_payload: dict[str, object] = {
            "schema_version": "broadcast.v1",
            "brief_type": "evening",
            "dialogue": dialogue,
            "audio_path": audio_path,
        }
        seed = json.dumps(
            {
                "dialogue": dialogue,
                "brief": (brief_report or {}).get("content"),
                "audio_path": audio_path,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        run_id = _shadow_run_id(report_date, seed)
        artifact = build_evening_dual_layer(
            dialogue_text=dialogue_text,
            dialogue=dialogue,
            brief_report=brief_report,
            audio_path=audio_path,
            report_date=report_date,
            run_id=run_id,
            audio_expected=audio_expected,
        )
        candidate_status: ShadowStatus = (
            "insufficient" if artifact.status == "insufficient" else "valid"
        )
        container = ShadowComparisonEnvelope(
            feature_id="broadcast",
            report_date=report_date,
            slot="post",
            run_id=run_id,
            profile="broadcast_evening",
            as_of=artifact.as_of.isoformat(),
            baseline=ShadowSide(
                variant="legacy_broadcast",
                content_type="json",
                content=legacy_payload,
            ),
            candidate=ShadowSide(
                variant="broadcast_dual_layer_v1",
                content_type="dual_layer",
                content=artifact.model_dump(mode="json"),
                status=candidate_status,
            ),
            token=None,
            timings=None,
            evidence_count=len(artifact.evidence_ids),
            comparison={
                "changed": True,
                "notes": [
                    f"status={artifact.status}",
                    f"parent_status={artifact.parent_status}",
                ],
            },
        )
        path = write_run_archive(
            profile="broadcast",
            run_id=run_id,
            report_date=report_date,
            payload=container.model_dump(mode="json"),
        )
        logger.info("broadcast_judgment_shadow", path=str(path), report_date=report_date)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning(
            "broadcast_judgment_shadow_failed",
            report_date=report_date,
            exc_info=True,
        )


def _report_text(value: object, default: str) -> str:
    """state.analysis_reports 取值兜底：仅非空字符串直接采用，否则回退 default。

    analysis_reports 的值类型是 object（可能缺键/None/非字符串）。旧写法
    `dict.get(key, default)` 在「键存在但值为 None/非 str」时会返回该脏值，随后
    `str.replace(..., None)` 抛 TypeError；这里显式收窄（等价于 `or default` 语义，
    并额外挡住非 str），既消类型告警又抗未来脏值。
    """
    return value if isinstance(value, str) and value else default


def _format_evening_brief_for_prompt(report: dict[str, object] | None) -> str:
    """Format valid controlled evening-brief items as prompt facts."""
    unavailable = "晚报事实输入暂不可用；请明确说明当前数据不足以判断。"
    if not isinstance(report, dict):
        return unavailable

    content = report.get("content")
    if not isinstance(content, dict) or content.get("schema_version") != "brief.v1":
        return unavailable

    items = content.get("items")
    if not isinstance(items, list):
        return unavailable

    pairs: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        conclusion = item.get("conclusion")
        if (
            isinstance(title, str)
            and title.strip()
            and isinstance(conclusion, str)
            and conclusion.strip()
        ):
            pairs.append(f"{title.strip()}：{conclusion.strip()}")
    return "\n".join(pairs) if pairs else unavailable


def _parse_dialogue(text: str) -> list[dict[str, str]]:
    """解析 LLM 输出为 dialogue 数组（符合 broadcast.v1 schema）。

    LLM prompt 要求输出 JSON 数组 [{"role":"host","content":"...","tone":"neutral"}, ...]。
    本函数容错解析：
    1. 尝试 JSON 解析（去除 markdown fence）
    2. 失败则按"主持人/host/分析师/analyst"关键词分割纯文本为对话行
    3. 都失败则整段作为 host 单行对话

    后端校验要求：role ∈ {host, analyst}，content 非空字符串。
    详见 aistock-app-api/src/core/routes/internal.ts isValidatedBroadcastReport。
    """
    if not text or not text.strip():
        return [{"role": "host", "content": "今日播报暂无内容"}]

    # 策略 1: JSON 解析（去除 markdown fence）
    cleaned = re.sub(r'```(?:json)?\s*\n?', '', text)
    cleaned = re.sub(r'\n?\s*```', '', cleaned).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list) and parsed:
            dialogue: list[dict[str, str]] = []
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                role = item.get("role")
                content = item.get("content")
                if role in ("host", "analyst") and isinstance(content, str) and content.strip():
                    dialogue.append({"role": role, "content": content.strip()})
            if dialogue:
                return dialogue
    except (json.JSONDecodeError, TypeError):
        pass

    # 策略 2: 正则匹配 JSON 数组块
    match = re.search(r'\[.*\]', cleaned, re.DOTALL)
    if match:
        try:
            parsed = json.loads(match.group(0))
            if isinstance(parsed, list) and parsed:
                dialogue = []
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    role = item.get("role")
                    content = item.get("content")
                    if role in ("host", "analyst") and isinstance(content, str) and content.strip():
                        dialogue.append({"role": role, "content": content.strip()})
                if dialogue:
                    return dialogue
        except (json.JSONDecodeError, TypeError):
            pass

    # 策略 3: 纯文本按角色关键词分割（LLM 未输出 JSON 时的降级）
    # 匹配 "主持人：xxx" 或 "host: xxx" 或 "分析师：xxx" 开头的段落
    lines = re.split(r'(?=(?:主持人|host|分析师|analyst)[：:])', text, flags=re.IGNORECASE)
    dialogue = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        m = re.match(r'(主持人|host|分析师|analyst)[：:]\s*(.*)', line, re.IGNORECASE | re.DOTALL)
        if m:
            role_raw = m.group(1).lower()
            role = (
                "analyst"
                if role_raw.startswith("分析") or role_raw.startswith("analyst")
                else "host"
            )
            content = m.group(2).strip()
            if content:
                dialogue.append({"role": role, "content": content})
        else:
            # 无角色前缀的行，归为 host
            if dialogue:
                dialogue[-1]["content"] += f"\n{line}"
            else:
                dialogue.append({"role": "host", "content": line})
    if dialogue:
        return dialogue

    # 策略 4: 兜底，整段作为 host 单行
    return [{"role": "host", "content": text.strip()[:500]}]


async def _fetch_report_from_db(report_type: str, report_date: str) -> str | None:
    """从数据库读取分析报告的播报摘要

    优先读取 podcast_brief（schema_version 2.0 双层结构），
    如果没有则降级读取 display_report（兼容 1.0 单层结构）。

    Args:
        report_type: 报告类型 (morning/wind_leader/hot_burst)
        report_date: 报告日期 (YYYY-MM-DD)

    Returns:
        播报摘要文本，或 None（不存在）
    """
    data = await node_api.get_analysis_report(report_type, report_date)
    content = data.get("content") if data else None
    if not isinstance(content, dict):
        return None

    # 优先读取 podcast_brief（2.0 双层结构）
    brief = extract_podcast_brief(content)
    if brief:
        return brief

    # 降级读取 display_report（兼容 1.0 单层 text 字段）
    display = extract_display_report(content)
    if display:
        # 截取前 500 字作为降级播报材料，避免 token 过多
        return display[:500] if len(display) > 500 else display

    return None


async def run(state: AgentState) -> dict[str, object]:
    """播报生成：集合各 Agent 分析结果，生成双人对话播报内容

    流程：
    1. scheduler 触发时从数据库读取晨报、风口、机构调研报告；
       实时请求时从 state.analysis_reports 读取
    2. 调用 deep_think 生成双人对话文本
    3. scheduler 链路通过 Node.js 生成双人语音
    4. 返回对话文本 + 音频路径

    Returns:
        dict: {"final_response": 对话文本, "audio_path": 音频路径}
    """
    try:
        report_date = state.get("report_date")
        analysis_reports = state.get("analysis_reports", {})
        scheduled_brief_type = _scheduled_brief_type(state)

        # scheduler 链路：从数据库读取报告
        morning_report = None
        wind_leader_report = None
        hot_burst_report = None
        trend_score_report = None
        evening_brief_report: dict[str, object] | None = None
        if report_date and scheduled_brief_type == "evening":
            evening_brief_report = await node_api.get_analysis_report("brief_evening", report_date)
            logger.info(
                "broadcast_evening_brief_from_db",
                report_date=report_date,
                has_evening_brief=bool(evening_brief_report),
            )
        elif report_date:
            morning_report = await _fetch_report_from_db("morning", report_date)
            wind_leader_report = await _fetch_report_from_db("wind_leader", report_date)
            hot_burst_report = await _fetch_report_from_db("hot_burst", report_date)
            trend_score_report = await _fetch_report_from_db("trend_score", report_date)
            logger.info(
                "broadcast_reports_from_db",
                report_date=report_date,
                has_morning=bool(morning_report),
                has_wind_leader=bool(wind_leader_report),
                has_hot_burst=bool(hot_burst_report),
                has_trend_score=bool(trend_score_report),
            )

        if scheduled_brief_type == "evening":
            evening_brief = _format_evening_brief_for_prompt(evening_brief_report)
            prompt = EVENING_BROADCAST_ANALYST_PROMPT.replace("{{EVENING_BRIEF}}", evening_brief)
            user_content = "生成今日收盘播报"
        else:
            # 降级到 state.analysis_reports（实时请求或数据库未命中）
            if not morning_report:
                morning_report = _report_text(analysis_reports.get("morning"), "暂无晨报")
            if not wind_leader_report:
                wind_leader_report = _report_text(
                    analysis_reports.get("wind_leader"), "暂无长线风口分析"
                )
            if not hot_burst_report:
                hot_burst_report = _report_text(
                    analysis_reports.get("hot_burst"), "暂无机构调研分析"
                )
            if not trend_score_report:
                trend_score_report = _report_text(
                    analysis_reports.get("trend_score"), "暂无趋势股评分分析"
                )
            # 构造提示词（占位符替换）。与上方兜底同处一个分支，使类型检查据此把四个
            # 变量收窄为 str（跨两个 `if scheduled_brief_type` 分支 mypy 无法关联收窄）。
            prompt = BROADCAST_ANALYST_PROMPT.replace(
                "{{MORNING_BRIEF}}", morning_report
            ).replace(
                "{{WIND_LEADER}}", wind_leader_report
            ).replace(
                "{{HOT_BURST}}", hot_burst_report
            ).replace(
                "{{TREND_SCORE}}", trend_score_report
            )
            user_content = "生成今日盘前播报"

        logger.info(
            "broadcast_agent_start",
            report_date=report_date,
            has_morning=bool(morning_report),
            has_wind_leader=bool(wind_leader_report),
            has_hot_burst=bool(hot_burst_report),
            has_trend_score=bool(trend_score_report),
        )

        # Step 1: 生成双人对话文本
        llm = get_deep_think()
        response = await llm.ainvoke([
            SystemMessage(content=prompt),
            {"role": "user", "content": user_content},
        ])

        dialogue_text = extract_final_ai_response([response])
        logger.info("broadcast_dialogue_generated", dialogue_length=len(dialogue_text))

        # Step 2: scheduler 链路先持久化文本，再由 Node.js 生成音频
        # 必须构造 broadcast.v1 schema 以通过后端 isValidatedBroadcastReport 校验：
        # - schema_version: "broadcast.v1"
        # - brief_type: "morning"|"evening"
        # - dialogue: [{role, content}, ...]
        # - source_brief: {id, report_type, report_date, as_of}（来自 brief_{brief_type} 报告）
        # - degraded / missing_sources：与源 brief 一致
        # - audio_path: None（generate-audio 端点会 UPDATE 写入）
        # 详见 aistock-app-api/src/core/routes/internal.ts:1168-1213, 1274-1301
        audio_path: str | None = None
        if state.get("trigger_source") == "scheduler" and report_date:
            brief_type = scheduled_brief_type
            report_type = f"broadcast_{brief_type}"
            try:
                # 查询源 brief 报告，获取 source_brief 必需字段
                source_brief_report = await node_api.get_analysis_report(
                    f"brief_{brief_type}", report_date
                )
                # 解析 LLM 输出为 dialogue 数组
                dialogue = _parse_dialogue(dialogue_text)

                # 构造 broadcast.v1 content
                content: dict[str, object] = {
                    "schema_version": "broadcast.v1",
                    "brief_type": brief_type,
                    "dialogue": dialogue,
                    "audio_path": None,
                }

                # 先取内容再 isinstance 收窄（原内联 source_brief_report.get("content")
                # 无法把 brief_content 收窄为 dict → 后续 .get 触发 attr-defined）；
                # 保留 source_brief_report 真值判断以维持其非空收窄（下方读 .get("id")）。
                brief_content = (
                    source_brief_report.get("content") if source_brief_report else None
                )
                if source_brief_report and isinstance(brief_content, dict):
                    content["source_brief"] = {
                        "id": source_brief_report.get("id"),
                        "report_type": f"brief_{brief_type}",
                        "report_date": report_date,
                        "as_of": brief_content.get("as_of"),
                    }
                    content["degraded"] = brief_content.get("degraded", False)
                    missing = brief_content.get("missing_sources")
                    content["missing_sources"] = missing if isinstance(missing, list) else []
                else:
                    # brief 报告不存在时，标记为降级
                    content["source_brief"] = {
                        "id": None,
                        "report_type": f"brief_{brief_type}",
                        "report_date": report_date,
                        "as_of": None,
                    }
                    content["degraded"] = True
                    content["missing_sources"] = [f"brief_{brief_type}"]

                saved = await node_api.save_analysis_report(
                    report_type=report_type,
                    report_date=report_date,
                    content=content,
                    data_source="broadcast_agent",
                )
                if saved is not None:
                    audio_data = await node_api.post(
                        "/internal/briefing/generate-audio",
                        {"date": report_date, "brief_type": brief_type},
                        timeout=300.0,
                    )
                    raw_audio_path = audio_data.get("audio_path") if audio_data else None
                    if isinstance(raw_audio_path, str):
                        audio_path = raw_audio_path
                logger.info(
                    "broadcast_report_persisted",
                    report_type=report_type,
                    report_date=report_date,
                    audio_generated=bool(audio_path),
                    has_source_brief=bool(source_brief_report),
                )
            except Exception as persist_err:
                logger.error("broadcast_persist_failed", error=str(persist_err))

        # BROADCAST-EVENING-01：契约影子（默认 off；morning 分支不在本 Packet 范围）
        if scheduled_brief_type == "evening":
            if not report_date:
                # manual/interactive 缺 report_date 时无法确定性归档：显式告警，不静默跳过
                logger.warning(
                    "broadcast_shadow_skipped",
                    reason="report_date_missing",
                    trigger_source=state.get("trigger_source"),
                )
            else:
                if _briefing_contract_mode() == "active":
                    logger.warning(
                        "broadcast_briefing_contract_active_unsupported",
                        report_date=report_date,
                    )
                _maybe_archive_broadcast_shadow(
                    dialogue_text=dialogue_text,
                    brief_report=evening_brief_report,
                    audio_path=audio_path,
                    report_date=report_date,
                    audio_expected=state.get("trigger_source") == "scheduler",
                )

        return {
            "final_response": dialogue_text,
            "dialogue_text": dialogue_text,
            "audio_path": audio_path,
        }
    except Exception as e:
        logger.error("agent_run_failed", agent="broadcast", error=str(e), exc_info=True)
        return {"final_response": "播报生成暂时不可用，请稍后重试"}
