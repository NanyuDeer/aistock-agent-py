"""层1 交互与运行时 —— 事件流消费进程入口。

与 ``agents/workers/`` 的区别（改名原因，2026-11-28）：
- ``agents/workers/``：**LLM 分析 worker**（morning / review / event …），由调度器或图调用；
- 本包：**独立进程**，订阅 Redis Stream（stock_trace / insight），常驻消费，
  入口形如 ``python -m aistock_agent.consumers.stock_trace_consumer``。

原名为 ``workers/``，与 ``agents/workers/`` 语义冲突（一个是入口进程、一个是分析角色），
故改名 ``consumers/`` 明确其运行时入口定位。
"""
