"""事件传导链分析 Agent — v3 模块化版本 · 层2编排

将事件分析拆分为 5 个独立 LLM 调用，通过 transform_to_frontend 对齐前端格式。

调用流程：
1. Understanding (flash, no tools)      → 事件理解
2. Transmission (deep, ReAct + tools)    → 传导路径
3. History     (flash, ReAct + tools)    → 历史复盘
4. Investment  (flash, no tools)         → 投资建议
5. Podcast     (flash, no tools)         → 播报摘要
"""

import hashlib
import json
from dataclasses import dataclass
from datetime import date
from typing import Literal, cast, overload

import structlog
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.prebuilt import create_react_agent

from aistock_agent.agents.manifest import load_manifest
from aistock_agent.agents.rollout import resolve_capability
from aistock_agent.common.replay_mode import is_replay_mode
from aistock_agent.common.run_archive import write_run_archive
from aistock_agent.config import settings
from aistock_agent.domain.event.event_graph_resolver import resolve_industry_graph_evidence
from aistock_agent.domain.event.event_persister import persist_event_report
from aistock_agent.memory.cache.cache import get_cached_event, set_cached_event
from aistock_agent.memory.state.schema import AgentState
from aistock_agent.model.llm import get_deep_think, get_quick_think
from aistock_agent.projection.event import (
    build_event_judgment,
    build_event_report_artifact,
    event_gate_structured,
)
from aistock_agent.prompts.general.system import SYSTEM_PROMPT
from aistock_agent.prompts.workers.event import (
    EVENT_HISTORY_PROMPT,
    EVENT_INVESTMENT_PROMPT,
    EVENT_PODCAST_PROMPT,
    EVENT_TRANSMISSION_PROMPT,
    EVENT_UNDERSTANDING_PROMPT,
)
from aistock_agent.research.contracts import (
    ReportArtifact,
    ShadowComparisonEnvelope,
    ShadowSide,
)
from aistock_agent.tools.policy import tool_policy_scope
from aistock_agent.tools.registry import get_tools
from aistock_agent.utils.date import shanghai_now, shanghai_today
from aistock_agent.utils.message import extract_last_human_message
from aistock_agent.utils.output_parser import _parse_json, transform_to_frontend

logger = structlog.get_logger()


# ── EVENT-D1-01：capability 枚举（§6.3），替代 worker 级布尔 ──
def _attribution_mode() -> str:
    """读取 ``ATTRIBUTION_MODE``（§6.3）；manifest 缺失/非法一律 off（fail-closed）。"""
    try:
        manifest = load_manifest("event")
    except (FileNotFoundError, ValueError, OSError):
        return "off"
    return resolve_capability(settings, "event", "attribution", manifest)


def _c_plus_enabled() -> bool:
    """C+ 链路（传导反证 + 单写者裁决）是否启用。

    新入口：``ATTRIBUTION_MODE=shadow|active``。
    兼容旧入口：``EVENT_V4_ENHANCEMENT=true``（D4 前保留，避免服务器旧 env 失效）。
    """
    if _attribution_mode() in ("shadow", "active"):
        return True
    return bool(settings.event_v4_enhancement)


# 前端对齐的工具集名称
_TOOL_GROUP = "event"

# C11 阶段 2：事件传导需要行情锚定 + 新闻检索 + 关系（产业链/行业匹配）
TOOL_CAPABILITIES: tuple[str, ...] = ("quote", "news", "relation")
_INDUSTRY_GRAPH_MISSING_BOUNDARY = "本次未取得 IndustryKG 图谱事实，上下游关系未展开，不能补造。"
_INDUSTRY_GRAPH_DEGRADED_STATUSES = {
    "invalid_input",
    "not_found",
    "authentication_failed",
    "upstream_failed",
    "timeout",
    "request_failed",
    "invalid_response",
}
_INDUSTRY_GRAPH_BOUNDARY_VERSION = "one_hop_v1"

# ── EVENT_V4_ENHANCEMENT：传导链反证（debate_gate 适配传导链）+ 单写者裁决 ──
# 反证对象是"传导链"（这条传导是否被其他因素抵消），不是 review 的候选类别。
# 只基于输入已给事实（understanding + transmission）找反证，禁止臆造外部事实。

_EVENT_TRANSMISSION_COUNTER_PROMPT = SYSTEM_PROMPT + """

你是红队反证分析师。给定事件理解与传导链分析结果，找出能推翻或削弱该传导链的反证。

## 输入

- 事件理解：{understanding}
- 传导分析：{transmission}

## 任务

1. 识别传导链的主传导路径（chain 中 impactStrength 最高的行业及其 mechanism）。
2. 找出"这条传导是否被其他因素抵消"的反证——例如：传导链内部逻辑矛盾、
   影响强度与机制不匹配、输入事实中已提及的抵消因素（如需求本就疲弱、估值已高、
   政策执行不确定等）。
3. 判断反证强度，给出传导链的整体置信度。

## 输出格式

严格输出 JSON，不要其他文字：
{
  "counter_points": ["反证1", "反证2"],
  "counter_note": "反证说明（一句话）",
  "transmission_confidence": "high|medium|low"
}

## 硬约束
- 反证只能基于输入中已有的事实（事件理解 + 传导分析的 mechanism/variables/chain/
  industryGraphEvidence），禁止臆造输入之外的外部事实。
- 无有效反证时 counter_points 输出空数组，transmission_confidence 保持 high。
- 不得因"找不到反证"就无中生有。
- 只输出 JSON 对象，不要 markdown 代码块包裹，不要多余文字
"""

# 单写者裁决：汇总 5 步（理解/传导/历史）+ 反证，单写最终 investment 结论。
# 输出形状与 EVENT_INVESTMENT_PROMPT 完全一致，下游 transform_to_frontend 不变。
_EVENT_JUDGMENT_PROMPT = SYSTEM_PROMPT + """

你是单写者裁决分析师。汇总事件理解、传导链、历史复盘与反证，单写最终投资裁决。

## 输入

- 事件理解：{understanding}
- 传导分析：{transmission}
- 历史验证：{history}
- 传导反证：{counter}

## 任务

1. 读入四部分输入，结合反证判断传导链主路径是否仍成立（反证是否削弱了主传导）。
2. 单写最终投资观点——你是唯一写出最终结论的人，前面各步只提供中间产物。

## 输出格式

严格输出 JSON，不要其他文字：
{
  "conclusion": "XX行业受益/承压，短期/中期/长期景气改善/承压",
  "keyPoints": ["支撑该判断的核心逻辑要点"],
  "focusIndustries": [
    {
      "name": "行业名",
      "direction": "positive（利好）/ negative（利空）",
      "reason": "≤80字理由"
    }
  ],
  "opportunities": ["投资机会描述"],
  "risks": ["风险提示"],
  "rating": "positive（看好）/ neutral（中性）/ negative（看空）"
}

## 硬约束
- conclusion ≤40 字，模板："XX行业受益/承压，X期景气改善/承压"
- keyPoints 2-4 条，每条 15-30 字
- focusIndustries 1-5 条；opportunities 1-3 条；risks 1-3 条
- rating 必填：positive / neutral / negative
- **focusIndustries 必须可追溯到传导分析（transmission.chain）**：
  - 只能输出 chain 中出现的行业，或与 chain 行业存在同源细分关系的行业
  - industryGraphEvidence 仅代表产业关联事实，不得单独作为投资机会行业来源
  - 禁止根据事件关键词、原始新闻文本或历史案例自行推断 chain 之外的受益行业
- **当 transmission.chain 为空时**（传导分析未形成明确行业传导）：
  - focusIndustries 必须返回 []；opportunities 必须返回 []；rating 必须返回 neutral
  - conclusion 说明"事件未形成明确行业传导，暂不提供具体行业投资机会"
- 裁决需明确"反证是否削弱了主传导"：若 counter_points 非空且削弱主传导，
  conclusion/risks 必须体现该反证（如降低确定性、增加风险提示），
  不得引入输入之外的事实。
- 只输出 JSON 对象，不要 markdown 代码块包裹，不要多余文字
"""

# ── 事件短标题生成（2026-08-14：title 与 summary 语义分离） ──
# content.title 语义从"summary[:50] 截断残片"改为"LLM 独立生成的简短事件标题"：
#   - title   = AI 生成的短标题（新闻标题风格，20~30 字，≤30 字）
#   - summary = AI 生成的事件概述（≤100 字，解释"事件改变了什么"）
#   - source  = 原文 URL（不变）
# 标题生成全部为确定性逻辑，不新增 LLM 调用。
_EVENT_TITLE_LIMIT = 30
_MAJOR_EVENT_PREFIX = "请分析以下重大事件："
_EVENT_OVERVIEW_MARKER = "\n\n事件概述："
_EVENT_LINK_MARKER = "\n\n原文链接："
_TITLE_QUOTES = '"\'“”‘’《》'
_TITLE_BOUNDARY_CHARS = "。！？；，、"


def _clean_title_text(text: str) -> str:
    """清理标题：去除首尾空白与多余引号/书名号包装。"""
    text = (text or "").strip()
    text = text.strip(_TITLE_QUOTES)
    return text.strip()


def _safe_shorten_title(text: str, limit: int = _EVENT_TITLE_LIMIT) -> str:
    """异常长度保护：优先在完整标点边界缩短，避免机械截断产生半句话。

    正常 LLM title 已由 Prompt 约束 ≤30 字；此函数仅防御异常输出，
    保证标题有界（不超过 limit）且尽量保留完整短语。
    """
    text = _clean_title_text(text)
    if not text:
        return ""
    if len(text) <= limit:
        return text
    # 在 limit 内找最后一个标点边界（句子级优先），在其后断开并去掉悬空分句标点
    for i in range(limit - 1, 0, -1):
        if text[i] in _TITLE_BOUNDARY_CHARS:
            candidate = text[: i + 1].rstrip("，、；")
            if candidate:
                return candidate
    return text[:limit]


def _extract_original_title(user_msg: str) -> str:
    """从 event_conduction 构造的 user_msg 中提取原始事件标题。

    event_conduction._build_event_message 拼接格式：
      "请分析以下重大事件：{title}\n\n事件概述：{summary}\n\n原文链接：{url}"
    仅当命中前缀时提取；chat/手动入口的原始消息不匹配时返回空串。
    """
    if not user_msg or not user_msg.startswith(_MAJOR_EVENT_PREFIX):
        return ""
    rest = user_msg[len(_MAJOR_EVENT_PREFIX):]
    for marker in (_EVENT_OVERVIEW_MARKER, _EVENT_LINK_MARKER):
        idx = rest.find(marker)
        if idx >= 0:
            rest = rest[:idx]
            break
    return rest.strip()


def _extract_first_sentence(summary: str, limit: int = _EVENT_TITLE_LIMIT) -> str:
    """从 summary 提取第一句作为短标题（完整句边界 + 长度保护）。"""
    for sep in ("。", "！", "？"):
        idx = summary.find(sep)
        if idx > 0:
            return _safe_shorten_title(summary[: idx + 1], limit)
    return _safe_shorten_title(summary, limit)


def _build_event_title(
    understanding: dict[str, object] | None,
    user_msg: str,
    *,
    limit: int = _EVENT_TITLE_LIMIT,
) -> str:
    """生成事件短标题（正常 20~30 字，异常有界，全部确定性逻辑）。

    优先级：
    1. LLM 生成的 title（EVENT_UNDERSTANDING_PROMPT 新字段）
    2. 原始事件标题（从 event_conduction user_msg 前缀提取）
    3. summary 首句（完整句边界，非机械截取）
    4. summary 安全缩短（标点边界保护）
    全部缺失返回空串（不阻断落库，event_generated 判定逻辑不变）。
    """
    if isinstance(understanding, dict):
        raw_title = understanding.get("title")
        if isinstance(raw_title, str) and raw_title.strip():
            return _safe_shorten_title(raw_title, limit)

    original = _extract_original_title(user_msg)
    if original:
        return _safe_shorten_title(original, limit)

    if isinstance(understanding, dict):
        raw_summary = understanding.get("summary")
        if isinstance(raw_summary, str) and raw_summary.strip():
            summary = raw_summary.strip()
            first = _extract_first_sentence(summary, limit)
            if first:
                return first
            return _safe_shorten_title(summary, limit)

    return ""


@dataclass(frozen=True)
class _ToolCallResult:
    """ReAct 最终文本及 Transmission 可审计工具证据。"""

    parsed: dict[str, object] | list[object] | None
    industry_graph_evidence: list[dict[str, object]]


# ── 内部辅助函数 ──


@overload
async def _call_llm_no_tools(
    system_prompt: str,
    user_msg: str,
    model: str = "flash",
    *,
    raw_text: Literal[True],
) -> str | None: ...


@overload
async def _call_llm_no_tools(
    system_prompt: str,
    user_msg: str,
    model: str = "flash",
    *,
    raw_text: Literal[False] = False,
) -> dict[str, object] | None: ...


async def _call_llm_no_tools(
    system_prompt: str,
    user_msg: str,
    model: str = "flash",
    *,
    raw_text: bool = False,
) -> dict[str, object] | str | None:
    """调用 LLM（不带工具），返回解析后的 dict、原始文本或 None。

    使用 flash 模型做快速理解/投资/播报；deep 模型仅在需要时使用。
    raw_text=True 时跳过 JSON 解析，直接返回原始文本（供播报等非 JSON 场景）。
    """
    try:
        llm = get_deep_think() if model == "deep" else get_quick_think()
        result = await llm.ainvoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_msg),
            ]
        )
        text = cast(str, result.content) if hasattr(result, "content") else str(result)
        if raw_text:
            return text
        parsed = _parse_json(text)
        if isinstance(parsed, dict):
            return parsed
        logger.warning("llm_no_tools_not_dict", text_preview=text[:200])
        return None
    except Exception:
        logger.exception("llm_call_no_tools_failed", model=model)
        return None


def _extract_industry_graph_evidence(messages: object) -> list[dict[str, object]]:
    """只从 IndustryKG 工具消息提取结构化图谱证据。"""
    if not isinstance(messages, list):
        return []

    evidence: list[dict[str, object]] = []
    for message in messages:
        if not isinstance(message, ToolMessage) or message.name != "get_industry_chain":
            continue
        if not isinstance(message.content, str):
            evidence.append(_invalid_industry_graph_evidence())
            continue
        try:
            parsed = json.loads(message.content)
        except (json.JSONDecodeError, TypeError):
            evidence.append(_invalid_industry_graph_evidence())
            continue
        if isinstance(parsed, dict) and _is_valid_industry_graph_evidence(parsed):
            evidence.append(parsed)
        else:
            evidence.append(_invalid_industry_graph_evidence())
    return evidence


def _is_valid_industry_graph_evidence(evidence: dict[str, object]) -> bool:
    """校验 Transmission 可消费的 IndustryKG 一跳证据骨架。"""
    status = evidence.get("status")
    missing_boundary = evidence.get("missingBoundary")
    if not isinstance(status, str) or evidence.get("scope") != "one_hop":
        return False

    if status == "found":
        industry = evidence.get("industry")
        upstream = evidence.get("upstream")
        downstream = evidence.get("downstream")
        if (
            evidence.get("degraded") is not False
            or evidence.get("source") != "IndustryKGService"
            or not isinstance(upstream, list)
            or not isinstance(downstream, list)
        ):
            return False
        return (
            _is_valid_industry_node(industry)
            and all(
                _is_valid_industry_node(node, requires_leading_stocks=True)
                for node in upstream
            )
            and all(
                _is_valid_industry_node(node, requires_leading_stocks=True)
                for node in downstream
            )
        )

    return (
        status in _INDUSTRY_GRAPH_DEGRADED_STATUSES
        and evidence.get("degraded") is True
        and evidence.get("source") is None
        and evidence.get("industry") is None
        and evidence.get("upstream") is None
        and evidence.get("downstream") is None
        and isinstance(missing_boundary, str)
        and bool(missing_boundary.strip())
    )


def _is_valid_industry_node(value: object, *, requires_leading_stocks: bool = False) -> bool:
    """校验 IndustryKG 行业节点的最小身份字段。"""
    if not isinstance(value, dict):
        return False
    industry_id = value.get("id")
    name = value.get("name")
    if not (
        isinstance(industry_id, str)
        and industry_id.strip()
        and isinstance(name, str)
        and name.strip()
    ):
        return False
    return not requires_leading_stocks or isinstance(value.get("leadingStocks"), list)


def _not_queried_industry_graph_evidence() -> dict[str, object]:
    """在 Transmission 未调用图谱工具时标明事实边界。"""
    return {
        "status": "not_queried",
        "degraded": True,
        "scope": "one_hop",
        "source": None,
        "industry": None,
        "upstream": None,
        "downstream": None,
        "graphVersion": None,
        "updatedAt": None,
        "missingBoundary": _INDUSTRY_GRAPH_MISSING_BOUNDARY,
    }


def _invalid_industry_graph_evidence() -> dict[str, object]:
    """在已调用图谱工具但响应不可解析时标明无效响应边界。"""
    return {**_not_queried_industry_graph_evidence(), "status": "invalid_response"}


async def _call_llm_with_tools(
    system_prompt: str,
    user_msg: str,
    model: str = "flash",
) -> _ToolCallResult | None:
    """调用 ReAct agent（带工具），返回最终 JSON 与 IndustryKG 工具证据。

    Transmission 使用 deep 模型；History 使用 flash 模型。
    """
    try:
        llm = get_deep_think() if model == "deep" else get_quick_think()
        tools = get_tools(_TOOL_GROUP, capabilities=TOOL_CAPABILITIES)
        agent = create_react_agent(llm, tools)
        # C11 阶段 3：声明当前 agent，供工具执行前做「agent × 工具」授权检查。
        with tool_policy_scope("event_analyst"):
            result = await agent.ainvoke(
                {
                    "messages": [
                        SystemMessage(content=system_prompt),
                        HumanMessage(content=user_msg),
                    ]
                }
            )
        messages = result.get("messages", [])
        # ReAct agent 返回 messages 列表，取最后一条 AI 消息
        text = ""
        for msg in reversed(messages) if isinstance(messages, list) else []:
            if isinstance(msg, AIMessage) and isinstance(msg.content, str) and msg.content.strip():
                text = msg.content
                break
        parsed = _parse_json(text)
        return _ToolCallResult(
            parsed=parsed,
            industry_graph_evidence=_extract_industry_graph_evidence(messages),
        )
    except Exception:
        logger.exception("llm_call_with_tools_failed", model=model)
        return None


async def _analyze_understanding(user_msg: str) -> dict[str, object] | None:
    """Call 1: 事件理解（flash 模型，无工具）。"""
    return await _call_llm_no_tools(EVENT_UNDERSTANDING_PROMPT, user_msg, model="flash")


async def _analyze_transmission(
    user_msg: str,
    understanding: dict[str, object],
    *,
    external_evidence: list[dict[str, object]] | None = None,
) -> dict[str, object] | None:
    """Call 2: 传导路径分析（deep 模型，ReAct + 工具）。

    external_evidence: 第一阶段产物——由代码确定性调用图谱后注入的证据。
    若提供，则直接作为 industryGraphEvidence（不再依赖 ReAct 从 messages
    提取），但 ReAct 仍可自主调用工具做补充查询。
    """
    ud = json.dumps(understanding, ensure_ascii=False)
    prompt = EVENT_TRANSMISSION_PROMPT.replace("{understanding}", ud)
    result = await _call_llm_with_tools(prompt, user_msg, model="deep")
    if result:
        # 优先使用外部注入的证据（代码确定性图谱查询）；仅当
        # 外部未提供时回退到 ReAct 从 messages 提取（兜底）。
        evidence = (
            external_evidence
            if external_evidence is not None
            else (result.industry_graph_evidence or [_not_queried_industry_graph_evidence()])
        )
        if isinstance(result.parsed, dict):
            transmission = dict(result.parsed)
            transmission["industryGraphEvidence"] = evidence
            return transmission
        logger.warning("transmission_not_dict")
        return {"industryGraphEvidence": evidence, "chain": []}
    logger.warning("transmission_not_dict")
    return {"industryGraphEvidence": [_not_queried_industry_graph_evidence()], "chain": []}


async def _analyze_history(
    user_msg: str, understanding: dict[str, object]
) -> list[object] | None:
    """Call 3: 历史复盘（flash 模型，ReAct + 工具）。"""
    ud = json.dumps(understanding, ensure_ascii=False)
    prompt = EVENT_HISTORY_PROMPT.replace("{understanding}", ud)
    tool_call_result = await _call_llm_with_tools(prompt, user_msg, model="flash")
    result = tool_call_result.parsed if tool_call_result else None
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        # LLM 偶尔返回单对象而非数组，包装为 list
        return [result]
    logger.warning("history_not_list")
    return None


async def _analyze_transmission_counter(
    understanding: dict[str, object] | None,
    transmission: dict[str, object] | None,
) -> dict[str, object] | None:
    """Call 2.5（EVENT_V4_ENHANCEMENT）：传导链反证（debate_gate 适配传导链）。

    反证对象是"传导链"（这条传导是否被其他因素抵消），不是 review 的候选类别。
    只基于输入已给事实（understanding + transmission）找反证，禁止臆造外部事实。
    LLM 失败降级返回 None（反证是增强，不阻断主链路）。
    """
    ud = json.dumps(understanding, ensure_ascii=False) if understanding else "无"
    td = json.dumps(transmission, ensure_ascii=False) if transmission else "无"
    prompt = (
        _EVENT_TRANSMISSION_COUNTER_PROMPT
        .replace("{understanding}", ud)
        .replace("{transmission}", td)
    )
    return await _call_llm_no_tools(prompt, "对传导链找反证", model="flash")


async def _write_investment_judgment(
    understanding: dict[str, object] | None,
    transmission: dict[str, object] | None,
    history: list[object] | None,
    counter: dict[str, object] | None,
) -> dict[str, object] | None:
    """Call 4'（EVENT_V4_ENHANCEMENT）：单写者裁决，汇总 5 步 + 反证出最终 investment。

    输出形状与 EVENT_INVESTMENT_PROMPT 完全一致（conclusion/keyPoints/
    focusIndustries/opportunities/risks/rating），下游 transform_to_frontend 不变。
    LLM 失败降级返回 None（调用方据此回退到旧 _analyze_investment）。
    """
    ud = json.dumps(understanding, ensure_ascii=False) if understanding else "无"
    td = json.dumps(transmission, ensure_ascii=False) if transmission else "无"
    hd = json.dumps(history, ensure_ascii=False) if history else "无"
    cd = json.dumps(counter, ensure_ascii=False) if counter else "无"
    prompt = (
        _EVENT_JUDGMENT_PROMPT
        .replace("{understanding}", ud)
        .replace("{transmission}", td)
        .replace("{history}", hd)
        .replace("{counter}", cd)
    )
    return await _call_llm_no_tools(prompt, "综合上述分析与反证生成投资裁决", model="flash")


async def _analyze_investment(
    understanding: dict[str, object] | None,
    transmission: dict[str, object] | None,
    history: list[object] | None,
) -> dict[str, object] | None:
    """Call 4: 投资建议（flash 模型，无工具，注入前 3 步结果）。

    使用 str.replace 注入上下文而非 str.format，
    因为 prompt 中包含 JSON 示例的花括号会导致 format 崩溃。
    """
    ud = json.dumps(understanding, ensure_ascii=False) if understanding else "无"
    td = json.dumps(transmission, ensure_ascii=False) if transmission else "无"
    hd = json.dumps(history, ensure_ascii=False) if history else "无"
    prompt = (
        EVENT_INVESTMENT_PROMPT
        .replace("{understanding}", ud)
        .replace("{transmission}", td)
        .replace("{history}", hd)
    )
    return await _call_llm_no_tools(prompt, "综合上述分析生成投资观点", model="flash")


async def _generate_podcast(
    understanding: dict[str, object] | None, conclusion: str
) -> str:
    """Call 5: 播报摘要（flash 模型，无工具，注入理解摘要 + 投资结论）。

    使用 str.replace 注入上下文而非 str.format，
    因为 prompt 中包含 JSON 示例的花括号会导致 format 崩溃。
    """
    summary = str(understanding.get("summary", "")) if understanding else ""
    prompt = (
        EVENT_PODCAST_PROMPT
        .replace("{understanding_summary}", summary)
        .replace("{conclusion}", conclusion)
    )
    text = await _call_llm_no_tools(
        prompt, "生成播报摘要", model="flash", raw_text=True
    )
    if isinstance(text, str) and text.strip():
        return text.strip()
    logger.warning("podcast_generation_failed")
    return ""


# ── 播报摘要校验（总函数） ──


def _truncate_at_sentence_boundary(text: str, max_len: int) -> str:
    """在句子边界截断文本。

    在 max_len 范围内查找最后一个句子结束符（。！？），
    若找到则截断至该位置；否则原样返回（由调用方判断是否有效）。
    """
    if len(text) <= max_len:
        return text
    truncated = text[:max_len]
    for sep in ("。", "！", "？"):
        idx = truncated.rfind(sep)
        if idx > 0:
            return truncated[: idx + 1]
    return truncated


def _validate_podcast_brief(
    brief: str,
    understanding: dict[str, object] | None,
    conclusion: str,
) -> tuple[str, bool]:
    """总函数：确保 podcast_brief len() ∈ [150, 200]。

    确定性策略（无 LLM 重试）：
    - [150, 200] → (原样, True)
    - > 200 → 句子边界截断；若截断后<150 → (截断, False)
    - < 150 → 用 understanding.summary + conclusion 从事实扩充
      - 扩充后在 [150, 200] → (扩充, True)
      - 仍 < 150 → (扩充, False)，不持久化为 completed 演示记录
      - 扩充后 > 200 → 句子边界截断后重新判断
    - 无上下文可扩充 → (原文本, False)

    Returns:
        (validated_brief, can_persist):
        can_persist=False 表示摘要无法确定性地满足 [150,200]，
        不应作为合格 completed 演示数据持久化。
    """
    brief_len = len(brief)

    if 150 <= brief_len <= 200:
        return brief, True

    if brief_len > 200:
        truncated = _truncate_at_sentence_boundary(brief, 200)
        if len(truncated) >= 150:
            logger.warning(
                "podcast_brief_truncated",
                original_len=brief_len, final_len=len(truncated),
            )
            return truncated, True
        logger.warning(
            "podcast_brief_truncated_below_range",
            original=brief_len, truncated=len(truncated),
        )
        return truncated, False

    # brief_len < 150: 从已有事件事实扩充
    summary = str(understanding.get("summary", "")) if understanding else ""
    parts = [brief]
    if summary:
        parts.append(f"事件概要：{summary}")
    if conclusion:
        parts.append(f"投资判断：{conclusion}")

    padded = "。".join(p for p in parts if p)
    padded_len = len(padded)

    if 150 <= padded_len <= 200:
        logger.warning("podcast_brief_padded", original_len=brief_len, final_len=padded_len)
        return padded, True

    if padded_len > 200:
        truncated = _truncate_at_sentence_boundary(padded, 200)
        if len(truncated) >= 150:
            logger.warning(
                "podcast_brief_padded_truncated",
                original_len=brief_len, final_len=len(truncated),
            )
            return truncated, True
        logger.warning(
            "podcast_brief_unfixable_truncated",
            original=brief_len, truncated=len(truncated),
        )
        return truncated, False

    # padded_len < 150: 无法用已有事实补足
    logger.warning(
        "podcast_brief_unfixable",
        original_len=brief_len,
        padded_len=padded_len,
    )
    return padded, False


def _is_valid_cached_event_report(cached: dict[str, object]) -> bool:
    """判断缓存是否为有效事件报告，兼容无 ``event_generated`` 字段的旧缓存。

    修改前的真实旧缓存不包含 event_generated / event_persisted / event_cached /
    event_id 任何运行时状态字段，仅含业务结构（event_understanding、
    event_transmission、event_podcast_brief 等）。直接把缺 event_generated 判为
    生成失败会导致旧缓存无法走幂等补写。

    判定规则：
    1. 显式 ``event_generated`` 存在时以其值为准（新缓存）。
    2. 否则按真实业务结构校验：event_understanding 为非空 dict，
       且 event_podcast_brief 为非空字符串 —— 视为有效旧缓存（event_generated=True）。
    """
    if "event_generated" in cached:
        return bool(cached["event_generated"])
    # 旧缓存：按真实业务结构校验其是否为有效报告
    understanding = cached.get("event_understanding")
    if not isinstance(understanding, dict) or not understanding:
        return False
    brief = cached.get("event_podcast_brief")
    if not isinstance(brief, str) or not brief.strip():
        return False
    return True


def _normalize_cached_event_transmission(
    cached: dict[str, object],
    event_id: str,
    event_source: str,
) -> None:
    """让旧缓存的传导链也遵循当前 IndustryKG 证据边界。"""
    transmission = cached.get("event_transmission")
    if not isinstance(transmission, dict):
        return

    normalized = transform_to_frontend(
        None,
        transmission,
        None,
        None,
        {"eventId": event_id, "title": "", "source": event_source},
    ).get("event_transmission")
    if isinstance(normalized, dict):
        cached["event_transmission"] = normalized


def _has_verifiable_cached_graph_boundary(cached: dict[str, object]) -> bool:
    """缓存只有可审计的一跳图谱版本时才能复用其派生结论。"""
    transmission = cached.get("event_transmission")
    if not isinstance(transmission, dict):
        return False
    if transmission.get("industry_graph_boundary_version") != _INDUSTRY_GRAPH_BOUNDARY_VERSION:
        return False

    normalized = transform_to_frontend(
        None,
        transmission,
        None,
        None,
        {"eventId": "", "title": "", "source": ""},
    ).get("event_transmission")
    evidence = normalized.get("industryGraphEvidence") if isinstance(normalized, dict) else None
    if not isinstance(evidence, list):
        return False
    return any(
        isinstance(item, dict)
        and item.get("status") == "found"
        and item.get("degraded") is False
        and item.get("scope") == "one_hop"
        and item.get("source") == "IndustryKGService"
        and isinstance(item.get("graphVersion"), str)
        and bool(item["graphVersion"].strip())
        for item in evidence
    )


def _constrain_transmission_for_downstream(
    transmission: dict[str, object] | None,
    event_id: str,
    event_source: str,
) -> dict[str, object] | None:
    """将传导结果先收敛到图谱事实边界，再交给后续派生步骤。"""
    normalized = transform_to_frontend(
        None,
        transmission,
        None,
        None,
        {"eventId": event_id, "title": "", "source": event_source},
    ).get("event_transmission")
    return normalized if isinstance(normalized, dict) else None


# ── 主入口 ──


async def _maybe_archive_event_shadow(
    *,
    final_response: str,
    analysis_reports: dict[str, object],
    report_artifact: ReportArtifact | None,
    report_text: str | None,
    event_id: str,
    report_date: str,
) -> None:
    """EVENT-D1-01 影子归档：仅 ``ATTRIBUTION_MODE=shadow`` 时写统一影子信封。

    只写审计 JSON（baseline=旧链 ``final_response`` / candidate=新链报告正文），
    不改变返回给用户的内容、不写数据库、不写缓存；任何异常只告警，绝不阻断主流程。

    ``candidate.content`` 必须是 **str**：评测台（``common/shadow_console._render_side``）
    只在 ``content_type == "markdown"`` 且 content 为字符串时渲染；传 dict 会渲染成空白
    （2026-12-03 生产复现：event 右侧全空）。因此这里传报告正文而非 artifact dict，
    结构化字段（status/judgment_id/sections）记入 ``comparison.notes``。

    回放态直接跳过：回放只产出 ``final_response`` / ``structured``，不写归档
    （§5.9.8 第 5 条）。
    """
    if is_replay_mode():
        return
    if _attribution_mode() != "shadow":
        return
    try:
        if report_artifact is not None:
            run_id = report_artifact.run_id
            as_of = report_artifact.as_of.isoformat()
            # 影子侧状态语义（shadow.py）：valid=校验通过 / invalid=结构校验失败 /
            # insufficient=证据不足。`partial` 结构合规、只是内容不全，不得判 invalid
            # （否则评测台会把可用候选标成坏数据）；真实状态记在 comparison.notes。
            candidate_status = (
                "insufficient"
                if report_artifact.status == "insufficient"
                else "valid"
            )
            candidate = ShadowSide(
                variant="event_report_v1",
                content_type="markdown",
                content=report_text or None,
                status=candidate_status,  # type: ignore[arg-type]
            )
            evidence_count = None  # 1 档无证据账本：采不到就写 None，绝不写 0 冒充
            notes = [
                f"status={report_artifact.status}",
                f"sections={len(report_artifact.sections)}",
                f"judgment_id={report_artifact.judgment_id}",
                f"understanding={bool(analysis_reports.get('event_understanding'))}",
            ]
        else:
            run_id = f"event:{report_date}:{event_id}"
            as_of = shanghai_now().isoformat()
            candidate = ShadowSide(
                variant="event_report_v1",
                content_type="markdown",
                content=None,
                status="insufficient",
            )
            evidence_count = None
            notes = ["insufficient: artifact not built"]

        envelope = ShadowComparisonEnvelope(
            feature_id="event",
            report_date=report_date,
            slot=None,
            run_id=run_id,
            profile="event",
            as_of=as_of,
            baseline=ShadowSide(
                variant="legacy_event",
                content_type="markdown",
                content=final_response or None,
            ),
            candidate=candidate,
            token=None,
            timings=None,
            evidence_count=evidence_count,
            comparison={
                "changed": True,
                "notes": notes,
                # 双栏只渲染正文（content=markdown 字符串）；完整结构化契约留在这里，
                # 供审计 / 回放 / 以后换渲染方式，不丢字段。
                "artifact": (
                    report_artifact.model_dump(mode="json")
                    if report_artifact is not None
                    else None
                ),
            },
        )
        path = write_run_archive(
            profile="event",
            run_id=run_id,
            report_date=report_date,
            payload=envelope.model_dump(mode="json"),
        )
        logger.info("event_report_shadow", path=str(path), event_id=event_id)
    except Exception:  # noqa: BLE001 — 影子失败不得影响业务
        logger.warning("event_report_shadow_failed", event_id=event_id, exc_info=True)


async def run(state: AgentState) -> dict[str, object]:
    """事件分析 Agent 主入口。

    5 个 LLM 调用 → transform_to_frontend → 返回 analysis_reports。

    所有返回路径提供显式状态：
    - event_generated: 生成了结构完整、非降级的事件报告
    - event_persisted: 落库成功
    - event_cached: 缓存命中或写入成功
    - event_id: 事件唯一标识（evt_xxxxxxxx）
    """
    messages = state.get("messages", [])
    if not messages:
        return {
            "final_response": "请提供需要分析的事件描述。",
            "analysis_reports": {
                "event_generated": False,
                "event_persisted": False,
                "event_cached": False,
                "event_id": "",
            },
        }

    # 提取用户消息文本——复用 utils/message.py，同时支持 HumanMessage 和 dict
    # （scheduler 和手动入口传 {"role":"user","content":"..."} dict）
    user_msg = extract_last_human_message(messages).strip()
    if not user_msg:
        return {
            "final_response": "请提供需要分析的事件描述。",
            "analysis_reports": {
                "event_generated": False,
                "event_persisted": False,
                "event_cached": False,
                "event_id": "",
            },
        }

    # 从初始 state 读取来源元数据（由 event_conduction 从 major_events.url 传入），
    # 用于 event_meta.source 落库真实来源 URL，而非硬编码空字符串。
    initial_reports = state.get("analysis_reports", {})
    event_source = ""
    if isinstance(initial_reports, dict):
        event_source = str(initial_reports.get("event_source", ""))

    # 预生成 event_id（即使降级也提供，便于追踪）
    event_id = f"evt_{hashlib.md5(user_msg.encode()).hexdigest()[:8]}"

    try:
        # 缓存检查
        cached = await get_cached_event(user_msg)
        if cached and _has_verifiable_cached_graph_boundary(cached):
            logger.info("event_cache_hit", event_preview=user_msg[:50])
            podcast_brief = str(cached.get("event_podcast_brief", ""))
            # 从缓存恢复 event_id（旧缓存可能没有）
            cached_event_id = str(cached.get("event_id", event_id))
            cached_persisted = bool(cached.get("event_persisted", False))
            # 兼容旧缓存：缺 event_generated 时按真实业务结构校验有效性，
            # 不能直接把缺字段判为生成失败（旧缓存根本没有该字段）
            cached_generated = _is_valid_cached_event_report(cached)
            _normalize_cached_event_transmission(
                cached,
                cached_event_id,
                event_source,
            )

            # 幂等补写：旧缓存缺少 event_persisted 或值为 False 时，重试落库
            if cached_generated and not cached_persisted:
                logger.info("event_cache_idempotent_repersist", event_id=cached_event_id)
                # 从缓存重建 event_meta 用于补写
                cached_understanding = cached.get("event_understanding")
                cached_meta: dict[str, object] = {
                    "eventId": cached_event_id,
                    "title": _build_event_title(
                        cached_understanding
                        if isinstance(cached_understanding, dict)
                        else None,
                        user_msg,
                    ),
                    "source": event_source,
                }
                cached_persisted = await persist_event_report(
                    cached_event_id, cached_meta, user_msg, cached
                )
                # 更新缓存中的 persisted 状态
                cached["event_persisted"] = cached_persisted
                await set_cached_event(user_msg, cached)

            return {
                "final_response": podcast_brief,
                "analysis_reports": {
                    **state.get("analysis_reports", {}),
                    **cached,
                    "event_cached": True,
                    "event_generated": cached_generated,
                    "event_persisted": cached_persisted,
                    "event_id": cached_event_id,
                },
            }
        if cached:
            logger.info("event_cache_boundary_unverified", event_preview=user_msg[:50])

        # ── 5 个独立 LLM 调用 ──

        # Call 1: 事件理解（flash, no tools）
        # P1-1：understanding 失败重试一次，避免单次 LLM 抖动直接丢掉整个事件。
        understanding = await _analyze_understanding(user_msg)
        understanding_retry = False
        if not understanding:
            logger.warning("event_understanding_failed_retry", event_preview=user_msg[:50])
            understanding_retry = True
            understanding = await _analyze_understanding(user_msg)
        if not understanding:
            logger.warning("event_understanding_failed", event_preview=user_msg[:50])
            return {
                "final_response": "事件分析暂时不可用，请稍后重试",
                "analysis_reports": {
                    "event_generated": False,
                    "event_complete": False,
                    "can_persist": False,
                    "event_persisted": False,
                    "event_cached": False,
                    "event_id": event_id,
                    "event_error": {
                        "stage": "understanding",
                        "reason": "understanding LLM call failed after retry",
                    },
                },
            }

        # ── 第四阶段：事件传导价值判断（Call1 后立即终止）──
        # 纯个股事件（is_stock_only=true 且 transmission_needed=false）从事件传导
        # 链路整体剔除：不执行 Call1.5 图谱查询 / Call2-5，不落库、不缓存、
        # 不生成 event_conduction 记录（事件仍保留在 event_scrape）。
        # 字段缺失或格式异常 → 默认放行（is_stock_only=false / transmission_needed=true），
        # 宁可多分析，不要误杀有产业链外溢影响的行业事件。
        if bool(understanding.get("is_stock_only", False)) and not bool(
            understanding.get("transmission_needed", True)
        ):
            stock_skip_reason = str(understanding.get("transmission_reason", "")).strip()
            logger.info(
                "EVENT_CONDUCTION_FILTER",
                event_id=event_id,
                title=str(understanding.get("title", ""))[:50],
                event_scope="UNKNOWN",
                action="skip_conduction",
                reason="stock_only_event",
                is_stock_only=True,
                transmission_reason=stock_skip_reason[:40],
            )
            return {
                "final_response": "纯个股事件，不进行产业链传导分析",
                "analysis_reports": {
                    **state.get("analysis_reports", {}),
                    "event_id": event_id,
                    "event_generated": False,
                    "event_complete": False,
                    "can_persist": False,
                    "event_persisted": False,
                    "event_cached": False,
                    "event_conduction_skipped": True,
                    "skip_reason": "stock_only_event",
                    "is_stock_only": True,
                    "transmission_needed": False,
                    "transmission_reason": stock_skip_reason,
                },
            }

        # Call 2: 传导路径（deep, ReAct + tools）
        # ── Phase 1 稳定性升级：代码确定性图谱查询 ──
        # 从 understanding 提取核心行业名，强制调用后端 IndustryKG，
        # 消除 LLM ReAct 跳过 get_industry_chain 导致 not_queried 的问题。
        graph_evidence: list[dict[str, object]] | None = None
        if understanding:
            core_industry = str(understanding.get("coreIndustry", ""))
            # 兼容 understanding 输出未必包含 coreIndustry 字段的场景
            if not core_industry:
                logger.info("event_no_core_industry_in_understanding",
                            event_preview=user_msg[:50])
            else:
                evidence_item = await resolve_industry_graph_evidence(core_industry)
                graph_evidence = [evidence_item]
                logger.info("event_graph_resolver_called",
                            coreIndustry=core_industry,
                            kg_status=evidence_item.get("status"))
        # ──────────────────────────────────────────
        transmission = await _analyze_transmission(
            user_msg, understanding, external_evidence=graph_evidence,
        )
        constrained_transmission = _constrain_transmission_for_downstream(
            transmission,
            event_id,
            event_source,
        )

        # Call 3: 历史复盘（flash, ReAct + tools）
        history = await _analyze_history(user_msg, understanding)

        # ── EVENT_V4_ENHANCEMENT：传导链反证 + 单写者裁决（C → C+）──
        # 开关已收敛为 capability 枚举 ATTRIBUTION_MODE（§6.3）；旧 env
        # EVENT_V4_ENHANCEMENT 保留一版兼容（见 _c_plus_enabled）。
        # 默认 off 走旧链路（Call 4 单次投资建议）；shadow/active 时：
        #   Call 2.5 传导链反证（debate_gate 适配传导链）→ Call 4' 单写者裁决。
        # 反证/裁决失败降级回旧 _analyze_investment（增强不阻断主链路）。
        counter_evidence: dict[str, object] | None = None
        if _c_plus_enabled():
            counter_evidence = await _analyze_transmission_counter(
                understanding, constrained_transmission
            )
            investment = await _write_investment_judgment(
                understanding,
                constrained_transmission,
                history,
                counter_evidence,
            )
            if investment is None:
                # 单写者裁决失败 → 回退旧投资建议（保持主链路不因增强而降级为失败）
                logger.warning("event_judgment_writer_failed_fallback")
                investment = await _analyze_investment(
                    understanding,
                    constrained_transmission,
                    history,
                )
        else:
            # Call 4: 投资建议（flash, no tools, 注入前 3 步结果）
            investment = await _analyze_investment(
                understanding,
                constrained_transmission,
                history,
            )

        # Call 5: 播报摘要（flash, no tools, 注入理解摘要 + 投资结论）
        conclusion = ""
        if investment and isinstance(investment, dict):
            conclusion = str(investment.get("conclusion", ""))
        podcast_brief = await _generate_podcast(understanding, conclusion)
        podcast_brief, can_persist = _validate_podcast_brief(
            podcast_brief, understanding, conclusion
        )

        # ── 构建前端对齐的 analysis_reports ──
        # 短标题（content.title）优先使用 LLM 生成的 title（EVENT_UNDERSTANDING_PROMPT
        # 新字段，新闻标题风格 20~30 字）；缺失时按 原始事件标题 → summary 首句 →
        # summary 安全缩短 逐级兜底。不再无条件 summary[:50]——旧逻辑导致生产
        # 78.9% 标题被硬切成半句话。
        title = _build_event_title(
            understanding if isinstance(understanding, dict) else None,
            user_msg,
        )
        _injected_event_id = str(
            (state.get("analysis_reports") or {}).get("event_id") or ""
        ).strip()
        _injected_event_status = str(
            (state.get("analysis_reports") or {}).get("event_status") or ""
        ).strip()
        event_meta: dict[str, object] = {
            # 重大事件时间线（spec §4.3）：优先消费传导注入的 app-api 权威 event_id，
            # 使持久化隔离键 = 权威 id（缺省回退既有 evt_md5，历史行为逐字节不变）
            "eventId": _injected_event_id
            or f"evt_{hashlib.md5(user_msg.encode()).hexdigest()[:8]}",
            "title": title,
            "source": event_source,
            # 物化回填的 event_status（快照），persister 加性回写 appEventStatus
            "event_status": _injected_event_status,
            # 事件元数据扩展：source_name（来源名称）/ event_type（事件类型枚举）
            # 由 Understanding LLM 生成（见 EVENT_UNDERSTANDING_PROMPT）；
            # source_name 缺失时兜底"未知来源"，不阻断分析结果保存。
            "source_name": str(understanding.get("source_name", "")).strip() or "未知来源",
            "event_type": str(understanding.get("event_type", "")).strip(),
        }
        analysis_reports = transform_to_frontend(
            understanding,
            constrained_transmission,
            history,
            investment,
            event_meta,
        )
        analysis_reports["event_podcast_brief"] = podcast_brief
        # EVENT_V4_ENHANCEMENT 留痕：传导链反证（可审计），仅增强链路时写入。
        if counter_evidence is not None:
            analysis_reports["event_transmission_counter"] = counter_evidence
        event_transmission = analysis_reports.get("event_transmission")
        if isinstance(event_transmission, dict):
            event_transmission["industry_graph_boundary_version"] = (
                _INDUSTRY_GRAPH_BOUNDARY_VERSION
            )

        # C13 阶段 3：附加 event_judgment（含传导反证），既有字段一律保留。
        event_judgment = build_event_judgment(
            analysis_reports,
            event_meta=event_meta,
            report_date=str(state.get("report_date") or shanghai_today().isoformat()),
        )
        analysis_reports["event_judgment"] = event_judgment.to_dict()

        # EVENT-D1-01：1 档-A 契约（ReportArtifact）。纯映射，失败不影响主链路；
        # 只在影子开关打开时消费（见 _maybe_archive_event_shadow）。
        report_date_str = str(state.get("report_date") or shanghai_today().isoformat())
        # 回放态 state["report_date"] 是案例日期；契约必须沿用它，否则历史案例
        # 会被标成"今天"（run_id 与 report_date 自相矛盾）。
        try:
            artifact_report_date = date.fromisoformat(report_date_str)
        except ValueError:
            artifact_report_date = shanghai_today()
        report_artifact = None
        try:
            report_artifact = build_event_report_artifact(
                analysis_reports,
                event_meta=event_meta,
                report_date=artifact_report_date,
                run_started_at=shanghai_now(),
                run_id=f"event:{report_date_str}:{event_meta.get('eventId', '')}",
            )
        except Exception:  # noqa: BLE001 — 契约是附加产物，绝不阻断事件主链路
            logger.warning("event_report_artifact_build_failed", exc_info=True)

        # EVENT-D1-01：给 flag_gate 的确定性事实（sectors/confidence/report_text）。
        # 归因评分器优先读 structured["sectors"]，否则从播报摘要 LLM 抽取 → 板块维必为 0。
        gate_structured = None
        if report_artifact is not None:
            try:
                gate_structured = event_gate_structured(analysis_reports, report_artifact)
            except Exception:  # noqa: BLE001
                logger.warning("event_gate_structured_build_failed", exc_info=True)

        # 影子 candidate 的正文（markdown str）：评测台只渲染 markdown+str。
        gate_report_text: str | None = None
        if isinstance(gate_structured, dict):
            raw_report_text = gate_structured.get("report_text")
            if isinstance(raw_report_text, str):
                gate_report_text = raw_report_text

        # P0-1：拆分"分析完成"与"展示完整"
        # event_generated / event_complete：事件分析流程是否完成
        #   = understanding 成功（已前置校验）+ event_id 存在 + title 存在
        # can_persist：仅表示前端展示完整性（podcast_brief ∈ [150,200] AND title 非空），
        #   不再阻断分析结果保存——即使展示字段不合规，完整 analysis_reports 仍会落库。
        if not title:
            logger.warning(
                "event_title_missing_cannot_persist",
                event_id=event_meta.get("eventId", ""),
            )
            can_persist = False

        event_id = str(event_meta.get("eventId", ""))
        event_generated = bool(event_id) and bool(title)
        event_complete = event_generated
        event_persisted = False
        event_cached = False
        event_persist_error: dict[str, object] | None = None

        if event_generated:
            # 分析完成即保存完整 analysis_reports（不因展示字段缺失而丢弃）
            analysis_reports["event_id"] = event_id
            analysis_reports["event_generated"] = True
            analysis_reports["event_complete"] = True
            analysis_reports["can_persist"] = can_persist
            analysis_reports["event_persisted"] = False
            # 缓存写入，便于下次命中时判断是否需要幂等补写
            event_cached = await set_cached_event(user_msg, analysis_reports)
            event_persisted = await persist_event_report(
                event_id, event_meta, user_msg, analysis_reports
            )
            analysis_reports["event_persisted"] = event_persisted
            if event_persisted:
                # 落库成功后更新缓存中的 persisted 状态
                if await set_cached_event(user_msg, analysis_reports):
                    event_cached = True
            else:
                # P1-2：落库失败必须显式记录，供 event_conduction 判定
                # success=False（该事件不进入 GI），保证 GI 输入=已确认落库事件。
                event_persist_error = {
                    "stage": "persist",
                    "reason": "persist_event_report returned False",
                }
                analysis_reports["event_persist_error"] = event_persist_error
        else:
            logger.warning(
                "event_not_generated",
                event_id=event_id,
                title_empty=not title,
                brief_len=len(podcast_brief),
            )

        if understanding_retry:
            analysis_reports["understanding_retry"] = True

        # EVENT-D1-01：影子归档（attribution=shadow 时）。只写审计 JSON，
        # 不改 final_response / 不改落库内容 / 不写缓存；失败只告警。
        await _maybe_archive_event_shadow(
            final_response=podcast_brief,
            analysis_reports=analysis_reports,
            report_artifact=report_artifact,
            report_text=gate_report_text,
            event_id=event_id,
            report_date=report_date_str,
        )

        return {
            "final_response": podcast_brief,
            "analysis_reports": {
                **state.get("analysis_reports", {}),
                **analysis_reports,
                # event_generated/event_complete：分析流程完成（understanding + event_id + title）
                # can_persist：前端展示完整性（不阻断分析结果保存）
                "event_generated": event_generated,
                "event_complete": event_complete,
                "can_persist": can_persist,
                "event_persisted": event_persisted,
                "event_cached": event_cached,
                "event_id": event_id,
            },
            # 仅给回放门控消费（replay_runner 透传到 flag_gate）；生产调用方
            # event_conduction 只读 analysis_reports，多一个键无副作用。
            "structured": gate_structured,
        }
    except Exception:
        logger.exception("agent_run_failed", agent="event_analyst_v3")
        return {
            "final_response": "事件分析暂时不可用，请稍后重试",
            "analysis_reports": {
                "event_generated": False,
                "event_complete": False,
                "can_persist": False,
                "event_persisted": False,
                "event_cached": False,
                "event_id": event_id,
            },
        }
