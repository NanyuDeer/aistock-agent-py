"""服务层 —— 待拆的大杂烩（层归属见总纲 §7.10.2 六层职责边界）。

现状 100+ 文件横跨六层，本轮只立标准、暂不拆目录；拆桶时按职责映射：
- 模型层：llm.py
- 记忆与知识层：search_* / cache.py / redis_pool.py / report_cache.py
- 工具与集成层：data_client.py 及数据取数类
- 编排层：event_* / rhythm_* / prediction_* 等业务编排
"""
