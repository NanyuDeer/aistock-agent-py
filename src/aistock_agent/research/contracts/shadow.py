"""影子对比信封（离线评测基础设施）：baseline/candidate 统一外层契约。

用途：让「统一报告对比评测台」能容纳所有出报告 agent 的新旧影子对比。
评测台只认本信封的外层字段，内层 ``content`` 按 ``content_type`` 分派渲染。

约定：
- 外层字段强约束（``extra="forbid"``），防 review/morning/后续 agent 字段漂移；
- 内层 ``content`` 宽松（``dict | str | None``），不强建模多态内容；
- 采不到的量（token/timings/evidence_count/comparison）写 ``None``，绝不写 0 冒充；
- ``slot`` 简报类用 pre/mid/post，非简报类（review 等）用 None。
"""

from __future__ import annotations

from typing import Literal

from . import V4Contract

# 内层内容类别：渲染分派的唯一依据
ShadowContentType = Literal["briefing_v1", "markdown", "dual_layer", "json"]
# 简报时段：pre=晨报 mid=午报 post=晚报；非简报类为 None
ShadowSlot = Literal["pre", "mid", "post", None]
# 影子 candidate 状态：valid=校验通过 invalid=校验失败 insufficient=证据不足
ShadowStatus = Literal["valid", "invalid", "insufficient", None]


class ShadowSide(V4Contract):
    """单侧产出（baseline 或 candidate）—— 外层字段强约束，内容宽松。"""

    variant: str
    content_type: ShadowContentType
    content: dict[str, object] | str | None = None
    status: ShadowStatus = None


class ShadowComparisonEnvelope(V4Contract):
    """影子对比统一信封：评测台只认这层字段。"""

    feature_id: str
    report_date: str
    slot: ShadowSlot = None
    run_id: str
    profile: str
    as_of: str | None = None
    baseline: ShadowSide
    candidate: ShadowSide
    token: dict[str, object] | None = None
    timings: dict[str, object] | None = None
    evidence_count: int | None = None
    comparison: dict[str, object] | None = None
