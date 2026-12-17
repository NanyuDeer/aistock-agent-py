"""应用配置 — pydantic-settings 读取环境变量"""

import json
import os
import random
from typing import Annotated, Literal

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode


def _parse_string_list(v: object) -> object:
    """支持逗号分隔和 JSON 数组两种环境变量格式（cors_origins / holidays_extra 共用）。

    NoDecode 阻止 pydantic-settings 预先 JSON 解析，原始字符串传入 before-validator。
    此处先尝试 JSON 解析（处理 ["a","b"] 格式），失败则按逗号分割（处理 a,b 格式）。
    """
    if isinstance(v, str):
        # 先尝试 JSON 数组格式（["a","b"]）
        try:
            parsed = json.loads(v)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        # 退回逗号分隔格式（a,b）
        return [item.strip() for item in v.split(",") if item.strip()]
    return v


class Settings(BaseSettings):
    """全局配置，从 .env.{APP_ENV} 或环境变量读取"""

    # Node.js 后端地址
    node_api_base_url: str = "http://localhost:3000"

    # LLM — quick_think（默认 API）
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    quick_think_model: str = "gpt-4o-mini"
    # LLM — deep_think（可使用不同 API，如 DeepSeek 直连）
    # 若未配置则 fallback 到 openai_api_key / openai_base_url
    deep_think_api_key: str = ""
    deep_think_base_url: str = ""
    deep_think_model: str = "gpt-4o"
    # Embedding — 行业语义匹配（对齐硬约束：必须独立配置，禁用 LLM 端点做 embedding）
    # 未配置时仅 fallback 到 openai_*（供测试）；生产必须显式配置支持 embedding 的服务。
    embedding_api_key: str = ""
    embedding_base_url: str = ""
    embedding_model: str = "text-embedding-3-small"
    # 双模型参数 — 从配置读取，避免硬编码（model/llm.py 引用）
    quick_think_temperature: float = 0.1
    quick_think_max_tokens: int = 2000
    deep_think_temperature: float = 0.3
    deep_think_max_tokens: int = 4000
    # LLM 客户端重试次数（OpenAI SDK 对 5xx/429 做指数退避重试）。
    # 2026-11-27 起上游 relay 的 deepseek-v4-flash 通道反复瞬时 503
    # （"No available channel"），SDK 默认 2 次（约 1.5s 窗口）不足以跨过抖动，
    # 导致事件理解/传导成批失败且事件被永久丢弃。5 次 ≈ 7.5s 窗口。
    llm_max_retries: int = 5

    # Redis（与 Node.js 共用实例，db=1 避免 key 冲突）
    redis_url: str = "redis://localhost:6379/1"
    # 连接池最大连接数（main.py lifespan 传给 RedisPool.init）
    redis_max_connections: int = 10
    # Stock Trace 使用 Node Outbox 所在的 Redis DB；独立 Consumer 进程使用该连接。
    stock_trace_redis_url: str = "redis://localhost:6379/2"
    stock_trace_consumer_group: str = "stock-trace-workers"
    stock_trace_consumer_block_ms: int = 1000
    # Pending 消息达到该空闲时间后，可由任意 Consumer 接管重试。
    stock_trace_pending_claim_idle_ms: int = 3000
    stock_trace_max_attempts: int = 3
    # Consumer 集成模式开关：true=在 agent-py 主进程 lifespan 内启动（一次重启即可），
    # false=需独立进程运行（python -m aistock_agent.consumers.stock_trace_consumer）。
    # 默认启用；STOCK_TRACE_CONSUMER_ENABLED=false 可关闭回滚。
    stock_trace_consumer_enabled: bool = True
    stock_refutation_enabled: bool = False
    stock_refutation_model: str = ""
    # Tool calling provides a schema-bound response across OpenAI-compatible models.
    stock_trace_structured_output_method: Literal[
        "function_calling", "json_mode", "json_schema"
    ] = "function_calling"
    # SNAPSHOT_NOT_READY 空转兜底：首次命中起超过该秒数仍未就绪 → SNAPSHOT_TIMEOUT 死信
    stock_trace_snapshot_not_ready_timeout_seconds: int = 600
    # DLQ 巡检：每隔 N 秒检查一次；DLQ 长度>0 持续超过该秒数触发告警
    stock_trace_dlq_inspect_interval_seconds: int = 60
    stock_trace_dlq_alert_after_seconds: int = 900
    # DLQ 自治回收：死信滞留超过该秒数即自动丢弃（记日志留审计）。
    # 结构性问题码（不可重投）与关联历史快照已结算的死信（如 snapshot 已清理）重试永远无法成功，
    # 不应无限滞留 DLQ 积累告警；超过保留期由巡检统一回收，封顶堆积并消除反复告警。
    stock_trace_dlq_retention_seconds: int = 86400

    # ===== 自选股洞察（watchlist insight）=====
    # 独立 Redis db，与 stock_trace db=2 隔离
    insight_redis_url: str = "redis://localhost:6379/3"
    insight_consumer_group: str = "watchlist-insight-workers"
    insight_consumer_block_ms: int = 1000
    # Pending 消息达到该空闲时间后，可由任意 Consumer 接管重试。
    insight_pending_claim_idle_ms: int = 3000
    insight_max_attempts: int = 3
    # Consumer 集成模式开关：true=在主进程 lifespan 内启动（同 stock_trace）
    insight_consumer_enabled: bool = True
    # 归因 LLM 受约束选择用 json_mode 结构化输出（PRD 第 9 节）
    insight_structured_output_method: Literal["function_calling", "json_mode", "json_schema"] = (
        "json_mode"
    )
    # 主因 label 主题概括关键词长度上限（PRD：建议 ≤12 字）
    insight_label_max_chars: int = 12
    # 归因任务轻，默认 quick_think
    insight_llm_model: Literal["quick_think", "deep_think"] = "quick_think"
    # 午盘触发后补抓窗口（分钟，PRD §8：15-20 分钟；Node 侧 cron 使用）
    insight_refetch_minutes: int = 20

    # HTTP 超时（main.py lifespan 传给 HttpClientPool.init）
    http_timeout_seconds: float = 10.0

    # Tavily API 池（逗号分隔，支持多成员共享额度）
    # 优先使用 TAVILY_API_KEYS；若只有单人，用 TAVILY_API_KEY 兼容
    tavily_api_key: str = ""
    tavily_api_keys: str = ""

    # 搜索引擎多供应商 failover（辩论 2026-08-18）
    # 逗号分隔多 key 池；缺配置则该 provider 惰性不注册
    doubao_api_key: str = ""
    doubao_api_keys: str = ""
    anysearch_api_key: str = ""
    anysearch_api_keys: str = ""
    # 启用的 provider 集合，逗号分隔；空=默认 "tavily,doubao,anysearch"。
    # 顺序即链路调用顺序：TavilyService.search 按此顺序逐个 provider failover。
    # 注意：链路顺序由此配置决定，不再由 _build_providers 硬编码（2026-08-24）。
    search_enabled_providers: str = ""
    # 整链 fail-fast 总预算（秒）
    search_budget_seconds: float = 10.0

    # 抖音视频转写（硅基流动 SenseVoice；E:/changer_learning 已验证）
    douyin_api_key: str = ""
    # 可选：显式指定 ffmpeg/ffprobe 路径（默认走 PATH 查找）
    ffmpeg_binary: str = ""
    ffprobe_binary: str = ""

    # 服务（Python 8080 / Node.js 3000）
    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    # 内网鉴权
    internal_api_token: str = "change-me-in-production"

    # CORS 允许的源列表（api/middleware.py setup_middleware 读取）
    # 支持逗号分隔（CORS_ORIGINS=http://a,http://b）或 JSON 数组格式（CORS_ORIGINS=["a","b"]）
    # NoDecode 阻止 pydantic-settings 预先 JSON 解析，交给 _parse_cors_origins 统一处理
    cors_origins: Annotated[list[str], NoDecode] = ["*"]

    # 补充节假日表（HOLIDAYS_EXTRA，YYYY-MM-DD 逗号分隔或 JSON 数组，复用 cors_origins 解析模式）
    # 用途：chinese_calendar 1.11.0 仅覆盖 2004-2026，2027 起 is_trading_day 走越年 fallback
    # （只跳周末，精度损失）。此列表提供覆盖范围之外的补充休市日，让越年判定恢复精度。
    # 空列表时 is_trading_day 行为与拆分前逐字节一致。
    holidays_extra: Annotated[list[str], NoDecode] = []

    # 健康检查：是否在 /health/ready 中探测 LLM 连通性。
    # 默认关闭——避免 readiness 探针每次消耗 token；需探测时设 HEALTH_CHECK_LLM=true。
    health_check_llm: bool = False

    # 是否将 /chat/* 路由切换到新 CHAT 子图（compile_chat_graph）。
    # 默认 False 走老路径；上线时切 True，出问题立即切回。
    chat_graph_enabled: bool = False

    # C11 阶段 3：工具权限硬门禁（policy gate，env TOOL_POLICY_GATE_ENABLED）。
    # 默认 False = 不检查、行为与改造前逐字一致（零回归）。
    # 开启后 safe_tool_call / 动态工具执行前按 tools/policy.py 的「agent × 精确工具名」
    # 白名单授权；未声明即拒绝（fail-closed），拒绝返回固定文本、原工具不执行。
    tool_policy_gate_enabled: bool = False

    # LangSmith 追踪（默认关闭，生产按需开启）
    langsmith_enabled: bool = False
    langsmith_api_key: str | None = None
    langsmith_project: str = "aistock-agent"

    # ===== Langfuse 观测（2026-12-01，默认关闭）=====
    # 第三套计量：只做 trace/成本归因观测，不参与 TokenMeter 预算与 chat 计费。
    # 服务器自托管，只绑内网端口；看板经 SSH 隧道访问。
    # 关闭时 observability/langfuse_tracing 是严格 no-op（零回归）。
    langfuse_enabled: bool = False
    langfuse_host: str = "http://127.0.0.1:3020"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # ===== Worker rollout（P0，默认全部 off）=====
    # 不为每个 worker 新增布尔；resolver 按 capability 枚举 + manifest + overrides 解析。
    research_kernel_mode: Literal["off", "shadow", "active"] = "off"
    briefing_contract_mode: Literal["off", "shadow", "active"] = "off"
    interactive_analysis_mode: Literal["off", "shadow", "active"] = "off"
    attribution_mode: Literal["off", "shadow", "active"] = "off"
    insight_mode: Literal["fast", "fast_shadow_deep", "full"] = "fast"
    method_card_mode: Literal["off", "inject", "drive", "ab"] = "off"
    lineage_mode: Literal["off", "write", "enforce"] = "off"
    shadow_archive_mode: Literal["off", "on"] = "off"
    # 全局 kill switch：false 时 resolver 一律返回 off。
    all_agent_rollout: bool = True
    # 例外覆盖，JSON：{"midday": "shadow"} 或 {"midday": {"research_kernel": "active"}}
    agent_overrides_json: str = "{}"

    # LangGraph checkpointer 后端（memory / sqlite / redis）
    # memory=MemorySaver（开发默认，已可用）；sqlite/redis 需安装对应
    # langgraph-checkpoint 子包，未安装时 get_checkpointer 优雅降级到 MemorySaver
    checkpointer_backend: str = "memory"
    # sqlite backend 的数据库路径（仅 checkpointer_backend="sqlite" 时使用）
    sqlite_path: str = ".langgraph.db"
    # sqlite busy_timeout（秒；sqlite3 默认 5.0）。多 worker 并发写短暂争用时
    # sqlite 抛 "database is locked"；30s 覆盖争用窗口（Phase 5 Task 3 低成本先行项）。
    sqlite_busy_timeout: float = 30.0
    # 定时任务执行记录库（services/task_store.py）。与 .langgraph.db 同目录的
    # 独立文件：检查点是 LangGraph 内部格式，执行记录是业务可查表，混放会让
    # 两种生命周期互相牵制（清理检查点不该动执行历史）。
    task_runs_path: str = "task_runs.db"
    # 定时任务是否走统一执行外壳（services/task_runner.py）：拿到执行记录 + 传输层
    # 重试。默认关闭 —— 灰度开关，关掉即回到改造前的直调路径。
    scheduler_task_runner_enabled: bool = False
    # 灰度白名单（逗号分隔 job id）。空 = 开关打开时全部走外壳。
    # 建议按 job 逐个开并 diff 当日产出物：agent 任务改路径后若哪个 worker 依赖
    # 了调用方的隐式行为，产出物会先在这里露头。
    scheduler_task_runner_tasks: str = ""

    # 定时调度（APScheduler AsyncIOScheduler，集成到 main.py lifespan）
    # 关闭后 lifespan 不启动调度器（开发/测试环境可设 SCHEDULER_ENABLED=false）
    # ⚠️ APScheduler day_of_week 编号与标准 crontab 不同：0=Monday（ISO），
    #    标准 crontab 0=Sunday。from_crontab 直接按 APScheduler 语义解释数字，
    #    "1-5" 实为周二~周六（周一=0 被跳过）。必须用 "0-4"（周一~周五）！
    scheduler_enabled: bool = True
    scheduler_morning_cron: str = "50 8 * * 0-4"  # 晨报：工作日 08:50
    # ===== P1-3a：晨报研判契约影子模式（默认关，零回归）=====
    # 开启后在既有晨报产出后，用确定性适配器构建 BriefingEnvelope 并落 RunArchive
    # （baseline=旧报告 / candidate=契约信封），仅审计观测，不改变用户可见输出。
    morning_judgment_shadow: bool = False
    # ===== P1：晨报 T1 研究影子（默认关，零回归）=====
    # 开启后旧链照常产出用户可见晨报；T1 在后台跑 5 阶段并把候选写入 RunArchive。
    morning_t1_shadow: bool = False
    # T1 影子预算：0 = 只观测不设硬限（影子对比后再定）
    morning_t1_token_budget: int = 0
    # T1 硬截止（Asia/Shanghai，HH:MM）；超时回退旧确定性适配器
    morning_t1_deadline: str = "08:58"
    # 定向补搜最多覆盖的歧义事件数
    morning_t1_max_searches: int = 5
    # T1 证据阶段是否读取前一交易日 FACT 账本（L3）；默认关。
    morning_t1_facts_enabled: bool = False
    scheduler_midday_cron: str = "5 12 * * 0-4"  # 盘中报：工作日 12:05（错开 12:00 抓取,H3）
    # 午报播报（音频/双人）：工作日 12:15，错峰于 12:05 midday 落库之后
    scheduler_midday_broadcast_cron: str = "15 12 * * 0-4"
    scheduler_review_cron: str = "30 15 * * 0-4"  # 复盘：工作日 15:30
    scheduler_snapshot_cron: str = "35 15 * * 0-4"  # 快照：工作日 15:35
    # 短线情绪温度：收盘后 15:45（紧随快照 15:35）。
    # 17:00（2026-11-03）：原 15:45 早于 Tushare 日线就绪，任务每日空跑导致归档恒空
    scheduler_sentiment_cron: str = "0 17 * * 0-4"
    scheduler_iterate_cron: str = "40 15 * * 0-4"  # 迭代：工作日 15:40
    # 播报链路：工作日 09:00（morning→wind_leader→hot_burst→broadcast）
    scheduler_broadcast_cron: str = "0 9 * * 0-4"
    scheduler_timezone: str = "Asia/Shanghai"

    # ===== 迭代 Agent 自动闭环（iterate）=====
    # 默认关闭；服务器沙盒 .env 设 ITERATE_ENABLED=true 开启
    iterate_enabled: bool = False
    # A 链路（晚间 iterate 分析报告）触发模式：
    # auto=full 快照后自动跑（默认，零回归）；manual=只允许 scripts/trigger_iterate.py 手动触发。
    # 注意与 iterate_enabled 区分：后者只控制 B 链路（产片/跑案例/日报）。
    iterate_report_mode: Literal["auto", "manual"] = "auto"
    # 数据目录（切片/标准答案/实验/报告，均 gitignore）
    iterate_data_dir: str = "data"
    # 每日消费/报告：工作日 17:00（产片 16:30 之后；错开 16:00 prediction_validate）
    iterate_cron: str = "0 17 * * 0-4"
    # 产片：工作日 16:30（收盘快照 15:35 之后；错开 16:00 prediction_validate）
    iterate_case_build_cron: str = "30 16 * * 0-4"
    iterate_max_rounds: int = 5  # 每案例变体轮数上限
    iterate_target_score: float = 0.8  # 归因相似度达标值
    iterate_max_daily_cases: int = 3  # 每日消费历史案例上限
    iterate_round_timeout_seconds: int = 600  # 每轮实验子进程超时
    # C-3（2026-08-14）：禁止作为迭代仓库根的路径黑名单（fail-closed），
    # 防止对非 git 目录恢复基线失败后静默污染
    iterate_forbidden_repo_roots: list[str] = []
    # A-1（2026-08-14）：judge 上线前校准闸门（默认关闭）——开启时
    # calibration.calibration_passed() 必须达标（命中率 >= 0.8）
    iterate_calibration_required: bool = False
    # ── 五期校准：no_improvement 终止（裁决书 D4/N3 落地）──
    # delta 未配置（None）→ 禁用（现状：stalled 仅观测）；compute_delta.py 校准后
    # 配置 ITERATE_NO_IMPROVE_DELTA 启用。
    iterate_no_improve_delta: float | None = None
    no_improve_max_stalls: int = 4
    # SMTP 报告（QQ 邮箱授权码；2026-08-14 加 QQ_SMTP_* 别名——.env.development
    # 用 QQ_SMTP_USER/AUTH/TO 键名，与字段名不匹配导致 settings 读不到 →
    # mail_not_configured，报告无法发送；LLM key 正常因 OPENAI_API_KEY 恰好匹配）
    iterate_smtp_host: str = ""
    iterate_smtp_port: int = 465
    iterate_smtp_user: str = Field(
        default="", validation_alias=AliasChoices("QQ_SMTP_USER", "ITERATE_SMTP_USER")
    )
    iterate_smtp_password: str = Field(
        default="",
        validation_alias=AliasChoices("QQ_SMTP_AUTH", "ITERATE_SMTP_PASSWORD"),
    )
    iterate_mail_to: str = Field(
        default="", validation_alias=AliasChoices("QQ_SMTP_TO", "ITERATE_MAIL_TO")
    )
    # ---- evening_chain 事件驱动重构（spec: 2026-07-29）----
    # quick review：15:30 收盘后基于腾讯实时行情立即产出
    scheduler_review_quick_cron: str = "30 15 * * 0-4"
    # full review：18:30 收盘后完整数据覆盖 quick（2026-09-03 组长裁决 20:30→18:30）
    scheduler_review_full_cron: str = "30 18 * * 0-4"
    scheduler_prediction_validate_cron: str = "0 16 * * 0-4"  # 预测到期验证：工作日 16:00
    # 预测验证统计出口（D3，与验证解耦独立调度）：16:05 验证落库后汇总命中率/baseline
    scheduler_prediction_stats_cron: str = "5 16 * * 0-4"
    # ── 溯源弱反馈观测层（spec §13.3 / 计划 Phase 7 Task 7.1，P6'） ──
    # **本期只有观测层**：聚合链上溯源信号 × 预判验证结果 → 建议（降权/提级/观望）→ 落审计表；
    # 不修改溯源 prompt / 驱动类型判定 / 预判输入，也不真正应用权重（应用层待真实样本后立项）。
    # mode: observe=只记录建议（默认）；off=运维开关（不读不写）；apply 未实现（配置为其他值
    # 会告警回落 observe）。
    attribution_feedback_mode: str = "observe"
    # 观察窗口（交易日数）与最小样本守卫（样本不足 → 建议"样本不足-观望"）
    attribution_feedback_window: int = 60
    attribution_feedback_min_samples: int = 10
    # 建议阈值：hit_rate < low → 建议降权；> high → 建议提级；其余观望（需 0<=low<high<=1）
    attribution_feedback_low_threshold: float = 0.35
    attribution_feedback_high_threshold: float = 0.65
    # 聚合单元 key：relation(默认，链上驱动关系) / relation_sector / sector /
    # driver_type / driver_type_sector（后两者需回读复盘报告取大盘 driver_type）
    attribution_feedback_unit: str = "relation"
    # 16:10（prediction_validate 16:00 + stats 16:05 之后）工作日执行，观测期持续采样
    scheduler_attribution_feedback_cron: str = "10 16 * * 0-4"
    # 条件成立判定·事件类 ② 层受限 LLM 开关（spec §12.4，Task 5.1，2026-09-17）：
    # 默认 False——condition_met 是"只写 true 不可撤回"的写入，LLM 半确定性结论先不放开；
    # 开启后仅事件类条件、输入限定"事件标题+进展摘要+条件文本"，每次判定留痕。
    condition_met_event_llm_enabled: bool = False
    # 每日长线风口板块批量预判（板块四环 spec §6.3）：工作日 19:30 收盘后对 leaders
    # 自选股洞察轻量预判（阶段 2，2026-09-03）已于 2026-09-13 彻底移除：
    # scheduler_light_predict_midday_cron / scheduler_light_predict_close_cron 两个字段已删除
    # 页风口板块逐板块 predict_sector（source_type=sector_prediction，幂等跳过）。
    # 时刻选 19:30 的原因：review_full 18:30 会再触发主因板块级联预判落库，其后拉榜做
    # "主因板块排除"才最准；同时错开 16:00 prediction_validate 到期验证高峰。
    # （2026-09-03 组长裁决：review_full 20:30→18:30、板块批量 21:30→19:30，整体前移。）
    # ⚠️ APScheduler day_of_week 0=周一，crontab 必须用 0-4 表示周一~周五，禁止写 1-5。
    scheduler_sector_wind_prediction_cron: str = "30 19 * * 0-4"
    # 板块预见 confidence 门（LINEAGE-01，默认关闭）：False=全部板块照常级联预判（零回归）；
    # True=仅对归因置信度 high/medium 的板块触发 predict_sector，low（证据不足）跳过并留痕
    # sector_prediction_skipped_low_confidence。开启前需灰度观察，回滚只需置 false。
    sector_prediction_confidence_gate_enabled: bool = False
    # 节奏大师三时点（spec §8/D13）：17:30 收盘定档 + 次日 9:00 盘前 + 12:30 午间
    # 17:30 收盘定档（周一至周五；周五收盘生成下周一预告）
    # ⚠️ 2026-11-13 由 16:05 推后至 17:30：情绪归档 `scheduler_sentiment_cron` 在 17:00
    #    起跑（Tushare 日线未推完会重试 10/20 分钟，最坏 17:20 落盘），而卡片读归档取
    #    「近 7 个交易日」的尾部。16:05 早于归档，导致每张卡实际用的是 T-2 温度、
    #    却声明 basis_date=T-1（诊断见 docs/superpowers/specs/2026-11-13-*-diagnosis.md）。
    #    17:30 留 10 分钟余量。改动须与 sentiment 的 cron 联动，勿单独回调本项。
    # 收盘定档（周一至周五；APScheduler 0=周一，禁用 1-5）
    scheduler_rhythm_after_close_cron: str = "30 17 * * mon-fri"
    scheduler_rhythm_morning_cron: str = "0 9 * * 0-4"  # 次日 9:00 盘前（当日节奏）
    scheduler_rhythm_midday_cron: str = "30 12 * * 0-4"  # 12:30 午间（当日节奏）
    # 14:30 尾盘确认（当日节奏，只降不升）：midday 12:30 之后到收盘前没有任何修正点，
    # 下午跳水（如 2026-11-12 中午 +0.2% → 收盘 -0.67%、炸板率 55%）无人捕捉。
    # 继承 midday 的档位，用 14:25 快照做最后一道下调。
    scheduler_rhythm_tail_cron: str = "30 14 * * mon-fri"
    # 盘中快照归档（spec §11.5 / T0）：12:25 早于 midday 12:30 五分钟，
    # 归档存在即代表「决策时刻可拿到的口径」，为盘中阈值离线寻优积累样本。
    scheduler_intraday_snapshot_cron: str = "25 12 * * mon-fri"
    # 尾盘快照：14:25 早于 tail 14:30 五分钟，口径同 12:25（文件名后缀区分）
    scheduler_intraday_snapshot_tail_cron: str = "25 14 * * mon-fri"
    rhythm_verification_enabled: bool = False  # 分支验证每日 job 开关（v1 默认关）
    # 稠密成交带（dense_band）接入节奏支撑/压力：默认 False 保持旧极值法（零回归）。
    # 开启后 rhythm_master 调 dense_band 产出 dense_support/dense_pressure 传入
    # build_technical_branches；先影子比对分支触发与文案再考虑默认开。
    rhythm_dense_band_enabled: bool = False
    # 退潮闸门（2026-11-13 裁决 C）：当日炸板率超过阈值 → 次日仓位封顶轻仓。
    # 数据源：恐贪 indicators 的 break_rate（= 100 - seal_rate），随 after_close 的
    # basis_date 取当日收盘口径。
    # 背景：11-12 收盘炸板率 54.76%、涨停 86→38，但仓位判定只看均线/主线/事件，
    # 退潮信号完全不在输入里，次日仍按默认半仓处理。
    rhythm_retreat_break_rate_threshold: float = 50.0
    rhythm_retreat_cap_index: int = 1
    # 跨日变更归因（spec §10）：默认关，影子期 3 个交易日后再开
    rhythm_delta_enabled: bool = False
    # 节奏大师主线/仓位节奏开关（spec §9.2）：False=回退旧主档文案（RHYTHM_MAINLINE_ENABLED）
    rhythm_mainline_enabled: bool = True
    # 主线候选清单路径（v35 活动配置灰度）：留空 = 默认 v5 冻结基线。
    # 生产用 pydantic 读 `.env.production`，不会回写 os.environ；mainline_engine 的
    # CANDIDATES_PATH 优先取进程 env（运维临时覆盖），再回退本项（2026-12-10 修）。
    mainline_candidates_path: str | None = None
    # ===== 新链 D1（T11）：节奏大师契约化 + 影子归档（默认关，零行为变化）=====
    # shadow=True 时：卡照常落库、用户可见输出逐字不变，只额外把「候选卡 + 本次录制的
    # 冻结响应（rhythm_responses）」写入 RunArchive，供回放产片与双栏对比。
    # 与 morning/review 的区别：本批不属于行为切换，enabled 打开也不改判定逻辑。
    rhythm_master_judgment_shadow: bool = False
    rhythm_master_judgment_enabled: bool = False
    # 任务 5 · 节奏大师四态上限（2026-12-15 组长裁决）：正式验收完成前生产沿用
    # 现行仓位逻辑 → 默认 False（不判定四态、不压档、不改变现有输出）。
    # 验收通过后由部署清单显式置 true 开启；回放/验收脚本可显式打开。
    rhythm_market_state_enabled: bool = False
    # 重大事件时间线（Event Entity）物化开关（spec §5A.3/§10.2）：app-api /internal/event-entities
    # 端点已落地（app-api 2026-09-15 起），默认开启：News 通道的重大事件物化为 Event Entity，
    # 供重大事件时间线展示。物化失败只 warning，不阻断抓取/传导主链路（EVENT_ENTITY_ENABLED）。
    event_entity_enabled: bool = True
    # 未来事件影响板块预计算（时间线 impact_sectors，2026-09-24）：对 calendar 未来事件做
    # 行业向量（KG 语义）匹配 Top3 写回 /internal/event-entities；无可靠行业保持 []（不 LLM 强猜）。
    # 独立 cron，失败只告警不阻断主链路（IMPACT_SECTORS_PRECOMPUTE_ENABLED）。
    impact_sectors_precompute_enabled: bool = True
    # 预计算 cron：每日 07:00（在 app-api Calendar 物化 cron 06:40 之后，吃当日新物化实体）
    scheduler_impact_sectors_precompute_cron: str = "0 7 * * *"
    # ── 统一事件抓取中台调度（2026-08-12；2026-08-13 盘前全量 07:30→08:45） ──
    scheduler_event_scrape_cron: str = "45 8 * * 0-4"  # 盘前档：08:45 全量（紧邻晨报 08:50）
    scheduler_event_scrape_intraday_cron: str = (
        "0 10-14 * * 0-4"  # 盘中档：10:00-14:00 每小时（含 12:00，午间公告/新闻增量）
    )
    scheduler_event_scrape_early_cron: str = (
        "45 8 * * 0-4"  # 早间刷新：08:45（晨报 08:50 前最后一刷，与盘前档合并）
    )
    scheduler_event_scrape_close_cron: str = "5 15 * * 0-4"  # 收盘汇总：15:05（复盘/播报消费）
    # ── 非交易日事件抓取（2026-10-14）：周末/节假日仍有政策、公告等重大消息 ──
    # 交易日 Job 受 cron 0-4（周一到周五）+ 函数内 is_trading_day 双重守卫，
    # 非交易日不抓取 → 事件时间轴断档。此 cron 每日 08:30/12:00/18:00/22:00 触发，
    # 由 scheduler 侧反向守卫（非交易日才执行）拦截，交易日直接 return，互不干扰。
    # 复用现有 run_event_scrape(mode="intraday")，不新增抓取逻辑。
    scheduler_event_scrape_non_trading_cron: str = "30 8,12,18,22 * * *"
    # ── 金十快讯（外围资讯源，2026-10-15 外围资讯标记批次）──
    jin10_enabled: bool = True
    jin10_flash_url: str = "https://flash-api.jin10.com/get_flash_list?channel=-8200&vip=1"
    # 客户端标识（外部标识，非凭据；禁止明文写入 AGENTS.md / 公开面）
    jin10_app_id: str = "bVBF4FyRTn5NJF5n"
    jin10_version: str = "1.0.0"
    # ── 节奏大师·事件前瞻（spec §5.11/裁决 C7）──
    scheduler_calendar_seed_cron: str = "30 7 * * 0-4"  # 种子导入+候选晋升（盘前）
    scheduler_calendar_scrape_cron: str = "40 7 * * 0-4"  # 韭研+L3 搜索兜底（盘前）
    scheduler_expectation_diff_cron: str = "0 8 * * 0-4"  # 预期差首判（隔夜 US_OVERNIGHT）
    scheduler_expectation_diff_intraday_cron: str = "30 11,13 * * 0-4"  # 预期差补判（A股上午/午后）
    # ── 事件抓取中台 LLM 评分（Phase-2，2026-08-13） ──
    event_scoring_llm_enabled: bool = False  # 总开关（默认关闭灰度开启）
    event_scoring_candidate_threshold: int = 3  # 规则评分候选门槛（>=3 送 LLM）
    event_scoring_quick_batch_size: int = 20  # quick_think 批量粗筛每批条数
    event_scoring_cache_ttl: int = 86400  # 评分缓存 TTL（秒，24h）
    # ── GI 盘中纯增量更新（2026-08-14） ──
    gi_incremental_enabled: bool = False  # 总开关（默认关闭灰度开启）
    gi_max_llm_calls_per_day: int = 10  # 每日 quick_think 比较次数上限（达上限仅规则判断）
    gi_compare_epsilon: float = 0.1  # 代理分接近阈值（|Δ|<=ε 触发 LLM 决胜）
    gi_top_k: int = 3  # 每方向 Top-K 候选池大小
    gi_state_ttl: int = 86400  # gi_state:{date} Redis TTL（当日过期）
    # ── GI 准入过滤（2026-09-02，盘面/行情类事件不进 GI 候选） ──
    gi_admittance_enabled: bool = True  # GI 准入过滤总开关（只影响 GI，不涉事件传导）
    gi_admittance_llm_enabled: bool = True  # GI 外部催化 LLM 开关（关=保守 KEEP）
    gi_consistency_ratio: float = 1.5  # 主导方向阈值（bullish ≥ bearish × ratio）
    # EventBus 配置
    event_bus_max_retries: int = 3
    event_bus_deadletter_prefix: str = "dlq:"
    event_bus_consumer_group: str = "evening_chain"
    event_stream_max_len: int = 10000
    # ── EventBus PEL 恢复（spec §13.6）──
    # 消费进程在「读到消息」与 XACK 之间崩溃/重启时，消息会滞留在消费者组 PEL，
    # XREADGROUP(">") 不再投递它 → 静默丢事件。以下开关让消费循环定期认领超时
    # 空闲的 pending 消息重新处理。关闭即回到认领前的行为（零行为变化，可回滚）。
    event_bus_pel_reclaim_enabled: bool = True
    # 认领下限空闲时间（毫秒）：**15 分钟** > 最慢 handler 耗时，避免把仍在处理中的
    # 在途消息抢回来重复投递（重复执行会重跑 LLM、重发迭代邮件/播报，落库侧靠 upsert 兜底）。
    # 取值依据（2026-09-18 复核）：review_quick 的 handler 最多 3 次 run_review + 60/120s
    # 退避，最坏可逼近 5 分钟 → 取 5 分钟会重复执行，故上调到 15 分钟
    # （宁可晚恢复，不可重复执行；日批管道晚 15 分钟恢复无影响）。
    event_bus_pel_min_idle_ms: int = 900000
    # 单轮最多认领条数：与消费批量同量级，避免一次认领过多挤占主链路处理时隙
    event_bus_pel_reclaim_batch: int = 10
    # Feature Flag：quick snapshot 开关（false 时走旧 _run_evening_chain_task）
    quick_snapshot_enabled: bool = False

    # 隔离 QA：保留原始字符串，再由 qa_mode_enabled 做与 Node 一致的严格判断。
    # QA_RUN_ID 绑定单次隔离资源，避免误把任意日期任务写入 QA 库。
    qa_mode: str = ""
    qa_run_id: str = ""

    # 市场事件推送阈值（晨报生成后自动识别重大涨跌并推送）
    # 对称阈值：上涨 >= 阈值 或 下跌 <= -阈值 才视为"重磅"
    market_event_up_threshold: float = 1.5  # 指数涨幅 ≥ 1.5%
    market_event_down_threshold: float = -1.5  # 指数跌幅 ≤ -1.5%
    market_event_max_pushes: int = 2  # 每次晨报最多推送条数

    # 事件分析流水线（event_analysis_pipeline）整体超时（秒）。
    # 覆盖 Event Conduction → Global Importance 全链路，超时记录日志但不中断 broadcast。
    event_analysis_pipeline_timeout_seconds: int = 900
    # 事件传导批量的同时并发上限（单事件内部还要串行 5 个 LLM 调用）。
    # 2026-11-30 事故：不设上限时收盘全量 100+ 事件同一秒打数百个请求到上游
    # relay，触发 503 "No available channel"，整批事件永久丢弃。
    event_conduction_max_parallel: int = 6

    # 现象发现：同向指数异动与市场广度。
    # broad_rally / broad_decline 基础条件：至少 N 个核心指数同向超过 change_pct，且广度比例达标。
    phenomenon_broad_index_count: int = 4
    phenomenon_broad_index_change_pct: float = 0.8
    # 备选：全部核心指数大幅同向异动。
    phenomenon_broad_all_index_change_pct: float = 1.5
    # 上涨（下跌）家数与总家数之比的最小值。
    phenomenon_broad_breadth_ratio: float = 0.55

    # 现象发现：指数平、个股强（广度普涨）的补充判据。
    # 2026-12-02 实测：上涨 67%、涨停 85、跌停 0，但核心指数未达 +0.8%，
    # broad_rally 全不命中 → 被判「无现象」。允许广度足够强时也认普涨。
    phenomenon_breadth_rally_min_ratio: float = 0.65
    phenomenon_breadth_rally_min_limit_up: int = 60
    phenomenon_breadth_rally_max_limit_down: int = 10

    # 现象发现：同向异动的辅助确认条件。
    # 涨跌停家数差（用于 broad_rally / broad_decline 的辅助确认）。
    phenomenon_broad_limit_count_gap: int = 20
    # 成交额变化百分比（用于 broad_rally / broad_decline 的辅助确认）。
    phenomenon_broad_turnover_change_pct: float = 10.0

    # 现象发现：风格分化阈值。
    # CSI300 与 CSI1000 反向涨跌幅阈值（方向相反且绝对值均超过此值）。
    phenomenon_style_divergence_change_pct: float = 0.5
    # CSI300 与 CSI1000 的涨跌幅差值阈值（同向不同幅的幅度分化）。
    # 2026-11-09 新增：11-05 实测沪深300 +0.29% vs 国证2000 +2.40%（差 2.11pp）
    # 属极端风格分化，但旧判据只认「一正一负」，漏检后掉进 sentiment_extreme 兜底桶。
    phenomenon_style_divergence_spread_pct: float = 2.0

    # 现象发现：板块集中异动阈值。
    # 板块相对大盘中位数的绝对异动阈值。
    phenomenon_sector_abs_change_pct: float = 3.0
    # 板块集中时市场广度需在此区间内（中性）。
    phenomenon_sector_neutral_breadth_min_ratio: float = 0.40
    phenomenon_sector_neutral_breadth_max_ratio: float = 0.60

    # 现象发现：情绪极端阈值。
    # 涨停家数门槛。
    phenomenon_sentiment_limit_up_count: int = 50
    # 跌停家数门槛。
    phenomenon_sentiment_limit_down_count: int = 30
    # 炸板家数与涨停家数的最小比例。
    phenomenon_sentiment_broken_ratio: float = 0.35
    # 最高连板门槛（情绪确认条件）。
    phenomenon_sentiment_highest_board: int = 5

    # 现象发现：规则评分与严重度。
    # 规则进入 detected 的最小评分。
    phenomenon_min_match_score: int = 2
    # 罕见度闸门：当日幅度须落在近 3 年的该分位以上，规则才允许成为 primary。
    # 0.90 = 前 10%。实测：闸门把"至少一条成立"的交易日从 77.4% 降到 23.1%，
    # 逐年 10%~44%，且 5 个历史标注用例的目标分位全在 0.986 以上（不误杀）。
    phenomenon_rarity_min_percentile: float = 0.90
    # severity=high 的最小评分。
    phenomenon_high_severity_score: int = 3

    # ── S13/F1 行情现象定义（2026-12-05）──
    # 权重贡献用「指数 − 等权」差值代理（方案 A），不引市值权重。
    # 基准优先沪深300（权重效应最敏感），缺失时退回上证指数。
    market_move_benchmark: str = "000300.SH"
    market_move_fallback_benchmark: str = "000001.SH"
    # 指数与等权的差额达到此值（pp）才认为权重在主导。
    market_move_weight_gap_pct: float = 0.8
    # 全市场同向的广度门槛：上涨占比 ≥ 此值 = 普涨，≤ 对应值 = 普跌。
    market_move_broad_advance_ratio_up: float = 0.70
    market_move_broad_advance_ratio_down: float = 0.30
    # 板块轮动：指数与等权都接近平、广度中性、板块首尾离散度达此值（pp）。
    market_move_rotation_index_abs_pct: float = 0.6
    market_move_rotation_eqw_abs_pct: float = 1.0
    market_move_rotation_sector_dispersion_pct: float = 3.0

    # 异常检测（与现象分类解耦的前置判断，2026-11-09 新增）。
    # 目的：把「今天没事」和「今天动了但形态不认识」分开，避免后者被误判成前者。
    # 任一核心指数涨跌幅绝对值超过此值 → price 异常。
    anomaly_price_abs_pct: float = 1.5
    # 成交额变化绝对值超过此值 → volume 异常。
    anomaly_volume_change_pct: float = 30.0
    # 涨停家数超过此值 → breadth 异常。
    anomaly_breadth_limit_up: float = 50.0
    # 跌停家数超过此值 → breadth 异常。
    anomaly_breadth_limit_down: float = 30.0
    # 大盘与中小盘涨跌幅差值超过此值 → sector_rotation 异常。
    # 与 phenomenon_style_divergence_spread_pct 保持同值时，两处口径一致。
    anomaly_style_spread_pct: float = 2.0
    # 异动闸门接入 review 短路判断：默认 False 保持「无现象即短路」（零回归）。
    # 开启后 no_phenomenon 前先 assess_anomaly 三态判定：
    # no_anomaly 才短路；unclassified_anomaly 继续归因并标注「未分类异动」。
    review_anomaly_gate_enabled: bool = False

    # 短线情绪温度：冰点阈值与连冰升级天数。
    sentiment_ice_threshold: int = 20
    sentiment_ice_consecutive_days: int = 2
    # 短线情绪温度：归档目录（沿用 docs/agent-outputs 惯例）。
    sentiment_output_dir: str = "docs/agent-outputs/sentiment"

    # 节奏分支验证归档目录（沿用 docs/agent-outputs 惯例）。
    rhythm_output_dir: str = "docs/agent-outputs/rhythm"

    # 市场体温归档目录（spec §5.4.2）：文件名为 `{date}-{scope}.json`，scope 进文件名，
    # 午间与尾盘两套口径不得混入同一序列。与盘中快照目录是两套，不要混用。
    thermal_output_dir: str = "docs/agent-outputs/thermal"

    # 节奏卡「沿用前阶段」的时效窗口（交易日）：前卡基准日距今超过该值则不再沿用，
    # 防止一张错卡沿链无限传播（2026-11-03 D2）。
    rhythm_prev_phase_max_gap_days: int = 3

    # 盘中修正阈值（职责重定义 spec §4.3 / §11.2）：midday 只降不升，阈值参数化。
    # version 随每张卡落库（phase_evidence.intraday_factors.threshold_version），
    # 换阈值前后可分桶回测——版本号不变而改数值会让历史样本不可区分。
    rhythm_intraday_thresholds_version: str = "v1-20261104"
    rhythm_intraday_drop_pct: float = -1.0  # 规则 B 上证当日跌幅阈值
    rhythm_intraday_breadth_ratio: float = 0.35  # 规则 B 实时上涨占比阈值
    # 规则 B1（2026-11-13 拆分）：宽度**单独**达标即降档，不要求指数跌幅同步达标。
    # 背景：11-12 指数只跌 0.67%，但上涨占比 16%、炸板率 54.76%、涨停 86→38 ——
    # 典型的「指数抗跌、个股普跌」。原判据要求「宽度 ≤35% 且 跌幅 ≤-1%」两条件同时
    # 成立，这种日子一条都不触发，仓位停在默认半仓。
    rhythm_intraday_breadth_ratio_strict: float = 0.25
    rhythm_intraday_mainline_pct: float = -2.5  # 规则 C 主线板块当日跌幅阈值

    # 反转试探通道（2026-11-30 spec §4.2 / §4.4）。阈值来自 11-27 / 11-30 真实样本
    # 反推，不是经验值：11-27 成交额倍数 1.34、11-30 为 1.48，设 1.5 两个样本全漏。
    # 版本号随每张卡落库（reversal_confirm.threshold_version / policy_catalyst），
    # 供后续按版本分桶回测。
    rhythm_reversal_amount_ratio: float = 1.3  # R2 放量倍数下限
    rhythm_reversal_breadth_ratio: float = 0.75  # R3 上涨占比下限
    rhythm_reversal_threshold_version: str = "rv1-20261130"
    # 强度线：不靠政策也能证明资金持续进场时的 2 档判据（spec §5.1.1）
    rhythm_reversal_strong_amount_ratio: float = 1.8
    rhythm_reversal_strong_day_pct: float = 3.0
    rhythm_reversal_strong_breadth: float = 0.9

    # 预测置信钳制（A3：LLM 不产数值，阈值/置信度/钳制全部确定性计算）
    # env: PREDICTION_CONF_CAP_SHORT；short 桶恒启用（high=不钳制）
    prediction_conf_cap_short: str = "high"
    # env: PREDICTION_CONF_CAP_MID；仅当值 != "high" 时才启用 mid 桶
    prediction_conf_cap_mid: str = "high"

    # ===== 研究内核 P0：review.py 增强（竞争假设 + 反证 + 单写者）=====
    # 默认 False 走旧链路；灰度切 True 后，review 在 LLM 归因后追加
    # debate_gate（主动找反证）+ judgment_writer（单写者裁决）。
    review_v4_enhancement: bool = False

    # ===== A2：review 按需搜索（单次生成 → 研究循环 + 证据账本）=====
    # 默认 False 走旧链路（单次 ainvoke 生成完整 MarketTraceResult，零回归）；
    # 灰度切 True 后，review 先跑多轮 ReAct 研究循环（advisor 搜索工具，预算内
    # 按需检索，结果 append-only 进 evidence_ledger），再由「汇总裁决」用研究小结
    # + 账本产出完整 MarketTraceResult（schema 不变，复用同一套确定性校验）。
    # 北极星 §1.1/§3.1：分析过程中发现缺口 → 搜索 → 继续分析或矫正思路。
    review_on_demand_search: bool = False
    # 研究影子模式（P0-RK-06）：只跑研究循环 + 落账本/日志，输出仍走基础单次链。
    # 用于生产观察检索质量与 token，不改变用户可见结论。A2 完整开关优先于本开关。
    review_research_shadow: bool = False
    # 影子完整 candidate 报告（P1-6a）：在 review_research_shadow 基础上，用影子
    # 研究 memo + 账本再合成一份完整 MarketTraceResult（candidate），写入 RunArchive
    # 供双栏评测；baseline 用户报告逐字节不变。必须同时 review_research_shadow=true。
    review_shadow_full_report: bool = False
    # 全链路影子（Step 3）：影子 candidate 再跑「反证 → 回改 → 协作 → 单写 → 投影」，
    # 用显式 shadow plan + 独立 TokenMeter；baseline 仍用全局 plan（默认全 off），
    # 用户报告逐字节不变。仅 review_shadow_full_report=true 时生效。
    review_shadow_full_chain: bool = False
    # 充分性门 + 定向补证（P0-RK-04）：默认 False，A2 先影子/灰度观察后再开。
    review_sufficiency_gate_enabled: bool = False
    # review 研究阶段是否注入前一交易日 FACT 账本（L3）；默认关。
    review_facts_context_enabled: bool = False

    # ===== C7/C9：长期事实账本（FACT）=====
    # 默认 False：review run 结束不落长期账本，主链路与改造前逐字节一致（零回归）。
    # 开启后把 A2 evidence_ledger 的每条证据追加到 docs/agent-outputs/facts/YYYY-MM-DD.jsonl。
    review_fact_ledger_enabled: bool = False
    # quality 确定性派生阈值（小时）：captured_at 距 as_of <= fresh → 新鲜；
    # fresh < age <= stale → 轻微过期；> stale → 过期。仅影响质量标签，不参与研判。
    fact_quality_fresh_hours: int = 24
    fact_quality_stale_hours: int = 72

    # ===== A1：review 局部回改（反证 → 回改 → 裁决）=====
    # 默认 False：流程与 A2 后完全一致（debate_gate → [协作] → judgment_writer）。
    # 开启后，debate_gate 发现反证时先做「局部回改」：定位受影响的候选 → 只改它
    # （陈述/状态/选链/置信）→ 重跑确定性校验 → 再交给单写者裁决；改口前后与触发
    # 证据落 RevisionEvent 留痕（北极星 §1.2 想着想着回头改 / §3.2 局部回改）。
    review_local_revision: bool = False
    # run 级回改预算（单假设 ≤2 次由 research.controller.revision 管）
    review_local_revision_max_per_run: int = 4

    # ===== 北极星 §3.8：token 记账与预算 =====
    # 0 = 只记账不设限（先观测真实分布）；>0 时按 1.2 倍硬上限，超限结构化降级。
    # 取不到用量时记 unknown（不虚报 0）——这是 P12 踩过的坑。
    review_token_budget: int = 0
    # 影子链独立预算（研究 meter ``review_shadow`` + 完整候选 meter
    # ``review_shadow_full_report`` 共用）。为什么必须独立：``REVIEW_TOKEN_BUDGET``
    # 只约束 baseline 的 ``review_generate``/``review_enhance``；影子链若硬编码
    # budget=0，双链同跑时总成本 = baseline + 2×影子且完全不可控（2026-11-30
    # 实测影子研究单 run ≈12 万 token）。0 = 只记账（观察期默认）；>0 时每个影子
    # meter 各自按 1.2 倍硬上限降级（研究阶段保留已得证据收尾，候选合成标 invalid）。
    review_shadow_token_budget: int = 0
    # 研究循环轮次上限（review）：3 次搜索 + 2 轮批量读全文（每轮最多 3 条）+ 1 轮写小结
    # = 6。每轮 ≈ 4 万 input token（2026-11-30 实测 3 轮 ≈ 12 万），调大直接线性增加成本；
    # 4 轮（3 搜索 + 1 小结）没有给读全文留空间，会把资料读到一半就被强制收尾。
    review_research_max_rounds: int = 6

    # ===== 研究内核 P2：prediction 改造为「预见 agent」（长远眼光分析）=====
    # 默认 False 走旧链路（单次 LLM 推理、禁止工具、影响持续性推演）；灰度切 True 后，
    # run_predict 改为多轮 ReAct + 自由选工具（按需搜索历史溯源/政策/新闻/产业数据），
    # 定位从"影响持续性推演"拓宽为"长远眼光分析"（趋势 vs 暂时 / 回归 / 观望 / 三情景）。
    # 复用 PredictionResult 结构（horizons/phase/evolution_narrative/risks/metric_projection/
    # conditions），不新增固定字段；旧单次推理路径保留（flag false 零回归）。
    prediction_foresight_enabled: bool = False
    # A3 跨期溯源：预见 agent 的 read_historical_market_traces 默认读多少个交易日的
    # 大盘溯源摘要（北极星 §2.5「过去 N 天溯源序列」）。N 只参数化窗口，
    # 「趋势 vs 暂时 / 回归 / 观望」由 LLM 判断（不新增固定字段）。
    # env: REGIME_PERSPECTIVE_WINDOW
    regime_perspective_window: int = 5
    # D15：预见 agent 搜索触发量级门槛（spec 2026-11-29-d15-foresight-search-gate-spec.md）。
    # 默认 False：保持现状——foresight 开启后无条件 ReAct 搜索（零回归）。
    # 置 True 后：仅当 snapshot.phenomenon_discovery.primary.severity ≥ 阈值才走 ReAct，
    # 普通行情降级为单次推理（不注入工具，省 token；输入与判断语义不变）。
    foresight_search_gate_enabled: bool = False
    # 触发搜索的最低现象严重度（low < medium < high）。默认 high（重大事件才搜）；
    # 调成 medium 即中等及以上现象也搜索。
    foresight_search_gate_min_severity: Literal["low", "medium", "high"] = "high"

    # ===== 研究内核 P2：event.py 增强（传导链反证 + 单写者裁决，C → C+）=====
    # 默认 False 走旧链路（5 步模块化，无反证/单写者）；灰度切 True 后，
    # event 在 Call2 传导链之后追加"传导链反证"（debate_gate 适配传导链，
    # 非 review 的候选）+ "单写者裁决"（汇总 5 步 + 反证，单写最终 investment）。
    # 注意：event 是秒级对话入口，加两步显著增加延迟——上线前必须做延迟评估，
    # 若不可接受需只对"重大事件"（impact_score 高）增强（当前未实现分档）。
    event_v4_enhancement: bool = False

    # ===== 研究内核 P3：协作分档位（feature flag + 冲突阈值）=====
    # 默认 False：review 协作层关掉即回档位 1（单人 + 反证），零回归。
    # 开启后，debate_gate 之后按「冲突程度 + 影响度」确定性升档：
    #   conflict_score >= 阈值 → 档位 2（spawn 1-2 并行 analyst 独立判断 → 单写收敛）；
    #   impact=high + confidence=high → 档位 3（红队挑战）。
    review_collaboration_enabled: bool = False
    # 竞争假设接近度阈值：conflict_score ∈ [0,1]，1.0 = 主假设与竞争假设并列
    # （同为 supported）。默认 1.0 保守——只有真正并列才升档 2（北极星：默认低档）。
    review_collaboration_conflict_threshold: float = 1.0

    # ===== C13 投影层独立（source/view 分离）=====
    # 默认 False：review 长文仍走 judgment_writer 兼容入口（零回归）。
    # 开启后 review 通过 projection 注册中心取 long_form 投影器；阶段 1 行为应与关闭时逐字节一致。
    projection_layer_enabled: bool = False

    # ===== A4：方法学习闭环（error_tags/轴 聚合 → draft 候选 → 离线 A/B）=====
    # 默认 False：iterate 回放评分流程与改造前完全一致（零回归）。
    # 开启后，在 iterate 后置环节按「方向轴 + 周窗口」聚合错误，某轴累计达阈值
    # 才生成 draft 方法候选（避免单条错误打补丁），再离线回放固定案例集做配对 A/B。
    # 北极星 §3.5/§4：方法改进必须离线 A/B 达标 + 人工复核才发布，代码不写生产方法卡。
    method_learning_enabled: bool = False
    # 聚合窗口（天）：只统计最近 N 天的实验记录（含当天）。
    method_learning_window_days: int = 7
    # 触发阈值：同一方法的同一方向轴累计命中 >= N 次才生成候选（默认 3）。
    method_learning_min_axis_hits: int = 3
    # 离线 A/B 的固定案例集（手工钉死）：配对 A/B 必须同一批冻结样本，
    # 因此不随日期漂移；为空则 fail-closed（不跑回放、不出 ab_passed）。
    method_learning_ab_case_ids: list[str] = Field(default_factory=list)
    # 方法卡注入通道：把方法卡渲染成 prompt 小节交给 agent（默认关，零回归）。
    # 回放时由 REPLAY_METHOD_CARD_INJECT / REPLAY_METHOD_CARD_PATH 强制开启，
    # 生产默认关闭——注入是「让方法卡真的影响输出」的前提，A/B 两臂都在注入态下比较。
    method_card_injection_enabled: bool = False
    # 方法学习闭环的独立周 job（默认周日晚 18:00：聚合刚结束的一周）。
    # flag 关闭时不注册该 job，调度表与改造前一致。
    iterate_method_learning_cron: str = "0 18 * * 0"
    # AI 诊断（每聚簇最多 3 个案例的 LLM 诊断）：只作人工复核参考，产物强制标注
    # 「AI 猜测，待人工核实」。默认开（用户 2026-11-29 决策），关掉即纯确定性聚合
    # （省成本 / 模型异常时的 kill switch）。
    method_learning_diagnosis_enabled: bool = True

    # ===== B6：方法卡硬约束真正驱动分析（结构化声明 = Config 层）=====
    # 总开关默认 False：节点行为与改造前完全一致（零回归）。
    # 开启后 stop_check（阶段 2）与 debate_gate / validate（阶段 3）按方法卡的
    # evidence_requirements / falsification_conditions / stop_conditions 追加
    # 确定性声明检查；写死规则保留为兜底。临场搜索/回改不在此开关管辖内（永不框死）。
    method_card_drive_enabled: bool = False
    # evidence_sufficiency 的最小证据来源数：confirmed 但去重后的支持来源数
    # 低于该值 → 声明检查判定「证据不足」，应降级 hypothesis/insufficient。
    method_card_evidence_sufficiency_min_sources: int = 2

    model_config = {
        "env_file": f".env.{os.getenv('APP_ENV', 'development')}",
        "env_file_encoding": "utf-8",
        "extra": "ignore",
    }

    @field_validator("log_level", mode="before")
    @classmethod
    def validate_log_level_uppercase(cls, v: object) -> str:
        """强制 log_level 为大写，防御 LOG_LEVEL=info 等环境变量小写覆盖。"""
        if isinstance(v, str):
            return v.upper()
        return str(v)

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, v: object) -> object:
        """支持逗号分隔和 JSON 数组两种环境变量格式。

        NoDecode 阻止 pydantic-settings 预先 JSON 解析，原始字符串传入此
        before-validator。此处先尝试 JSON 解析（处理 ["a","b"] 格式），
        失败则按逗号分割（处理 http://a,http://b 格式）。
        """
        return _parse_string_list(v)

    @field_validator("holidays_extra", mode="before")
    @classmethod
    def _parse_holidays_extra(cls, v: object) -> object:
        """HOLIDAYS_EXTRA 解析：复用 cors_origins 的逗号分隔/JSON 数组模式。

        补充节假日表（YYYY-MM-DD 列表）：HOLIDAYS_EXTRA=2027-01-01,2027-10-01
        或 HOLIDAYS_EXTRA=["2027-01-01","2027-10-01"]。
        """
        return _parse_string_list(v)

    @property
    def qa_mode_enabled(self) -> bool:
        """仅接受与 Node 一致的精确 ``QA_MODE=true``。"""
        return self.qa_mode == "true"

    def get_tavily_key(self) -> str:
        """从 API 池中随机选取一个可用的 Tavily Key。

        优先读取 TAVILY_API_KEYS（逗号分隔的多 key 池），
        若未配置则降级到 TAVILY_API_KEY 单 key。
        """
        pool_raw = self.tavily_api_keys.strip()
        if pool_raw:
            keys = [k.strip() for k in pool_raw.split(",") if k.strip()]
            if keys:
                return random.choice(keys)
        return self.tavily_api_key

    def get_tavily_keys(self) -> list[str]:
        pool = [k.strip() for k in (self.tavily_api_keys or "").split(",") if k.strip()]
        if pool:
            return pool
        return [k for k in [self.tavily_api_key.strip()] if k]

    def get_doubao_keys(self) -> list[str]:
        pool = [k.strip() for k in (self.doubao_api_keys or "").split(",") if k.strip()]
        if pool:
            return pool
        return [k for k in [self.doubao_api_key.strip()] if k]

    def get_anysearch_keys(self) -> list[str]:
        pool = [k.strip() for k in (self.anysearch_api_keys or "").split(",") if k.strip()]
        if pool:
            return pool
        return [k for k in [self.anysearch_api_key.strip()] if k]


settings = Settings()
