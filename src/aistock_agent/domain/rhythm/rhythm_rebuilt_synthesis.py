"""研研判层结构化输出：用确定性证据生成主线/启动节点展望，失败返回 None（永不 500）。

对齐既有结构化输出契约（domain/prediction/prediction_service.py 的 with_chat_structured_output），
DeepSeek thinking 不支持 tool_choice，必须走 json_mode 绕开（llm.py L156 既有说明）。
"""
from __future__ import annotations

import logging
from typing import Any

from aistock_agent.domain.rhythm.rhythm_rebuilt_validate import prune_invalid
from aistock_agent.model.llm import get_deep_think, with_chat_structured_output
from aistock_agent.prompts.workers.rhythm_master import build_synthesis_prompt
from aistock_agent.schemas.rhythm_master import RhythmEvidence, RhythmSynthesis

logger = logging.getLogger(__name__)


async def run_synthesis(
    evidence: RhythmEvidence, mainline_facts: dict[str, Any] | None = None
) -> RhythmSynthesis | None:
    try:
        structured_llm = with_chat_structured_output(get_deep_think(), RhythmSynthesis)
        resp = await structured_llm.ainvoke(
            [{"role": "user", "content": build_synthesis_prompt(evidence, mainline_facts)}]
        )
    except Exception:
        logger.warning("rhythm_rebuilt.synthesis_failed", exc_info=True)
        return None
    if not isinstance(resp, RhythmSynthesis):
        return None
    # P1-2：按元素保全（剔除非法项），避免全丢
    return prune_invalid(resp)
