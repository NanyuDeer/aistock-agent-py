"""B6 阶段 1：方法卡结构化声明 schema（MethodCard / CheckDecl）。

对齐 `docs/archive/2026-11/specs/2026-11-29-b6-s1-method-card-schema-spec.md`：

1. 两张示范卡（特定「市场追因」+ 通用「反证/证据/停止」）能被 ``MethodCard`` 解析；
2. 非法卡（缺字段 / 非法 method_kind / CheckDecl 缺 check）必须报错；
3. ``load_method_card`` 走 schema 校验，坏卡降级为空 dict（调用方不崩）；
4. ``render_method_section`` 把结构化 CheckDecl 渲染成自然语言（不出现原始 dict repr），
   软约束字段渲染不变；
5. 删 4 张占位卡后：review 静态路由仍工作、morning 无卡可路由（空串降级）；
6. 注入 flag 关闭时 review prompt 逐字节零回归。

全部离线、确定性、不触网、不调 LLM。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

_METHODS_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "aistock_agent" / "prompts" / "methods"
)

_SPECIFIC_METHOD_ID = "market_trace"
_GENERAL_METHOD_ID = "general_verification"

_DEMO_METHOD_IDS = (_GENERAL_METHOD_ID, _SPECIFIC_METHOD_ID)


def _load_card_yaml(method_id: str) -> dict[str, object]:
    path = _METHODS_DIR / f"{method_id}.yaml"
    assert path.exists(), f"示范卡缺失：{path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


# ---------------------------------------------------------------------------
# 1. schema：示范卡可解析 + 硬约束是结构化 CheckDecl
# ---------------------------------------------------------------------------


def test_demo_cards_parse_to_method_card() -> None:
    from aistock_agent.research.methods.card_schema import CheckDecl, MethodCard

    specific = MethodCard.model_validate(_load_card_yaml(_SPECIFIC_METHOD_ID))
    general = MethodCard.model_validate(_load_card_yaml(_GENERAL_METHOD_ID))

    assert specific.method_kind == "specific"
    assert general.method_kind == "general"
    assert specific.method_id == _SPECIFIC_METHOD_ID
    assert general.method_id == _GENERAL_METHOD_ID

    # 硬约束字段是结构化声明（不是自然语言字符串列表）
    for field in (
        "evidence_requirements",
        "falsification_conditions",
        "stop_conditions",
    ):
        decls = getattr(specific, field)
        assert decls, f"{field} 不能为空"
        assert all(isinstance(decl, CheckDecl) for decl in decls)
        assert all(decl.check for decl in decls)
        assert all(decl.expect for decl in decls)

    # 两张卡覆盖第一批 4 个 check 类型
    used = {
        decl.check
        for card in (specific, general)
        for field in (
            "evidence_requirements",
            "falsification_conditions",
            "stop_conditions",
        )
        for decl in getattr(card, field)
    }
    assert used == {
        "evidence_traceable",
        "time_order",
        "evidence_weight",
        "evidence_sufficiency",
    }


def test_invalid_card_rejected() -> None:
    from aistock_agent.research.methods.card_schema import CheckDecl, MethodCard

    valid = _load_card_yaml(_SPECIFIC_METHOD_ID)

    missing_id = dict(valid)
    missing_id.pop("method_id")
    with pytest.raises(ValidationError):
        MethodCard.model_validate(missing_id)

    bad_kind = {**valid, "method_kind": "universal"}
    with pytest.raises(ValidationError):
        MethodCard.model_validate(bad_kind)

    # CheckDecl 缺 check（硬约束字段写错必须报错，节点无法执行空声明）
    with pytest.raises(ValidationError):
        CheckDecl.model_validate({"field": "primary_chain", "expect": "x"})


# ---------------------------------------------------------------------------
# 2. 加载：走 schema 校验，坏卡降级为空 dict
# ---------------------------------------------------------------------------


def test_load_method_card_validates_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from aistock_agent.research.methods import method_selector

    card = method_selector.load_method_card(_SPECIFIC_METHOD_ID)
    assert card["method_id"] == _SPECIFIC_METHOD_ID
    assert card["method_kind"] == "specific"
    assert card["falsification_conditions"][0]["check"]

    monkeypatch.setattr(method_selector, "_METHODS_DIR", tmp_path)
    (tmp_path / "broken.yaml").write_text("method_id: broken\nversion: '1'\n", encoding="utf-8")
    # 缺 name/method_kind → schema 校验失败 → 降级空 dict（调用方不崩）
    assert method_selector.load_method_card("broken") == {}


# ---------------------------------------------------------------------------
# 3. 渲染：结构化 CheckDecl → 自然语言（软约束渲染不变）
# ---------------------------------------------------------------------------


def test_render_structured_checks_as_natural_language() -> None:
    from aistock_agent.research.methods.method_prompt import render_method_section
    from aistock_agent.research.methods.method_selector import load_method_card

    section = render_method_section(load_method_card(_SPECIFIC_METHOD_ID))

    assert "市场追因" in section
    assert "研究步骤" in section
    assert "形成 2-3 条竞争假设" in section  # 软约束字段照旧
    assert "反证条件" in section
    # 结构化声明渲染为「期望 + check 名」，不是原始 dict repr
    assert "触发证据时间必须不晚于现象" in section
    assert "time_order" in section
    assert "'check':" not in section
    assert "{" not in section


def test_render_legacy_string_entries_unchanged() -> None:
    """回放候选卡可能是旧格式（自然语言列表）→ 渲染逻辑仍需兼容。"""
    from aistock_agent.research.methods.method_prompt import render_method_section

    section = render_method_section(
        {
            "method_id": "legacy",
            "name": "旧卡",
            "version": "1",
            "falsification_conditions": ["时间顺序矛盾"],
        }
    )
    assert "时间顺序矛盾" in section
    assert "反证条件" in section


# ---------------------------------------------------------------------------
# 4. 删占位卡 + 路由
# ---------------------------------------------------------------------------


def test_static_routes_after_placeholder_cards_removed() -> None:
    from aistock_agent.research.methods.method_selector import (
        list_method_ids,
        select_method,
    )

    assert select_method("review") == _SPECIFIC_METHOD_ID
    # morning 的 macro_overview 已随占位卡删除：无卡可路由 → 空串降级，不崩
    assert select_method("morning") == ""
    assert list_method_ids() == list(_DEMO_METHOD_IDS)


# ---------------------------------------------------------------------------
# 5. 注入 flag 关闭：逐字节零回归
# ---------------------------------------------------------------------------


def test_review_prompt_byte_identical_when_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from aistock_agent.agents.workers.review import REVIEW_PROMPT, _with_method_section
    from aistock_agent.config import settings

    monkeypatch.delenv("REPLAY_METHOD_CARD_PATH", raising=False)
    monkeypatch.delenv("REPLAY_METHOD_CARD_INJECT", raising=False)
    monkeypatch.setattr(settings, "method_card_injection_enabled", False)

    assert _with_method_section(REVIEW_PROMPT) == REVIEW_PROMPT
