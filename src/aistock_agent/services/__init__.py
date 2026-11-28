"""服务层 —— 六层拆分进行中（层归属见总纲 §7.10.2）。

**阶段1 已完成（2026-11-28）**：低耦合文件已按层迁出，见下。剩余为业务编排，
待阶段2 迁往 ``domain/``。

已迁出（别在本包再新增同类文件）：
- 层3 工具与集成 → ``tools/data/``：data_client / http_client / tavily /
  search_providers / search_service / name_resolver / sector_resolver /
  sector_aliases_store / stock_basic_index / k_band_table / trace_loader /
  entity_recall
- 层4 记忆与知识 → ``memory/cache/``：cache / redis_pool / report_cache / search_cache
- 层5 模型 → ``model/``：llm / token_usage
- 层6 离线调优 → ``verification/``：prediction_validator / prediction_stats /
  condition_met_judge / iterate_analyzer
- 横切 → ``common/``：key_pool / mail_sender / archiver / task_runner /
  task_store / iterate_mail / user_facing_copy

仍在包内（阶段2 待迁 ``domain/``）：event_* / forward_event* / rhythm_* /
prediction_* / sector_* / stock_* / insight_* / 溯源归因研判类，以及
scheduler.py（任务注册表，天然依赖全部业务模块，随阶段2 一起定归属）。
"""
