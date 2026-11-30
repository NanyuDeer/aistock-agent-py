"""层4 记忆与知识 —— 短期状态 + 长期记忆 + 缓存。

本包统一承载「记住什么」的三种生命周期：
- state/      短期状态（会话内）：AgentState，LangGraph 运行时状态
- 本层根目录   长期记忆（跨 run）：checkpointer / session_store / preferences /
              facts（FACT 长期事实账本，append-only JSONL + 只读查询）
- cache/      缓存：进程内缓存 / Redis 连接池 / 报告与搜索缓存

边界：不推理、不取数、不写结论。分层依据见总纲 §7.10.2。
"""
