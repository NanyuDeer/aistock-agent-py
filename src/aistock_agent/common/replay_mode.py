"""回放模式运行时开关（横切）。

回放由环境变量控制（``REPLAY_CASE_ID`` / ``REPLAY_AGENT``）。这是**运行时状态**，
不是层6「离线调优」的业务逻辑：tools / agents / domain 都要判断"现在是不是回放"，
若这个判断留在 ``iterate/replay_layer.py``，各层就得反向依赖层6
（六层原则4「工具独立可演化，不跟编排绑死」）。

北极星 §3.1「可回放：归档 query + 结果，回放时复用同一份语料」——
本模块只回答"当前是不是回放"，**回放本身**（打桩、加载切片、路径登记）仍在
``iterate/replay_layer.py``。
"""

from __future__ import annotations

import os


def get_replay_case_id() -> str | None:
    """当前回放切片 ID；非回放返回 None。"""
    return os.environ.get("REPLAY_CASE_ID") or None


def get_replay_agent_id() -> str | None:
    """回放时指定只跑某个 agent（调试用）；未指定返回 None。"""
    return os.environ.get("REPLAY_AGENT") or None


def is_replay_mode() -> bool:
    """是否处于回放模式。"""
    return get_replay_case_id() is not None
