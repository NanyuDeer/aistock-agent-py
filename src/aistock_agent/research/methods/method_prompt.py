"""方法卡 → prompt 小节渲染 + 回放注入通道。

为什么需要这一层（A4 探查结论，2026-11-29）：

方法卡（``prompts/methods/*.yaml``）此前只被当作 ``problem_type`` 标签与检索语料，
**从未进入任何 agent 的 prompt**——因此"旧卡 vs 新卡各回放一遍"两次输入完全相同，
配对 A/B 必然得到一样的分数（假 A/B，违反 north-star §3.5「离线 A/B 后发布」）。
本模块补上这条注入通道，让方法卡真的影响输出，A/B 才有可比差异。

三条硬纪律：

1. **确定性**：只按固定字段顺序渲染，不读系统时间、不调 LLM、不触网。
2. **默认零回归**：注入关闭（默认）时 ``method_section_for`` 返回空串，调用方
   ``prompt + section`` 与原 prompt 逐字节相同。
3. **绝不写生产方法卡**：本模块只读卡。回放时用 ``REPLAY_METHOD_CARD_PATH`` 指向
   临时候选卡（落在数据目录），生产 ``prompts/methods/*.yaml`` 全程只读。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import structlog
import yaml

from aistock_agent.config import settings
from aistock_agent.research.methods.method_selector import (
    load_method_card,
    select_method,
)

logger = structlog.get_logger()

#: 回放注入开关（值 "1"/"true"）：用**生产卡**注入（A/B 的旧卡臂）。
ENV_INJECT = "REPLAY_METHOD_CARD_INJECT"
#: 回放卡路径覆盖：用指定卡文件注入（A/B 的新卡臂 = 临时候选卡）。
ENV_CARD_PATH = "REPLAY_METHOD_CARD_PATH"

#: 每个列表字段最多渲染条数（token 有上限，方法卡是约束不是长文）。
_MAX_ITEMS = 6
#: 小节总长上限（字符）：超出截断并标注，防止长卡把 prompt 撑爆。
_MAX_SECTION_CHARS = 1600

#: 渲染顺序与字段标题（固定顺序 → 同一张卡永远渲染出同一段文本）。
_FIELD_TITLES: tuple[tuple[str, str], ...] = (
    ("research_steps", "研究步骤"),
    ("evidence_requirements", "证据要求"),
    ("falsification_conditions", "反证条件"),
    ("stop_conditions", "停止条件"),
    ("failure_cases", "已知失败案例"),
)


def _render_check_decl(item: Mapping[str, Any]) -> str:
    """结构化 CheckDecl（dict）→ 自然语言一行（期望 + check 名 + 作用字段）。

    只渲染 ``expect``/``check``/``field``，不把原始 dict repr 塞进 prompt——
    那既浪费 token，也会让 LLM 把 JSON 语法当成指令。
    """
    expect = str(item.get("expect") or "").strip()
    check = str(item.get("check") or "").strip()
    field = str(item.get("field") or "").strip()
    if not check:
        return expect
    suffix = f"（check: {check}"
    if field:
        suffix += f" · field: {field}"
    suffix += "）"
    return f"{expect}{suffix}" if expect else f"check: {check}{suffix}"


def _as_items(value: object) -> list[str]:
    """字段值 → 非空字符串列表（容忍缺失/类型不符，不抛异常）。

    兼容两种形态：旧卡的自然语言字符串 + B6 起的结构化 CheckDecl（dict）。
    """
    if value is None:
        return []
    if isinstance(value, Mapping):
        text = _render_check_decl(value)
        return [text] if text else []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, Sequence):
        items: list[str] = []
        for entry in value:
            text = (
                _render_check_decl(entry)
                if isinstance(entry, Mapping)
                else str(entry).strip()
            )
            if text:
                items.append(text)
        return items
    return []


def render_method_section(card: Mapping[str, Any] | None) -> str:
    """把一张方法卡渲染成确定性 prompt 小节；空卡 → 空串。

    只渲染「会约束研究行为」的字段（研究步骤/证据要求/反证条件/停止条件/失败案例），
    不渲染适用的具体问题清单——那是检索用的元数据，不是给分析师的指令。
    """
    if not card:
        return ""
    name = str(card.get("name") or card.get("method_id") or "").strip()
    version = str(card.get("version") or "").strip()
    header = f"【方法卡：{name or '未命名'}{f' v{version}' if version else ''}】"

    lines: list[str] = [header]
    rendered_any = False
    for field, title in _FIELD_TITLES:
        items = _as_items(card.get(field))[:_MAX_ITEMS]
        if not items:
            continue
        rendered_any = True
        lines.append(f"{title}：")
        lines.append("\n".join(f"- {item}" for item in items))

    if not rendered_any:
        return ""
    lines.append("（以上方法卡为分析约束：照此推进；证据不足按停止条件降级，不强行解释。）")

    section = "\n".join(lines)
    if len(section) > _MAX_SECTION_CHARS:
        section = section[:_MAX_SECTION_CHARS] + "\n…（方法卡小节已截断）"
    return section


def _load_replay_card() -> dict[str, Any] | None:
    """读取 ``REPLAY_METHOD_CARD_PATH`` 指定的卡（回放专用，yaml 或 json）。

    读不到/格式不合法 → None（降级为不覆盖，不崩回放）。
    """
    raw_path = os.environ.get(ENV_CARD_PATH, "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    if not path.exists():
        logger.warning("method_card_replay_path_missing", path=raw_path)
        return None
    try:
        text = path.read_text(encoding="utf-8")
        if path.suffix.lower() == ".json":
            data = json.loads(text)
        else:
            data = yaml.safe_load(text)
    except Exception as e:  # noqa: BLE001
        logger.warning("method_card_replay_unreadable", path=raw_path, error=str(e))
        return None
    return data if isinstance(data, dict) else None


def method_card_injection_enabled() -> bool:
    """注入是否开启：回放 env 优先，其次生产 flag（默认关）。"""
    if os.environ.get(ENV_CARD_PATH, "").strip():
        return True
    if os.environ.get(ENV_INJECT, "").strip().lower() in {"1", "true", "yes"}:
        return True
    return bool(settings.method_card_injection_enabled)


def method_section_for(agent_id: str) -> str:
    """按 worker/agent 取方法卡小节；未开启注入或无卡可注入 → 空串。

    - 回放卡路径存在 → 以候选卡为准（A/B 新卡臂）；
    - 否则按静态路由取该 agent 的生产方法卡（A/B 旧卡臂 / 生产注入态）；
    - 无静态路由（如 event_analyst）→ 空串，**不猜**该用哪张卡。
    """
    if not method_card_injection_enabled():
        return ""
    replay_card = _load_replay_card()
    if replay_card is not None:
        return render_method_section(replay_card)
    method_id = select_method(agent_id)
    if not method_id:
        return ""
    return render_method_section(load_method_card(method_id))


__all__ = [
    "ENV_CARD_PATH",
    "ENV_INJECT",
    "method_card_injection_enabled",
    "method_section_for",
    "render_method_section",
]
