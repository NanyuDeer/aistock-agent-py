"""研究内核层（六层之「层2 编排」）—— 从 brain_v4 迁移 + 新增的共享研究节点。

只建一次，所有深度 profile 共享。P0 提供 debate_gate（反证）+ judgment_writer（单写者）。
后续 P1-P3 在此目录追加 method_selector / problem_definer / risk_override / deliberation 等。

约束（north-star / brain-v4 README）：
- 不复制 brain_v4 代码，用 import 引用；
- 节点只产生中间产物或裁决结果，不替换 worker 的 ReAct 链路。
"""

from __future__ import annotations

import json
import re


def parse_llm_json(text: str) -> dict:
    """宽松解析 LLM 输出的 JSON：剥离代码围栏 + 提取首个 ``{...}``。

    失败返回空 dict（调用方自行降级，不抛异常）。
    """
    text = (text or "").strip()
    fence = re.match(r"^```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    block = re.search(r"\{.*\}", text, re.DOTALL)
    if block:
        try:
            parsed = json.loads(block.group(0))
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {}
