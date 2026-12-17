"""数据回放层 —— 让待迭代 agent 在子进程内只能看到 T 时刻及之前的信息。

机制：环境变量 REPLAY_CASE_ID / REPLAY_AGENT 开启回放模式；apply_replay_patches
按 adapter.data_deps 逻辑名替换数据获取函数（monkeypatch），并把所有写副作用
（DB/Redis/归档）替换为 no-op。不改待迭代 agent 的 run() 逻辑，进程退出即清理。
"""

import json
from collections.abc import Awaitable, Callable

import structlog

# 回放开关是运行时状态，实体在 common（横切）：本层与 tools/agents 都得判断它，
# 放在 iterate 会让各层反向依赖层6。此处 re-export 保持既有调用与 patch 目标不变。
# 冗余别名（X as X）是显式 re-export 的写法：否则 lint 会把它当成未使用导入删掉
# （tests/unit/test_iterate_replay.py 仍从本模块导入 is_replay_mode）。
from aistock_agent.common.replay_mode import (
    get_replay_agent_id as get_replay_agent_id,
)
from aistock_agent.common.replay_mode import (
    get_replay_case_id,
)
from aistock_agent.common.replay_mode import (
    is_replay_mode as is_replay_mode,
)
from aistock_agent.iterate.adapters import IterableAgentAdapter
from aistock_agent.iterate.case_builder import load_case

logger = structlog.get_logger()

# 逻辑名 → 可 patch 的模块路径（框架级工具映射，非 agent 特判）。
# 注意：这是"模块属性"patch，只对 agent 代码直接调用的模块级函数生效。
# review/event 的工具经 registry 持有的 BaseTool 调用（原始函数在 import 时被捕获），
# 模块属性 patch 拦截不到，真正的隔离在服务层（见 _SERVICE_ISOLATION_TARGETS）：
# - review 的隔离由 market 绑定 patch（build_market_trace_snapshot）承担；
# - news/global 目标对 review 是惰性的——review.py 从不直接调用
#   get_cls_news / get_global_markets，保留仅为兼容直接调用路径；
# - "search"：tavily_finance_search 直接调用时读切片语料（受限"可搜索"语料）。
_REPLAY_PATCH_TARGETS: dict[str, str] = {
    "news": "aistock_agent.tools.news_tools.get_cls_news",
    "market": "aistock_agent.agents.workers.review.build_market_trace_snapshot",
    # 源模块双绑定（B11）：review 函数体内 from-import 从源模块重新绑定原函数，
    # 模块属性 patch 拦不到（与 apply_replay_patches 内双绑定代码呼应）。
    "market_source": (
        "aistock_agent.domain.attribution.market_trace_snapshot.build_market_trace_snapshot"
    ),
    "global": "aistock_agent.tools.market_tools.get_global_markets",
    "search": "aistock_agent.tools.search_tools.tavily_finance_search",
}

# 服务层隔离（C1 根因修复）：event 工具经 registry 持有的 BaseTool 调用，
# 模块属性 patch 无法拦截其捕获的原始函数；但所有 event 工具的真实网络调用
# 最终汇入服务层——NodeApiClient.get/get_list/post（data_client.py）与
# TavilyService.search（tavily.py）。按类方法替换（实例调用同样命中，本代码库
# 已用 NodeApiClient.save_analysis_report 验证）。值 = 替换实现 kind：
# - "node_read"：get/get_list 通用回放读——path 命中 news/telegraph/search 返回
#   切片 cls_telegraph；命中 /internal/analysis-reports/ 返回报告切片；其余 None（隔离）；
# - "node_noop"：post 写操作 no-op（返回 None，回放只读——None 让调用方走
#   优雅降级路径，避免被误判为"写成功"）；
# - "industry_chain"：get_industry_chain 返回 degraded 状态（IndustryChainReadResult
#   status=upstream_failed，event.py _INDUSTRY_GRAPH_DEGRADED_STATUSES 含该值），
#   绝不触网，防止实时 IndustryKG 数据注入回放（B4 修复）；
# - "report_read"：get_analysis_report_quiet / get_review_analysis_report /
#   get_hot_burst_data 报告/行情类读隔离（B4 修复，原实现直接 httpx 触网）。
#   降级值按目标方法契约区分（I-1 修复，不能统一返回 None）：
#   get_analysis_report_quiet 是纯 dict/None 契约 → 返回 None（"无数据"）；
#   get_review_analysis_report / get_hot_burst_data 是结构化结果契约
#   （ReviewReportReadResult / HotBurstReadResult），调用方直接解引用
#   .status（trace_loader.py:49 / hot_burst.py:136）→ 返回 ("unavailable")
#   降级值，与真实实现失败路径语义一致；
# - "analysis_report_read"：get_analysis_report 按 report_type + report_date 读
#   window_before.morning_report / brief_evening；未命中返回 None（隔离）。
# - "intraday_sectors_read"：get_intraday_sectors 直接 _get_dict → _request（绕过
#   get），必须显式替换为切片读取；字段缺失返回 None，绝不触网。
# - "tavily_search"：TavilyService.search 是同步静态方法（tavily_finance_search
#   直接 `result = TavilyService.search(...)` 无 await），必须同步替换，
#   返回切片语料（受限"可搜索"语料），不发网络请求。
_SERVICE_ISOLATION_TARGETS: dict[str, str] = {
    "aistock_agent.tools.data.data_client.NodeApiClient.get": "node_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_list": "node_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.post": "node_noop",
    # 直接 httpx 的读方法（B4 修复）：报告/行情类读返回 None（隔离），行业图谱返回 degraded
    "aistock_agent.tools.data.data_client.NodeApiClient.get_industry_chain": "industry_chain",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_industry_graph_full": "industry_graph",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_analysis_report_quiet": "report_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_review_analysis_report": "report_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_hot_burst_data": "report_read",
    # §5.9 回放就绪波次 1：共享报告/板块切片读取（按参数命中，未命中 None）。
    "aistock_agent.tools.data.data_client.NodeApiClient.get_analysis_report": "analysis_report_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_intraday_sectors": "intraday_sectors_read",
    # 财联社全量电报（P26 V4 市场溯源预取新闻底稿）：直接 _get_dict → _request（不经
    # self.get），必须登记隔离；回放返回 None → 调用方记录缺失、绝不编造新闻。
    "aistock_agent.tools.data.data_client.NodeApiClient.get_news_telegraph": "node_read",
    # 指定交易日收盘快照（G1 证据日同源）：直接 _get_dict → _request（为支持超时参数，
    # 不再经 self.get），必须登记隔离；回放返回 None → 调用方走降级。
    "aistock_agent.tools.data.data_client.NodeApiClient.get_close_snapshot": "node_read",
    # 节奏大师（rhythm_master）方法：直接调私有 _request/_post_request（不在
    # 任何替换清单），必须登记隔离，否则回放会触达真实 Node 后端。读方法
    # node_read 返回 None、写方法 node_noop 返回 None，调用方 isinstance 判否
    # 各自走失败降级（P1 新增）
    "aistock_agent.tools.data.data_client.NodeApiClient.get_calendar_events": "node_read",
    # 经济日历预告（2026-12-17 接入节奏卡破局条件）：直接 _request（不经 self.get），
    # 必须登记隔离；回放返回 None → rhythm_master 保持破局条件原样（不编造宏观事件），
    # 绝不触网。
    "aistock_agent.tools.data.data_client.NodeApiClient.get_economic_calendar": "node_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.post_calendar_event": "node_noop",
    # Event Entity 物化（P0.5，2026-09-15）：post_event_entity 直接调私有
    # _post_request（不在任何替换清单），写方法 node_noop 返回 None 走调用方降级；
    # get_event_entities 经 self.get 间接隔离（已在豁免名单登记）
    "aistock_agent.tools.data.data_client.NodeApiClient.post_event_entity": "node_noop",
    # 依据增强（Task 3.1，2026-09-17）：get_attribution_chain 直接 httpx（路径带 /api
    # 前缀 + 裸体响应，不经 self.get），必须登记隔离；回放返回 None → 调用方
    # （prediction_service._build_event_input）视为无链，省略注入键（回放态另有
    # replay_context 守卫不调用该方法，此为双保险）
    "aistock_agent.tools.data.data_client.NodeApiClient.get_attribution_chain": "node_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_rhythm_report": "node_read",
    "aistock_agent.tools.data.data_client.NodeApiClient.get_fear_greed": "node_read",
    # V1-M1 宏观预期 PIT 台账（2026-12-09）：直接 _get_dict → _request（不经 self.get），
    # 必须登记隔离；回放返回 None → Q3 记 pit_unavailable 缺口，绝不触网。
    "aistock_agent.tools.data.data_client.NodeApiClient.get_macro_expectation_pit": "node_read",
    # 写方法（B4 修复）：全部 no-op，返回 None 走调用方既有降级
    "aistock_agent.tools.data.data_client.NodeApiClient.put": "node_noop",
    "aistock_agent.tools.data.data_client.NodeApiClient.delete": "node_noop",
    "aistock_agent.tools.data.data_client.NodeApiClient.patch": "node_noop",
    "aistock_agent.tools.data.tavily.TavilyService.search": "tavily_search",
}

# 显式豁免名单（I-3 清单封闭测试用）：NodeApiClient 中"经已登记方法间接调用、
# 无独立网络入口"的公共方法。回放隔离在已登记方法处生效——post/put/delete/
# get/get_list 被替换为 no-op/degraded 后，这些间接调用方拿到降级返回值自行
# 优雅降级（如 save_prediction 拿 post 的 None、cleanup_expired_reports 拿
# delete 的 None），无需逐个登记。
# 硬约束：新增"直接 httpx 触网"的方法必须登记进 _SERVICE_ISOLATION_TARGETS，
# 禁止以"间接隔离"为由加入本名单（否则回放会触达真实网络）。
_ISOLATION_EXEMPT_METHODS: frozenset[str] = frozenset(
    {
        # 经 post 间接隔离（post → node_noop 返回 None）
        "NodeApiClient.semantic_search_industries",
        "NodeApiClient.save_prediction",
        # 经 get 间接隔离（get → node_read 返回 None）
        "NodeApiClient.get_quick_snapshot",
        "NodeApiClient.get_last_close_snapshot",
        # 经 get 间接隔离（get → node_read 返回 None）：get_user_profile 内部
        # `await self.get(f"/internal/user-profile/{user_id}")`（data_client.py:745），
        # 无独立网络入口；回放时 get 返回 None → `not isinstance(data, dict)` 走
        # 失败降级返回 None，不触达真实 Node 后端（PR #71 新增，I-3 清单封闭测试
        # 强制登记）
        "NodeApiClient.get_user_profile",
        # 经 get 间接隔离（get → node_read 返回 None）：get_event_entities 内部
        # `await self.get(f"/internal/event-entities?...")`（data_client.py），无
        # 独立网络入口；回放时 get 返回 None → `not isinstance(result, dict)` 走
        # 失败降级返回 None，不触达真实 Node 后端（Event Entity P0.5 新增登记）
        "NodeApiClient.get_event_entities",
        # 经 get 间接隔离（get → node_read 返回 None）：list_insights 内部
        # `await self.get(f"/internal/insight/events/{event_id}?openid={openid}")`
        # （data_client.py:682），无独立网络入口；回放时 get 返回 None → 方法原样
        # 返回 None，不触达真实 Node 后端（自选股洞察阶段 2.1 新增，I-3 清单封闭
        # 测试强制登记）
        "NodeApiClient.get_insight",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）：list_all_predictions
        # 内部循环调 list_pending_predictions + list_verified_predictions（均已在
        # 本豁免名单），无独立网络入口（D3 档位级扫描 2026-09-03；P0.5 批次补齐登记）
        "NodeApiClient.list_all_predictions",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）
        "NodeApiClient.list_analysis_reports",
        "NodeApiClient.list_pending_predictions",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）：list_insights 内部
        # `await self.get_list(f"/internal/insight/events?openid=...")`（data_client.py:670），
        # 无独立网络入口；回放时 get_list 返回 None → `or []` 兜底返回空列表
        # （自选股洞察阶段 2.1 新增，I-3 清单封闭测试强制登记）
        "NodeApiClient.list_insights",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）：list_stock_traces 内部
        # `await self.get_list(f"/internal/stock-trace/events?openid=...")`
        # （data_client.py:705），无独立网络入口；回放时 get_list 返回 None →
        # `or []` 兜底返回空列表（阶段 2.2 自选股异动溯源新增，I-3 清单封闭测试强制登记）
        "NodeApiClient.list_stock_traces",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）：list_verified_predictions
        # 内部 `await self.get_list(f"/internal/predictions?status=verified&limit={limit}")`
        # （data_client.py:494），无独立网络入口；回放时 `or []` 兜底返回空列表（P0 统计出口）
        "NodeApiClient.list_verified_predictions",
        # 经 get_list 间接隔离（get_list → node_read 返回 None）：
        # get_user_profile_inferences 内部 `await self.get_list(
        # "/internal/user-profile-inferences/{user_id}")`（data_client.py），无独立
        # 网络入口；回放时 get_list 返回 None → 方法返回 None → 上层
        # qa_router._build_inference_context 收到 None 返回 ""（prompt 字节不变）
        # （用户画像自动挖掘一期新增，I-3 清单封闭测试强制登记）
        "NodeApiClient.get_user_profile_inferences",
        # 经 get 间接隔离（get → node_read 返回 None）：get_index_kline 内部
        # `await self.get(f"/internal/index/{code}/kline?days={days}")`（data_client.py:496），
        # 无独立网络入口；回放时 get 返回 None → `not isinstance(result, dict)` 走
        # 失败降级返回 None，不触达真实 Node 后端（P0 预测 v2 新增）
        "NodeApiClient.get_index_kline",
        # 经 get 间接隔离（get → node_read 返回 None）：get_stock_kline 内部
        # `await self.get(f"/internal/quote/{code}/kline?...")`（data_client.py:575），
        # 无独立网络入口；回放时 get 返回 None → `not isinstance(result, dict)`
        # 返回 None（Spec B 个股验证新增，I-3 清单封闭测试强制登记）
        "NodeApiClient.get_stock_kline",
        # 经 get 间接隔离（get → node_read 返回 None）：get_quote 内部
        # `await self.get(...)`，无独立网络入口；回放时 get 返回 None → 各自失败
        # 降级返回 None（阶段 2 新增，I-3 清单封闭测试强制登记）
        "NodeApiClient.get_quote",
        "NodeApiClient.get_stock_flow",
        # 经 get 间接隔离（get → node_read 返回 None）：M2 板块验证 ths 方法，
        # 内部 `await self.get(...)` 无独立网络入口；回放时 get 返回 None →
        # 各自 `not isinstance(result, dict)` 失败降级返回 None（T5 新增）
        "NodeApiClient.get_ths_index_map",
        "NodeApiClient.resolve_ths_name",
        "NodeApiClient.get_ths_daily_range",
        # PR-A/T5：list_predictions 与 list_pending_predictions 同型——内部
        # `await self.get_list(f"/internal/predictions?source_id={source_id}")`
        # （data_client.py:493），无独立网络入口；回放时 get_list 返回 None，
        # `or []` 兜底返回空列表（fail-closed，绝不触达真实 Node 后端）
        "NodeApiClient.list_predictions",
        # 终审 #3（fail-closed）：list_predictions_strict 与 list_predictions 同型——内部
        # `await self.get_list(f"/internal/predictions?source_id={source_id}")`，无独立
        # httpx 网络入口；回放时 get_list（node_read）返回 None → strict 抛 RuntimeError
        # 走调用方失败降级（from-stock-info 端点兜底 502，绝不触达真实 Node 后端）
        "NodeApiClient.list_predictions_strict",
        # 经 put 间接隔离（put → node_noop 返回 None）
        "NodeApiClient.update_prediction_verification",
        # 经 delete 间接隔离（delete → node_noop 返回 None）
        "NodeApiClient.cleanup_expired_reports",
        # 经 delete 间接隔离（delete → node_noop 返回 None）：delete_calendar_event 内部
        # `await self.delete("/internal/calendar/events", ...)`（data_client.py），无独立
        # 网络入口；回放时 delete 返回 None → `not isinstance(result, dict)` 返回 False
        # （幂等，不触达真实 Node 后端）。终审归类：节奏大师写方法（2026-09-22 新增登记）
        "NodeApiClient.delete_calendar_event",
        # 写副作用由 _ASYNC_SIDE_EFFECT_TARGETS 单独隔离（_make_noop 返回
        # True，调用方 `if not await save_analysis_report(...)` 判为成功）
        "NodeApiClient.save_analysis_report",
        "NodeApiClient.save_token_usage",
    }
)

# 写副作用 → no-op（回放只读，禁止污染主数据）。
# 注意：review.py / event.py 用 from-import 绑定这些名字（event.py:29-31
# `from aistock_agent.memory.cache.cache import get_cached_event, set_cached_event` /
# `from aistock_agent.domain.event.event_persister import persist_event_report`），
# patch 必须指向绑定模块 aistock_agent.agents.workers.<agent>.<name> 而非源模块；
# NodeApiClient 是类方法，replacement 必须接受任意参数（含 self）。
# 分两类：
# - sync 目标：archiver 的归档函数是同步函数，review.py 直接调用
#   `archive_market_trace_snapshot(snapshot)` / `if not archive_review(...)`，
#   用 async no-op 会产生未 await 的协程（RuntimeWarning 且恒真），必须同步替换。
# - async 目标：`await set_cached_review(...)` / `await set_cached_event(...)` /
#   `await node_api.save_*`，异步替换；persist_event_report 不走本组（B19 修复）——
#   通用 _make_noop 恒 True 与"回放未落库"事实矛盾，由 apply_replay_patches 内的
#   专用 False-no-op 处理（见 _make_false_noop）。
_SYNC_SIDE_EFFECT_TARGETS: tuple[str, ...] = (
    "aistock_agent.agents.workers.review.archive_market_trace_snapshot",
    "aistock_agent.agents.workers.review.archive_review",
    # §5.9 波次 1：morning/midday/broadcast 顶层 from-import 的归档/影子写入；
    # 源模块 patch 拦不到绑定名，必须按 worker 模块名替换为同步 no-op。
    "aistock_agent.agents.workers.morning.archive_morning",
    "aistock_agent.agents.workers.morning.write_run_archive",
    "aistock_agent.agents.workers.midday.write_run_archive",
    "aistock_agent.agents.workers.midday_broadcast.write_run_archive",
    "aistock_agent.agents.workers.sector.write_run_archive",
    "aistock_agent.agents.workers.sector_trace.write_run_archive",
    # T18：stock 顶层 from-import 的 write_run_archive（影子归档）回放必须 no-op。
    "aistock_agent.agents.workers.stock.write_run_archive",
    "aistock_agent.agents.workers.broadcast.write_run_archive",
)
_ASYNC_SIDE_EFFECT_TARGETS: tuple[str, ...] = (
    "aistock_agent.agents.workers.review.set_cached_review",
    "aistock_agent.agents.workers.event.set_cached_event",
    "aistock_agent.tools.data.data_client.NodeApiClient.save_analysis_report",
    "aistock_agent.tools.data.data_client.NodeApiClient.save_token_usage",
    # §5.9 波次 1：morning 顶层 from-import 的缓存写/推送预占；回放不写 Redis。
    "aistock_agent.agents.workers.morning.set_cached_briefing",
    "aistock_agent.agents.workers.morning.release_cached_market_push_sent",
)

# 缓存读隔离：回放必须强制走完整流水线。review.py:963 `await get_cached_review(report_date)`
# 与 event.py:601 `await get_cached_event(user_msg)` 若真实 Redis 命中会返回生产全量数据，
# 破坏 T 窗口隔离承诺，因此 patch 为"无缓存"（返回 None）。同样 patch 绑定模块名。
# B-1（2026-08-14）：morning_forecast/briefing/report_cache 一并列入（裁决书 B 论题
# "其余缓存读"——回放若命中晨报/简报/报告缓存同样会泄漏生产数据）。
_CACHE_READ_ISOLATION_TARGETS: tuple[str, ...] = (
    "aistock_agent.agents.workers.review.get_cached_review",
    "aistock_agent.agents.workers.event.get_cached_event",
    "aistock_agent.memory.cache.cache.get_cached_briefing",
    "aistock_agent.memory.cache.cache.get_cached_morning_forecast",
    "aistock_agent.memory.cache.report_cache.get_report",
    # §5.9 波次 1：morning 顶层 from-import 绑定名（源模块 patch 拦不到）；
    # 缓存 key 用 shanghai_today() 拼「今天」，回放历史案例必须返回 None。
    "aistock_agent.agents.workers.morning.get_cached_briefing",
    # sentiment latest.json 是「当前最新」文件，历史回放会泄漏 T 后情绪温度 → None。
    "aistock_agent.agents.workers.morning.load_latest_sentiment",
)

_PATCHED_PATHS: set[str] = set()


def load_replay_snapshot() -> dict[str, object] | None:
    """按 REPLAY_CASE_ID 加载切片 window_before。"""
    case_id = get_replay_case_id()
    if not case_id:
        return None
    try:
        case = load_case(case_id)
    except FileNotFoundError:
        logger.warning("iterate_replay_case_missing", case_id=case_id)
        return None
    window = case.get("window_before")
    return window if isinstance(window, dict) else None


def read_alert_slice(case: dict[str, object]) -> dict[str, object]:
    """Only expose a validated alert slice whose case time matches its cutoff."""
    from datetime import datetime

    from aistock_agent.agents.workers.alert_input import AlertReplayCase

    window = case.get("window_before")
    payload = window.get("alert_context") if isinstance(window, dict) else None
    event_time = case.get("event_time")
    if not isinstance(payload, dict) or not isinstance(event_time, str):
        return {}
    try:
        frozen = AlertReplayCase.model_validate(payload)
        boundary = datetime.fromisoformat(event_time)
    except ValueError:
        return {}
    if boundary.utcoffset() is None or boundary != frozen.inputs.data_cutoff:
        return {}
    return {"alert_context": frozen}


def read_stock_trace_slice(case: dict[str, object]) -> dict[str, object]:
    """Validate the frozen Stock Trace case at the boundary of isolated replay."""
    from datetime import datetime

    from aistock_agent.agents.workers.stock_trace_attribution import StockTraceReplayCase

    window = case.get("window_before")
    payload = window.get("stock_trace_context") if isinstance(window, dict) else None
    event_time = case.get("event_time")
    if not isinstance(payload, dict) or not isinstance(event_time, str):
        return {"reason": "missing_stock_trace_context"}
    try:
        frozen = StockTraceReplayCase.model_validate(payload)
        boundary = datetime.fromisoformat(event_time)
    except ValueError:
        return {"reason": "invalid_stock_trace_context"}
    if boundary.utcoffset() is None or boundary != frozen.data_cutoff:
        return {"reason": "stock_trace_cutoff_mismatch"}
    return {"stock_trace_context": frozen}


def read_hot_burst_slice(case: dict[str, object]) -> dict[str, object]:
    """Inject a verified, frozen ranking snapshot without calling a live-data reader."""
    from aistock_agent.agents.workers.hot_burst_ranking import (
        SLICE_FIELD,
        parse_timestamp,
        snapshot_has_valid_times,
        snapshot_is_complete,
    )

    window = case.get("window_before")
    snapshot = window.get(SLICE_FIELD) if isinstance(window, dict) else None
    if not isinstance(snapshot, dict):
        return {}
    as_of = parse_timestamp(snapshot.get("as_of"))
    event_time = parse_timestamp(case.get("event_time"))
    if as_of is None or event_time is None or as_of > event_time:
        return {}
    if not snapshot_has_valid_times(snapshot, as_of) or not snapshot_is_complete(snapshot):
        return {}

    snapshot = dict(snapshot)
    legacy_time = parse_timestamp(snapshot.get("legacy_as_of"))
    legacy_items = snapshot.get("legacy_items")
    if (
        legacy_time is None or not as_of <= legacy_time <= event_time
        or not isinstance(legacy_items, list)
        or not all(isinstance(symbol, str) and symbol.strip() for symbol in legacy_items)
    ):
        snapshot.pop("legacy_items", None)
    return {SLICE_FIELD: snapshot}


def apply_replay_patches(adapter: IterableAgentAdapter) -> None:
    """按 adapter.data_deps 应用数据回放 patch + 副作用 no-op patch。"""
    snapshot = load_replay_snapshot()
    if snapshot is None:
        raise RuntimeError("replay snapshot not found: REPLAY_CASE_ID invalid")

    for logic_name, field_name in adapter.data_deps.items():
        target_path = _REPLAY_PATCH_TARGETS.get(logic_name)
        if target_path is None:
            continue  # 未声明回放的工具保持原逻辑（如知识图谱查询）
        _patch_async(target_path, _make_reader(field_name, snapshot, logic_name))

    # 源模块双绑定（B11/G11 修复）：review.run_review 在函数体内
    # `from aistock_agent.domain.attribution.market_trace_snapshot import build_market_trace_snapshot`
    # 会从源模块重新绑定原函数，模块属性 patch 拦截不到；双绑定从根上消除该绕过面。
    source_target = _REPLAY_PATCH_TARGETS.get("market_source")
    if source_target and "market" in adapter.data_deps:
        _patch_async(source_target, _make_reader("market_snapshot", snapshot, "market"))

    # C1：event 工具经 registry 持有的 BaseTool 调用（模块属性 patch 拦截不到），
    # 服务层隔离在此统一应用（对 review 也生效：review.py 的 run(state) 只调
    # save_analysis_report/save_prediction，前者已 no-op、后者经 post 替换间接 no-op）。
    for target, kind in _SERVICE_ISOLATION_TARGETS.items():
        if kind == "node_read":
            _patch_async(target, _make_service_node_reader(snapshot))
        elif kind == "node_noop":
            _patch_async(target, _make_none_noop)
        elif kind == "industry_chain":
            # 回放绝不触网：返回 degraded 状态
            # （event.py _INDUSTRY_GRAPH_DEGRADED_STATUSES 含 upstream_failed）
            _patch_async(target, _make_industry_chain_degraded)
        elif kind == "industry_graph":
            # B-5：全图快照回放返回 None（build_iterate_cases 采集处已降级，
            # 回放侧绝不触达 Node /internal/industry/graph）
            _patch_async(target, _make_none_noop)
        elif kind == "report_read":
            # I-1 修复：按目标方法返回正确降级值，不能再统一返回 None——
            # get_analysis_report_quiet 契约是纯 dict/None（data_client.py:522，
            # 消费方 event_store.py:228 直接判 None），保持 None；
            # get_review_analysis_report / get_hot_burst_data 是结构化结果契约
            # （调用方直接解引用 .status/.report/.data，trace_loader.py:49 /
            # hot_burst.py:136），回放返回 None 会 AttributeError 崩溃，必须
            # 返回同型 ("unavailable") 降级值（与真实实现失败路径语义一致）。
            if target.endswith("get_analysis_report_quiet"):
                _patch_async(target, _make_none_noop)
            else:
                _patch_async(target, _make_report_read_degraded(target))
        elif kind == "analysis_report_read":
            # §5.9 波次 1：按 report_type + report_date 读切片；未命中返回 None。
            _patch_async(target, _make_analysis_report_reader(snapshot))
        elif kind == "intraday_sectors_read":
            # §5.9 波次 1：修复 _get_dict 绕过 get 的触网面；字段缺失返回 None。
            _patch_async(target, _make_intraday_sectors_reader(snapshot))
        else:  # tavily_search：同步替换（TavilyService.search 调用处无 await）
            _patch_sync(target, _make_tavily_search_reader(snapshot))

    for target in _SYNC_SIDE_EFFECT_TARGETS:
        _patch_sync(target, _make_sync_noop)

    for target in _ASYNC_SIDE_EFFECT_TARGETS:
        _patch_async(target, _make_noop)

    # persist_event_report 专用 False-no-op（B19 修复）：不能走通用 _make_noop(True)，
    # 否则 event.py:784 event_persisted 恒 True 与"回放未落库"事实矛盾。
    _patch_async(
        "aistock_agent.agents.workers.event.persist_event_report",
        _make_false_noop,
    )

    # 市场事件推送预占（§5.9 波次 1）：回放不写 Redis；返回 False = 未获得发送权，
    # 调用方 `_process_market_event_pushes` 直接跳过分发（不推送、不写库）。
    _patch_async(
        "aistock_agent.agents.workers.morning.try_set_cached_market_push_sent",
        _make_false_noop,
    )

    for target in _CACHE_READ_ISOLATION_TARGETS:
        _patch_async(target, _make_no_cache)

    logger.info("iterate_replay_patches_applied", agent_id=adapter.agent_id)


def remove_replay_patches() -> None:
    """移除全部回放 patch（子进程退出即进程回收，此函数供测试复用）。"""
    for path in list(_PATCHED_PATHS):
        try:
            owner, attr = _import_owner(path)
            original = getattr(owner, "_REPLAY_ORIGINAL", {}).get(attr)
            if original is not None:
                setattr(owner, attr, original)
        except Exception:  # noqa: BLE001
            pass
    # B-3（2026-08-14）：恢复后清理 _REPLAY_ORIGINAL 属性——避免跨 apply/remove
    # 循环残留原函数引用（内存泄漏 + 语义污染）。须在 clear _PATCHED_PATHS 之前，
    # 清理函数依赖路径集合定位 owner。
    _clear_original_registries()
    _PATCHED_PATHS.clear()


def _clear_original_registries() -> None:
    """删除所有模块/类上的 _REPLAY_ORIGINAL 属性（B-3 幂等恢复链）。"""
    seen: set[int] = set()
    for path in _PATCHED_PATHS:
        try:
            owner, _attr = _import_owner(path)
        except ModuleNotFoundError:
            continue
        if id(owner) in seen:
            continue
        seen.add(id(owner))
        if hasattr(owner, "_REPLAY_ORIGINAL"):
            delattr(owner, "_REPLAY_ORIGINAL")


def _import_owner(target_path: str) -> tuple[object, str]:
    """解析 patch 目标，返回 (持有对象, 属性名)。

    常规目标是 'module.attr'；NodeApiClient 是类而非模块，'module.Class.method'
    无法直接 __import__，须先导入最长的可导入模块前缀，再 getattr 逐级下钻。
    """
    parts = target_path.split(".")
    for i in range(len(parts) - 1, 0, -1):
        try:
            owner: object = __import__(".".join(parts[:i]), fromlist=[parts[i]])
        except ModuleNotFoundError:
            continue
        for part in parts[i:-1]:
            owner = getattr(owner, part)
        return owner, parts[-1]
    raise ModuleNotFoundError(target_path)


def _patch_async(target_path: str, replacement: Callable[..., Awaitable[object]]) -> None:
    """把 target_path 引用的函数替换为 async replacement，并保留原函数供恢复。"""
    _patch(target_path, replacement)


def _patch_sync(target_path: str, replacement: Callable[..., object]) -> None:
    """把 target_path 引用的函数替换为 sync replacement，并保留原函数供恢复。"""
    _patch(target_path, replacement)


def _patch(target_path: str, replacement: Callable[..., object]) -> None:
    """把 target_path 引用的函数替换为 replacement，并保留原函数供恢复。

    B-3（2026-08-14）幂等化：setdefault 不覆盖已存原函数——重复 patch 同一
    目标时保留首次记录的原函数（否则 originals[attr] 会被 replacement 覆盖，
    remove 后无法恢复真实原函数）。
    """
    owner, attr = _import_owner(target_path)
    original = getattr(owner, attr, None)
    originals = getattr(owner, "_REPLAY_ORIGINAL", None)
    if originals is None:
        originals = {}
        setattr(owner, "_REPLAY_ORIGINAL", originals)
    originals.setdefault(attr, original)
    setattr(owner, attr, replacement)
    _PATCHED_PATHS.add(target_path)


async def _make_noop(*args: object, **kwargs: object) -> bool:
    """async 副作用 no-op：接受任意参数（含实例方法 self），返回 True 表示成功。

    调用方用 `if not await set_cached_review(...)` 判断成败（review.py:1130），
    返回 None 会被 `not None` 判为失败 → 回放降级，因此必须返回 True。
    """
    return True


async def _make_none_noop(*args: object, **kwargs: object) -> None:
    """async 写操作 no-op（返回 None）：NodeApiClient.post 在回放下不发请求。

    post 的真实调用方以 None 判定"未写入/请求失败"（如 event_persister.py:69
    `if result is None: return False`），返回 None 保持优雅降级且不污染主数据；
    不能返回 True——会被调用方误判为写成功。
    """
    return None


async def _make_false_noop(*args: object, **kwargs: object) -> bool:
    """persist_event_report 专用 no-op：恒返回 False（回放如实报告"未落库"）。

    与 post 的 None 语义贯通：event_persister.py:69 `if result is None: return False`
    是本代码库的既有降级判定；回放把落库判为 False 与生产"未写入"语义一致，
    评估侧若按 event_persisted 判分不会失真（B19/G8 修复）。
    """
    return False


async def _make_industry_chain_degraded(*args: object, **kwargs: object) -> object:
    """get_industry_chain 回放替换：返回 degraded 状态，不发任何网络请求。

    返回 IndustryChainReadResult(status="upstream_failed")：该状态在
    event.py _INDUSTRY_GRAPH_DEGRADED_STATUSES 集合内，事件流水线走
    既有 degraded 边界（event.py:174-180 判定），不会把实时 IndustryKG
    数据（leadingStocks/graphVersion/updatedAt）注入回放。
    """
    from aistock_agent.tools.data.data_client import IndustryChainReadResult

    return IndustryChainReadResult(status="upstream_failed")


def _make_report_read_degraded(
    target_path: str,
) -> Callable[..., Awaitable[object]]:
    """构造 report_read 回放替换：按目标方法返回正确的结构化降级值。

    为什么不能统一返回 None（I-1 修复）：get_review_analysis_report /
    get_hot_burst_data 的真实契约是结构化结果（失败路径返回
    ReviewReportReadResult("unavailable") / HotBurstReadResult("unavailable")，
    data_client.py:614/151，永不返回 None），调用方直接解引用
    .status/.report/.data（trace_loader.py:49 `read_result.status` /
    hot_burst.py:136 `source_result.status`）；回放若返回 None 会在调用方处
    AttributeError 崩溃（潜伏缺陷）。因此按目标方法返回同型 ("unavailable")
    降级值，与真实实现失败语义一致，且绝不触网。

    函数内 import 结果类型：避免模块顶层依赖 data_client（保持 replay_layer
    对服务层数据结构的惰性加载，与 _make_industry_chain_degraded 同模式）。
    """
    # result_cls 显式联合类型标注（mypy strict 修复）：两条分支分别赋
    # HotBurstReadResult / ReviewReportReadResult，不标注会被 mypy 推断为
    # 前者类型而在第二处赋值报 incompatible assignment。两个结果类统一在
    # 函数顶部惰性 import（模块顶层仍不依赖 data_client；F823 要求注解前
    # 先绑定局部名，不能保留分支内 import）。分支逻辑与返回值不变。
    from aistock_agent.tools.data.data_client import (
        HotBurstReadResult,
        ReviewReportReadResult,
    )

    result_cls: type[ReviewReportReadResult] | type[HotBurstReadResult]
    if target_path.endswith("get_hot_burst_data"):
        result_cls = HotBurstReadResult
    else:
        result_cls = ReviewReportReadResult

    async def degraded(*args: object, **kwargs: object) -> object:
        return result_cls("unavailable")

    return degraded


def _make_sync_noop(*args: object, **kwargs: object) -> bool:
    """sync 副作用 no-op：archive_review / archive_market_trace_snapshot 是同步函数。

    review.py 直接 `archive_market_trace_snapshot(snapshot)` 和
    `if not archive_review(...)`（review.py:1039/1120），必须同步返回 True；
    返回协程会产生 RuntimeWarning 且恒真（真值判断失效）。
    """
    return True


async def _make_no_cache(*args: object, **kwargs: object) -> None:
    """缓存读隔离 no-op：get_cached_review 恒返回 None（"无缓存"）。

    review.py:963 先读缓存再决定是否走完整流水线；返回 None 强制走
    完整回放路径，避免真实 Redis 命中引入生产数据破坏 T 窗口隔离。
    """
    return None


#: node_read 命中的精确路径前缀（白名单制，杜绝子串误命中；未命中一律 fail-closed）
_NEWS_PATH_PREFIXES: tuple[str, ...] = (
    "/internal/news/",
    "/internal/telegraph",
    "/internal/search/",
)
_SEARCH_SYMBOL_PREFIX = "/internal/news/search/"
_FULLTEXT_PREFIX = "/internal/news/fulltext/"
#: 风口龙头榜单（P2.1）：精确路径，读取切片 window_before.wind_leaders
_WIND_LEADERS_PATH = "/internal/wind-leaders"
#: 趋势股评分榜单（T19）：精确路径，读取切片 window_before.trend_ranking.items
_TREND_TOP_PATH = "/internal/trend/top"
#: 分析报告切片（§5.9 波次 1）：report_type → window_before 字段名。
_ANALYSIS_REPORT_SLICE_FIELDS: dict[str, str] = {
    "morning": "morning_report",
    # T06：午报播报读 midday 报告；字段 producer 待补（缺失返回 None）。
    "midday": "midday_report",
    "brief_evening": "brief_evening",
}
_ANALYSIS_REPORT_PATH_PREFIX = "/internal/analysis-reports/"


def _is_wind_leaders_path(path: str) -> bool:
    """是否风口龙头榜单端点（忽略 query，精确匹配）。"""
    return path.split("?")[0] == _WIND_LEADERS_PATH


def _is_trend_top_path(path: str) -> bool:
    """是否趋势股评分榜单端点（忽略 query，精确匹配）。"""
    return path.split("?")[0] == _TREND_TOP_PATH


#: 个股分析切片（T18）：stock_snapshot 子字段；producer 待平台批准（STOCK-D1-01）。
_STOCK_PATH_FIELDS: tuple[tuple[str, str], ...] = (
    ("/internal/quote/", "quote"),
    ("/internal/flow/", "capital_flow"),
    ("/internal/forecast/", "profit_forecast"),
    ("/internal/performance-report/", "performance_report"),
)


def _extract_stock_request(path: str) -> tuple[str, str] | None:
    """解析 /internal/{quote|flow|forecast|performance-report}/{symbol}。

    返回 (切片子字段名, symbol)；非 stock 端点或 symbol 为空返回 None。
    """
    clean = path.split("?", 1)[0]
    for prefix, field in _STOCK_PATH_FIELDS:
        if clean.startswith(prefix):
            symbol = clean[len(prefix):].strip("/")
            return (field, symbol) if symbol else None
    return None


def _stock_slice_from_snapshot(
    snapshot: dict[str, object], field: str, symbol: str
) -> dict[str, object] | None:
    """按 symbol 精确读取 stock_snapshot 子字段；缺字段/不匹配 fail-closed 返回 None。"""
    stock = snapshot.get("stock_snapshot")
    if not isinstance(stock, dict):
        return None
    if str(stock.get("symbol") or "") != symbol:
        return None
    payload = stock.get(field)
    return dict(payload) if isinstance(payload, dict) else None


def _is_news_service_path(path: str) -> bool:
    """判断 NodeApiClient 路径是否命中回放语料（精确前缀白名单）。"""
    return any(path.startswith(prefix) for prefix in _NEWS_PATH_PREFIXES)


def _extract_symbol_from_path(path: str) -> str | None:
    """从 /internal/news/search/{symbol} 提取 symbol；非该前缀返回 None。"""
    if path.startswith(_SEARCH_SYMBOL_PREFIX):
        rest = path[len(_SEARCH_SYMBOL_PREFIX):]
        return rest.split("?")[0] or None
    return None


def _extract_news_id_from_path(path: str) -> str | None:
    """从 /internal/news/fulltext/{id} 提取 news_id；非该前缀返回 None。"""
    if path.startswith(_FULLTEXT_PREFIX):
        rest = path[len(_FULLTEXT_PREFIX):]
        return rest.split("?")[0] or None
    return None


def _extract_analysis_report_request(
    path: str,
) -> tuple[str, str, str | None] | None:
    """解析 /internal/analysis-reports/{type}/{date}[/{user_id}]；不匹配返回 None。"""
    clean = path.split("?", 1)[0]
    if not clean.startswith(_ANALYSIS_REPORT_PATH_PREFIX):
        return None
    parts = clean[len(_ANALYSIS_REPORT_PATH_PREFIX):].split("/")
    if len(parts) not in (2, 3) or any(not part for part in parts):
        return None
    user_id = parts[2] if len(parts) == 3 else None
    return parts[0], parts[1], user_id


def _analysis_report_from_snapshot(
    snapshot: dict[str, object],
    report_type: str,
    report_date: str,
    user_id: str | None = None,
) -> dict[str, object] | None:
    """按类型 + 日期读切片公共报告；用户报告/类型未登记/日期不符一律 None。"""
    if user_id:
        # 切片只冻结公共报告（user_id=None）；用户态报告不得用公共切片冒充。
        return None
    field = _ANALYSIS_REPORT_SLICE_FIELDS.get(report_type)
    if field is None:
        return None
    payload = snapshot.get(field)
    if not isinstance(payload, dict):
        return None
    sliced_date = payload.get("report_date")
    if isinstance(sliced_date, str) and sliced_date and sliced_date != report_date:
        # 切片是 T 日冻结报告；请求其他日期不得复用（防止跨日语义错配）。
        return None
    return dict(payload)


def _make_analysis_report_reader(
    snapshot: dict[str, object],
) -> Callable[..., Awaitable[object]]:
    """构造 get_analysis_report 的服务层回放读（实例方法：args[0]=self）。"""

    async def reader(*args: object, **kwargs: object) -> object:
        report_type = kwargs.get("report_type")
        if report_type is None and len(args) >= 2:
            report_type = args[1]
        report_date = kwargs.get("report_date")
        if report_date is None and len(args) >= 3:
            report_date = args[2]
        user_id = kwargs.get("user_id")
        if user_id is None and len(args) >= 4:
            user_id = args[3]
        if not isinstance(report_type, str) or not isinstance(report_date, str):
            return None
        return _analysis_report_from_snapshot(
            snapshot,
            report_type,
            report_date,
            None if user_id is None else str(user_id),
        )

    return reader


def _make_intraday_sectors_reader(
    snapshot: dict[str, object],
) -> Callable[..., Awaitable[object]]:
    """构造 get_intraday_sectors 的服务层回放读；字段缺失返回 None（不触网）。"""

    async def reader(*args: object, **kwargs: object) -> object:
        payload = snapshot.get("intraday_sectors")
        return dict(payload) if isinstance(payload, dict) else None

    return reader


def _make_service_node_reader(
    snapshot: dict[str, object],
) -> Callable[..., Awaitable[object]]:
    """构造 NodeApiClient.get/get_list 的服务层回放读（精确前缀 + 参数语义）。

    - 前缀命中 /internal/news/、/internal/telegraph、/internal/search/ 才返回切片语料；
    - /internal/analysis-reports/{type}/{date}[/{user_id}]：按类型 + 日期读
      window_before.morning_report / brief_evening（§5.9 波次 1，共享读取）；
    - search/{symbol}：按 symbol 精确过滤，无任何模糊兜底——空 symbol、无匹配、
      切片记录无 symbol 字段，一律 fail-loud 返回 None（绝不静默退化为全量，
      避免个股新闻=全市场电报的语义错配）；
    - fulltext/{id}：切片记录含 id 字段时按 id 精确匹配；无匹配/无 id 字段 → fail-loud None；
    - 其余路径返回 None（隔离，不发真实请求）。
    """

    async def reader(*args: object, **kwargs: object) -> object:
        path_kwarg = kwargs.get("path")
        if isinstance(path_kwarg, str):
            path = path_kwarg
        elif len(args) >= 2:
            path = str(args[1])
        elif args:
            path = str(args[0])
        else:
            path = ""
        logger.debug("iterate_replay_service_node_read_isolated", path=path)
        if _is_wind_leaders_path(path):
            # wind_leader 的榜单只来自切片；缺失时 fail-closed（不返回空榜单）
            payload = snapshot.get("wind_leaders")
            return dict(payload) if isinstance(payload, dict) else None
        if _is_trend_top_path(path):
            # T19：trend_score 榜单只来自切片 trend_ranking.items；
            # 缺失/结构非法 fail-closed 返回 None（不返回空榜单、不触实时数据）
            payload = snapshot.get("trend_ranking")
            if isinstance(payload, dict):
                items = payload.get("items")
                if isinstance(items, list):
                    return [r for r in items if isinstance(r, dict)]
            return None
        stock_request = _extract_stock_request(path)
        if stock_request is not None:
            # T18：stock 的行情/资金/预测/业绩只读切片 stock_snapshot；
            # symbol 不匹配或字段缺失 fail-closed 返回 None（不触实时数据）。
            stock_field, stock_symbol = stock_request
            return _stock_slice_from_snapshot(snapshot, stock_field, stock_symbol)
        report_request = _extract_analysis_report_request(path)
        if report_request is not None:
            report_type, report_date, user_id = report_request
            return _analysis_report_from_snapshot(
                snapshot, report_type, report_date, user_id
            )
        if not _is_news_service_path(path):
            return None
        raw = snapshot.get("cls_telegraph")
        records = raw if isinstance(raw, list) else []
        records = [r for r in records if isinstance(r, dict)]

        symbol = _extract_symbol_from_path(path)
        if path.startswith(_SEARCH_SYMBOL_PREFIX) and symbol is None:
            # I-1 修复：命中 search 前缀但 symbol 为空（如 /internal/news/search/ 或
            # 带 query 的空段）时 fail-closed 返回 None——与 fulltext 侧空 id 兜底
            # 对称，绝不落入下方 return {"items": records} 全量返回分支
            logger.warning("iterate_replay_symbol_empty", path=path)
            return None
        if symbol is not None:
            # I-2 修复：按 symbol 精确过滤，无任何模糊兜底（不再回退 title/content
            # 子串匹配）；无匹配（含切片记录无 symbol 字段）一律 fail-loud 返回 None
            filtered = [r for r in records if str(r.get("symbol", "")) == symbol]
            if not filtered:
                logger.warning("iterate_replay_symbol_no_match", path=path, symbol=symbol)
                return None
            return {"items": filtered}

        news_id = _extract_news_id_from_path(path)
        if news_id is not None:
            matched = [r for r in records if str(r.get("id", "")) == news_id]
            if not matched:
                logger.warning("iterate_replay_news_id_no_match", path=path, news_id=news_id)
                return None
            record = matched[0]
            return {"title": record.get("title", ""), "content": record.get("content", "")}

        if "fulltext" in path:
            # 兼容：非 /internal/news/fulltext/ 前缀但含 fulltext 的路径，fail-closed
            return None
        return {"items": records}

    return reader


def _make_tavily_search_reader(
    snapshot: dict[str, object],
) -> Callable[..., dict[str, object]]:
    """构造 TavilyService.search 的服务层回放替换：返回切片语料，不发网络请求。

    TavilyService.search 是同步静态方法（tavily_finance_search 直接
    `result = TavilyService.search(...)` 后 `result.get("results")`，无 await），
    因此必须同步返回 dict；async 替换会产生未 await 的协程（同 _make_sync_noop
    的坑）。类补丁对类级/实例调用均生效。返回 {"results": [切片记录]}，工具按
    Tavily 形状消费（title/content/url），并显式声明"搜索数据受限"。
    """

    def reader(*args: object, **kwargs: object) -> dict[str, object]:
        logger.debug("iterate_replay_tavily_search_isolated")
        raw = snapshot.get("cls_telegraph")
        records = raw if isinstance(raw, list) else []
        results = [
            {
                "title": r.get("title", ""),
                "content": r.get("content", ""),
                "url": r.get("url", ""),
            }
            for r in records
            if isinstance(r, dict)
        ]
        return {
            "results": results,
            "note": "回放模式：搜索数据受限（切片内 T 时刻前电报语料）",
        }

    return reader


def _make_reader(
    field_name: str,
    snapshot: dict[str, object],
    logic_name: str,
) -> Callable[..., Awaitable[object]]:
    """构造从切片字段读取数据的 async 函数（兼容原函数任意参数）。"""

    async def reader(*args: object, **kwargs: object) -> object:
        raw = snapshot.get(field_name)
        if logic_name == "news":
            return _format_news(raw)
        if logic_name == "search":
            return _format_search(raw)
        if logic_name == "global":
            return _format_global(raw)
        if logic_name == "market":
            return _parse_market_snapshot(raw)
        return json.dumps(raw, ensure_ascii=False) if raw is not None else "[]"

    return reader


def _format_news(raw: object) -> str:
    records = raw if isinstance(raw, list) else []
    lines = [
        f"- {r.get('time', '')} {r.get('title', '')}: {r.get('content', '')}"
        for r in records
        if isinstance(r, dict)
    ]
    return "\n".join(lines) if lines else "暂无电报数据"


def _format_global(raw: object) -> str:
    records = raw if isinstance(raw, list) else []
    lines = [
        f"- {r.get('ticker', '')} {r.get('change_pct', '')}% (asof {r.get('asof', '')})"
        for r in records
        if isinstance(r, dict)
    ]
    return "\n".join(lines) if lines else "暂无全球市场数据"


def _format_search(raw: object) -> str:
    """搜索类工具的回放版：不发网络请求，只返回切片内电报语料（受限"可搜索"语料）。

    设计文档 6.2：搜索类工具加日期范围过滤（结果时间 ≤ T）。回放模式下
    T 时刻后的搜索结果在切片生成时已被过滤，这里直接返回切片内语料即可，
    显式声明"搜索数据受限"，避免 agent 误以为获得了全网搜索能力。
    """
    records = raw if isinstance(raw, list) else []
    lines = [
        f"- {r.get('title', '')}: {r.get('content', '')}（财联社电报 {r.get('time', '')}）"
        for r in records
        if isinstance(r, dict)
    ]
    header = "回放模式：搜索数据受限，以下为切片内 T 时刻前电报语料\n"
    if not lines:
        return "回放模式：搜索数据受限，暂无切片内语料"
    return header + "\n".join(lines)


def _parse_market_snapshot(raw: object) -> object:
    """把切片 market_snapshot JSON 解析为 MarketTraceSnapshot 实例（review 消费）。

    校验失败直接抛 ValueError 让回放快速失败——返回原始 dict 会在
    validate_snapshot_discovery 处以隐晦的类型错误崩溃，难以定位。
    """
    from aistock_agent.schemas.market_trace import MarketTraceSnapshot

    if not isinstance(raw, dict):
        raise ValueError("replay market_snapshot must be a dict")
    try:
        return MarketTraceSnapshot.model_validate(raw)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"replay market_snapshot invalid: {e}") from e
