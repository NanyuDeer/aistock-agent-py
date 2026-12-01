"""Capability rollout resolver（P0）。

优先级（高 → 低）：
1. ALL_AGENT_ROLLOUT=false → off（全局 kill switch）
2. AGENT_OVERRIDES_JSON 中该 profile 的覆盖
3. manifest.capabilities 指向的 Settings 枚举
4. 默认 off

解析失败一律 fail-closed 返回 off，不抛异常打断业务。
"""

from __future__ import annotations

import json
from typing import Literal

from aistock_agent.agents.manifest import WorkerManifest
from aistock_agent.config import Settings

CapabilityMode = Literal[
    "off",
    "shadow",
    "active",
    "fast",
    "fast_shadow_deep",
    "full",
    "inject",
    "drive",
    "ab",
    "write",
    "enforce",
    "on",
]

_CAPABILITY_SETTINGS: dict[str, str] = {
    "research_kernel": "research_kernel_mode",
    "briefing_contract": "briefing_contract_mode",
    "interactive_analysis": "interactive_analysis_mode",
    "attribution": "attribution_mode",
    "insight": "insight_mode",
    "method_card": "method_card_mode",
    "lineage": "lineage_mode",
    "shadow_archive": "shadow_archive_mode",
}

_ALLOWED: dict[str, frozenset[str]] = {
    "research_kernel": frozenset({"off", "shadow", "active"}),
    "briefing_contract": frozenset({"off", "shadow", "active"}),
    "interactive_analysis": frozenset({"off", "shadow", "active"}),
    "attribution": frozenset({"off", "shadow", "active"}),
    "insight": frozenset({"fast", "fast_shadow_deep", "full"}),
    "method_card": frozenset({"off", "inject", "drive", "ab"}),
    "lineage": frozenset({"off", "write", "enforce"}),
    "shadow_archive": frozenset({"off", "on"}),
}


def _load_overrides(settings: Settings) -> dict[str, object]:
    try:
        raw = json.loads(settings.agent_overrides_json or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _primary_capability(manifest: WorkerManifest) -> str | None:
    if manifest.rollout is None:
        return None
    flag = manifest.rollout.mode_flag
    for capability, env_name in manifest.capabilities.items():
        if env_name == flag:
            return capability
    return None


def resolve_capability(
    settings: Settings,
    profile: str,
    capability: str,
    manifest: WorkerManifest | None,
) -> str:
    """解析单个 capability 的当前模式；未知/非法一律 off。"""
    if not settings.all_agent_rollout or manifest is None:
        return "off"
    if capability not in manifest.capabilities:
        return "off"

    attr = _CAPABILITY_SETTINGS.get(capability)
    if attr is None:
        return "off"
    value = getattr(settings, attr, "off")

    overrides = _load_overrides(settings)
    override = overrides.get(profile)
    if isinstance(override, str):
        if _primary_capability(manifest) == capability:
            value = override
    elif isinstance(override, dict) and capability in override:
        value = override[capability]

    allowed = _ALLOWED.get(capability)
    if allowed is None or value not in allowed:
        return "off"
    return str(value)


def resolve_worker_modes(settings: Settings, manifest: WorkerManifest) -> dict[str, str]:
    """返回 manifest 声明的全部 capability 的当前模式。"""
    return {
        capability: resolve_capability(settings, manifest.id, capability, manifest)
        for capability in manifest.capabilities
    }
