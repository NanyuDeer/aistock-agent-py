"""方法卡结构化声明 schema（Config 层，B6 阶段 1）。

方法卡是**数据**，背后是解释器（代码）。本模块只定义声明形态，不含检查实现：

- 元数据：``method_id`` / ``name`` / ``version`` / ``method_kind``（general|specific）
  / 适用与不适用问题——用于选卡与分类；
- 软约束：``research_steps`` / ``failure_cases``——渲染成自然语言注入 prompt；
- 硬约束：``evidence_requirements`` / ``falsification_conditions`` / ``stop_conditions``
  ——结构化 ``CheckDecl``，由节点解释器解析后强制检查。

纪律（north-star §1.2 / B6 总纲）：

1. 方法卡停在硬化光谱的 Config 层：改 YAML 即迭代，不用改代码。
2. ``check`` 是「人写的算子库」里的类型名，**不在线自动加类型**；新增检查方式必须写代码。
3. ``extra="forbid"``：卡片字段写错（拼写/未知字段）必须报错，而不是静默带病运行。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class CheckDecl(BaseModel):
    """一条硬约束声明（解释器按 ``check`` 分派到确定性检查函数）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    check: str
    #: 检查作用对象（如 primary_chain / main_hypothesis / all_candidates / confirmed）
    field: str | None = None
    #: 期望的自然语言描述：渲染 prompt + 审计留痕用
    expect: str = ""


class MethodCard(BaseModel):
    """一张方法卡的完整声明（元数据 + 软约束 + 硬约束）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    method_id: str
    name: str
    version: str
    #: 通用分析方法 / 特定分析方法（锚定 north-star §1.2 原话的分类）
    method_kind: Literal["general", "specific"]

    applicable_problems: list[str] = Field(default_factory=list)
    inapplicable_problems: list[str] = Field(default_factory=list)

    # 软约束：渲染成自然语言交给 LLM 参考
    research_steps: list[str] = Field(default_factory=list)
    failure_cases: list[str] = Field(default_factory=list)

    # 硬约束：结构化声明，节点强制检查（阶段 2/3 实现检查函数与驱动）
    evidence_requirements: list[CheckDecl] = Field(default_factory=list)
    falsification_conditions: list[CheckDecl] = Field(default_factory=list)
    stop_conditions: list[CheckDecl] = Field(default_factory=list)

    output_structure: list[str] = Field(default_factory=list)
    eval_cases: list[str] = Field(default_factory=list)


__all__ = ["CheckDecl", "MethodCard"]
