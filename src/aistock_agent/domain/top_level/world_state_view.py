"""WorldStateView 的最小投影：给 P0 JudgmentEnvelope 挂上世界模型的版本信息。

PRD §4.2 把 WorldStateView 定义为 **P0 JudgmentEnvelope 的领域投影**，不是第二套
judgment / claim / evidence 生命周期。因此这里只有一层壳：

- ``judgment``：唯一版本载体（judgment_id 就是版本唯一键）；
- ``scope`` / ``method_version`` / ``parent_judgment_id`` / ``change_summary`` /
  ``source_revision_id``：版本链与方法版本；
- ``state_claim_ids`` / ``consensus_claim_ids``：对 judgment 内 claim 的**引用**。

本批只做必要的最小接口：状态 claim 的跨日生命周期子对象（PRD §4.3 的 state_key /
lifecycle_status / impact_level）尚未落地，``state_claim_ids`` 只表示「这些
world_change claim 是本版本的状态主张」，不带生命周期语义。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from aistock_agent.schemas.top_level_contract import (
    ClaimEnvelope,
    JudgmentEnvelope,
    parse_case_id,
)

# V1 方法版本：五问判据与证据门槛的版本号。方法更新不改历史运行的版本号。
WORLD_MODEL_METHOD_VERSION = "wm.v1.0"


class WorldStateView(BaseModel):
    """CN 市场范围的 WorldState 读模型（P0 JudgmentEnvelope 的投影）。"""

    model_config = ConfigDict(extra="forbid")

    judgment: JudgmentEnvelope
    scope: Literal["cn_market"] = "cn_market"
    method_version: str = Field(min_length=1)
    parent_judgment_id: str | None = None
    change_summary: str = ""
    state_claim_ids: list[str] = Field(default_factory=list)
    consensus_claim_ids: list[str] = Field(default_factory=list)
    source_revision_id: str | None = None

    @model_validator(mode="after")
    def _v_scope_and_profile(self) -> WorldStateView:
        # V1 只有 market_insight 产出 CN market 状态；节奏 master 不写世界状态。
        parsed = parse_case_id(self.judgment.case_id)
        if parsed["profile"] != "market_insight":
            raise ValueError(
                f"WorldStateView 只投影 market_insight profile，实际 {parsed['profile']}"
            )
        if self.parent_judgment_id == self.judgment.judgment_id:
            raise ValueError("WorldStateView 的 parent_judgment_id 不得等于自身 judgment_id")
        return self

    @model_validator(mode="after")
    def _v_claim_references(self) -> WorldStateView:
        known = set(self.judgment.claims)
        unknown = [
            claim_id
            for claim_id in (*self.state_claim_ids, *self.consensus_claim_ids)
            if claim_id not in known
        ]
        if unknown:
            raise ValueError(f"WorldStateView 引用了 judgment 之外的 claim：{sorted(set(unknown))}")
        return self


def project_world_state_view(
    judgment: JudgmentEnvelope,
    claims: Sequence[ClaimEnvelope],
    *,
    method_version: str = WORLD_MODEL_METHOD_VERSION,
    parent_judgment_id: str | None = None,
    change_summary: str = "",
    source_revision_id: str | None = None,
    state_claim_ids: Sequence[str] | None = None,
) -> WorldStateView:
    """按 question 自动挑状态 / 共识 claim，生成最小 WorldStateView。

    为什么要 ``claims`` 入参：``JudgmentEnvelope`` 只存 claim id，不带 question，
    所以「state_claim_ids 只引用 world_change」这条必须对着 claim 对象校验，
    不能让调用方自己填。

    ``state_claim_ids`` 显式传入时以调用方为准（仍受「必须落在 judgment.claims 内」校验）：
    V1-M2 影子要把「状态归类」与「行情事实」区分开，两者都是 world_change，
    自动挑选会把事实 claim 也算成状态。
    """
    by_id = {claim.claim_id: claim for claim in claims}
    missing = [cid for cid in judgment.claims if cid not in by_id]
    if missing:
        raise ValueError(f"WorldStateView 投影缺少 claim 对象：{missing}")

    if state_claim_ids is None:
        chosen_state = [
            cid for cid in judgment.claims if by_id[cid].question == "world_change"
        ]
    else:
        chosen_state = list(state_claim_ids)

    consensus_claim_ids = [
        cid for cid in judgment.claims if by_id[cid].question == "expectation"
    ]
    return WorldStateView(
        judgment=judgment,
        method_version=method_version,
        parent_judgment_id=parent_judgment_id,
        change_summary=change_summary,
        state_claim_ids=chosen_state,
        consensus_claim_ids=consensus_claim_ids,
        source_revision_id=source_revision_id,
    )
