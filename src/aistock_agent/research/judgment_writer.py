"""judgment_writer — 兼容入口：单写者裁决/长文 narrative 已迁到 projection/long_form.py（C13）。

行为与迁移前逐字节一致；保留本模块只为兼容既有 import。
``_as_str_list`` / ``_clip_summary`` 一并 re-export：既有的
``research/collaboration/executor.py`` 仍从这里取这两个工具函数。
"""

from __future__ import annotations

from aistock_agent.projection.long_form import (
    _as_str_list,
    _clip_summary,
    render_long_form_narrative,
)
from aistock_agent.schemas.market_trace import MarketTraceResult, MarketTraceSnapshot

__all__ = ["_as_str_list", "_clip_summary", "judgment_writer"]


async def judgment_writer(
    trace: MarketTraceResult,
    snapshot: MarketTraceSnapshot,
    llm: object,
) -> MarketTraceResult:
    return await render_long_form_narrative(trace, snapshot, llm)
