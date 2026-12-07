"""Agent 适配注册表 —— 迭代闭环的唯一接口，接入新 agent 只加一条记录。

迭代闭环不硬编码任何具体 agent；variant_engine / replay_layer / evaluator
全部通过 IterableAgentAdapter 获取运行入口、提示词/工作流文件、数据依赖。
"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class CaseSourceSpec:
    """产片源声明：provider 为 case_sourcers 注册表已登记的 provider 名。

    params 为 provider 参数（如 telegraph_keyword_scan 的 window_days）。
    一个 adapter 可有多个产片源（如 event_analyst 后续叠加新源）。
    """

    provider: str
    params: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class IterableAgentAdapter:
    """可迭代 Agent 的统一描述。

    data_deps 键为回放逻辑名，值对应切片 window_before 的字段名：
    - "news"       → "cls_telegraph"（财联社电报；event 服务层回放读
                     （_SERVICE_ISOLATION_TARGETS 的 node_read）按 path 命中
                     news/telegraph/search 时同样读该字段，news→cls_telegraph
                     即服务层 reader 的映射）
    - "search"     → "cls_telegraph"（tavily_finance_search 的受限"可搜索"语料）
    - "market"     → "market_snapshot"（冻结快照，含 a_share 指数/板块/广度）
    - "global"     → "global_markets"（全球市场）
    键必须是 _REPLAY_PATCH_TARGETS（replay_layer.py）中已注册的逻辑名。
    """

    agent_id: str
    module_path: str  # run 入口模块，如 "aistock_agent.agents.workers.review"
    run_entry: str = "run"  # async run(state) 函数名
    prompt_files: tuple[str, ...] = field(default_factory=tuple)
    workflow_files: tuple[str, ...] = field(default_factory=tuple)
    tool_categories: tuple[str, ...] = field(default_factory=tuple)
    data_deps: dict[str, str] = field(default_factory=dict)
    ground_truth_kind: str = "attribution"
    case_sources: tuple[CaseSourceSpec, ...] = field(default_factory=tuple)
    description: str = ""


ITERABLE_AGENTS: dict[str, IterableAgentAdapter] = {
    "alert": IterableAgentAdapter(
        agent_id="alert",
        module_path="aistock_agent.agents.workers.alert_replay",
        run_entry="replay",
        workflow_files=(
            "src/aistock_agent/agents/workers/alert_input.py",
            "src/aistock_agent/agents/workers/alert_replay.py",
        ),
        data_deps={"context": "alert_context"},
        ground_truth_kind="alert_card",
        case_sources=(),
        description="异动提醒：从冻结输入重跑 AlertCard 校验与降级，模型提案已冻结",
    ),
    "stock_trace": IterableAgentAdapter(
        agent_id="stock_trace",
        module_path="aistock_agent.agents.workers.stock_trace_replay",
        run_entry="replay",
        workflow_files=(
            "src/aistock_agent/agents/workers/stock_trace_attribution.py",
            "src/aistock_agent/agents/workers/stock_trace_replay.py",
        ),
        data_deps={"context": "stock_trace_context"},
        case_sources=(),
        description="个股异动溯源：用冻结结果与实际快照重跑证据校验和归因构造",
    ),
    "review": IterableAgentAdapter(
        agent_id="review",
        module_path="aistock_agent.agents.workers.review",
        prompt_files=("src/aistock_agent/prompts/workers/review.py",),
        workflow_files=("src/aistock_agent/agents/workers/review.py",),
        tool_categories=("review",),
        data_deps={
            "news": "cls_telegraph",
            "market": "market_snapshot",
            "global": "global_markets",
        },
        ground_truth_kind="attribution",
        case_sources=(CaseSourceSpec("market_close_snapshot"),),
        description="大盘溯源归因：5 步归因分析，输出 MarketTraceResult（候选×阶段链）",
    ),
    "event_analyst": IterableAgentAdapter(
        agent_id="event_analyst",
        module_path="aistock_agent.agents.workers.event",
        prompt_files=("src/aistock_agent/prompts/workers/event.py",),
        workflow_files=("src/aistock_agent/agents/workers/event.py",),
        tool_categories=("event",),
        data_deps={
            "news": "cls_telegraph",
            "search": "cls_telegraph",
        },
        ground_truth_kind="attribution",
        case_sources=(
            CaseSourceSpec("event_store_scan", {"window_days": 30}),
            CaseSourceSpec("telegraph_keyword_scan", {"window_days": 30}),
        ),
        description="事件传导分析：理解→传导→历史→投资结论",
    ),
    # Spec C §4.1：预判接入迭代注册表。与 review/event_analyst（归因监督式）不同，
    # prediction 走「验证驱动」迭代：标准答案 = 到期验证结果（read_validation_profile），
    # 产片源从已验证的 prediction 记录切历史案例（prediction_verified_scan）。
    "prediction": IterableAgentAdapter(
        agent_id="prediction",
        module_path="aistock_agent.domain.prediction.prediction_service",
        run_entry="predict_from_trace",
        prompt_files=("src/aistock_agent/prompts/workers/prediction.py",),
        workflow_files=("src/aistock_agent/domain/prediction/prediction_service.py",),
        tool_categories=("prediction",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="verification",
        case_sources=(CaseSourceSpec("prediction_verified_scan"),),
        description="影响持续性预判：conditions[] 条件化输出，验证驱动迭代",
    ),
    # Spec D 板块四环——板块溯源迭代环。两条链路评分器严格分离：
    # - sector_trace：板块溯源（事件层归因）→ 归因监督式（attribution，evaluate_attribution）
    # - sector_prediction：板块预判（conditions[] 条件化输出）→ 验证驱动（verification，
    #   evaluate_verification）——绝不混用评分器。
    # 产片源 sector_close_snapshot 名与 TARGET_PROFILES["sector"].case_sourcer 一致
    # （domain/target_profile.py:48 已预留），避免 profile 引用悬空。
    # 回放接线（2026-09-02）：replay_runner._build_state 已建两 adapter 的 state 分支
    # （sector_trace 取切片快照 trade_date + meta.sector_row；sector_prediction 取
    # meta.trade_date/target + REPLAY 标记）；sector_trace.run() 返回 final_response
    # （trace JSON）+ 顶层 sectors（run_once 转 structured 回传归因评分）；predict_sector
    # 顶部按 env REPLAY_CASE_ID 转调 _replay_predict_sector_from_case（验证驱动回放）。
    "rhythm_master": IterableAgentAdapter(
        agent_id="rhythm_master",
        module_path="aistock_agent.agents.workers.rhythm_master",
        run_entry="run",
        prompt_files=("src/aistock_agent/prompts/workers/rhythm_master.py",),
        workflow_files=("src/aistock_agent/agents/workers/rhythm_master.py",),
        tool_categories=(),
        # data_deps 留空：全部取数经 rhythm_source 接缝，回放由 _build_state 直塞
        # rhythm_responses（不碰红区 _REPLAY_PATCH_TARGETS）
        data_deps={},
        ground_truth_kind="position",
        # 产片源：扫描 RunArchive 的冻结响应切片（影子开启后才有档案）。
        # GT 不由 LLM 生成（ground_truth_kind=position）→ 人工签核，见 case_pipeline。
        case_sources=(CaseSourceSpec("rhythm_shadow_archive_scan"),),
        description="节奏大师：四时点仓位档位 + 归因（回放走录制响应切片）",
    ),
    "sector_trace": IterableAgentAdapter(
        agent_id="sector_trace",
        module_path="aistock_agent.agents.workers.sector_trace",
        run_entry="run",  # D3 run(state) 归因形态（回放态 _build_state 已建分支）
        prompt_files=("src/aistock_agent/prompts/workers/sector_trace.py",),
        workflow_files=("src/aistock_agent/agents/workers/sector_trace.py",),
        tool_categories=("sector",),
        data_deps={"market": "market_snapshot"},  # 归因回放读切片快照（对齐 review）
        ground_truth_kind="attribution",
        case_sources=(CaseSourceSpec("sector_close_snapshot"),),
        description="板块溯源事件层归因（仅主因板块，review_done 触发 + 迭代产片；回放已接线）",
    ),
    "sector_prediction": IterableAgentAdapter(
        agent_id="sector_prediction",
        module_path="aistock_agent.domain.prediction.prediction_service",
        run_entry="predict_sector",
        prompt_files=("src/aistock_agent/prompts/workers/prediction.py",),
        workflow_files=("src/aistock_agent/domain/prediction/prediction_service.py",),
        tool_categories=("prediction",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="verification",
        case_sources=(CaseSourceSpec("prediction_verified_scan"),),
        description=(
            "板块预判：conditions[] 条件化输出，验证驱动迭代（级联输入组装）。"
            "回放已接线：replay_runner 验证分支按 keyword-only 签名调用 predict_sector，"
            "顶部 REPLAY_CASE_ID 转调 _replay_predict_sector_from_case（从 case meta 重建输入）。"
        ),
    ),
    # T07：板块分析（交互型 1 档）——ReportArtifact 包装旧链文本，产片复用
    # sector_close_snapshot（板块快照 + 板块行）；D2 评分走确定性 evaluate_report。
    "sector": IterableAgentAdapter(
        agent_id="sector",
        module_path="aistock_agent.agents.workers.sector",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/sector.py",),
        tool_categories=("sector",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="report",
        case_sources=(CaseSourceSpec("sector_close_snapshot"),),
        description="板块分析：ReportArtifact，summary/sections 关键词覆盖率评分",
    ),
    # Spec D 同构 · 个股预判验证驱动迭代。与 sector_prediction 同为 verification 评分器；
    # run_entry=predict_stock（对话/服务层通道共用落点，服务层入口，不占用 worker/
    # 提示词生产文件）；回放态由 predict_stock 顶部 REPLAY_CASE_ID 转调
    # _replay_predict_stock_from_case（从 case.meta 重建，验证器/迭代样本源不限
    # source_type——chat_prediction / stock_prediction 的 verified
    # stock 记录均会被 prediction_verified_scan 采到）。
    "stock_prediction": IterableAgentAdapter(
        agent_id="stock_prediction",
        module_path="aistock_agent.domain.prediction.prediction_service",
        run_entry="predict_stock",
        prompt_files=("src/aistock_agent/prompts/workers/prediction.py",),
        workflow_files=("src/aistock_agent/domain/prediction/prediction_service.py",),
        tool_categories=("prediction",),
        # 回放输入全部来自 case.meta（recorded prediction + verification），无需市场快照 reader
        data_deps={},
        ground_truth_kind="verification",
        case_sources=(CaseSourceSpec("prediction_verified_scan"),),
        description=(
            "个股预判：predict_stock 统一入口（对话/个股预判共用落点），"
            "验证驱动迭代；回放已接线（_build_state 分支 + predict_stock REPLAY 转调）。"
        ),
    ),
    # T18：个股分析（交互型 1 档）——ReportArtifact 包装旧链文本；D2 产片走
    # stock_snapshot（观察池逐股冻结行情/资金/预测/业绩 + 个股新闻切片）。
    # 回放态由 replay_runner 的 stock 分支 + replay_layer 的 stock_snapshot 切片
    # 读取，D2 评分走确定性 evaluate_report（summary/sections 关键词覆盖率）。
    "stock": IterableAgentAdapter(
        agent_id="stock",
        module_path="aistock_agent.agents.workers.stock",
        run_entry="run",
        prompt_files=("src/aistock_agent/prompts/workers/stock.py",),
        workflow_files=("src/aistock_agent/agents/workers/stock.py",),
        tool_categories=("stock",),
        # 输入全部来自 case.meta.stock_row 与 window_before.stock_snapshot 切片
        data_deps={},
        ground_truth_kind="report",
        case_sources=(CaseSourceSpec("stock_snapshot"),),
        description="个股分析：ReportArtifact，summary/sections 关键词覆盖率评分（stock_snapshot 产片）",
    ),
    # P2：1 档-A 的 D2 门控适配。案例由 worker 自己的冻结 fixture 提供，
    # 不绑定新的产片源；评分器见 iterate/artifact_scorers.py。
    "wind_leader": IterableAgentAdapter(
        agent_id="wind_leader",
        module_path="aistock_agent.agents.workers.wind_leader",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/wind_leader.py",),
        tool_categories=("wind_leader",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="ranking",
        case_sources=(),
        description="风口龙头榜单：RankingArtifact，top-k 命中率评分",
    ),
    "hot_burst": IterableAgentAdapter(
        agent_id="hot_burst",
        module_path="aistock_agent.agents.workers.hot_burst",
        run_entry="replay",
        workflow_files=("src/aistock_agent/agents/workers/hot_burst_ranking.py",),
        tool_categories=(),
        data_deps={},
        ground_truth_kind="ranking",
        case_sources=(),
        description="机构调研热门股：用已冻结的榜单与既有报告名单进行离线排名评估",
    ),
    # T19（2026-12-03）：trend_score D1 标准包。run_entry=run——回放走 worker 内
    # is_replay_mode 分支（payload 由 replay_layer 从 window_before.trend_ranking
    # 切片隔离注入，不跑 LLM）；数据依赖是趋势榜单切片而非新闻语料，
    # case_sources 置空（不伪造依赖）；评分走 ranking（top-k 命中率）。
    # 切片生产者（build_iterate_cases 抓取 window_before.trend_ranking）待平台
    # owner 批准切片契约提案（见 trend_score_ranking.py docstring）后接线，
    # 未接前 gate 以 case 缺切片 fail-closed，绝不回退实时数据。
    "trend_score": IterableAgentAdapter(
        agent_id="trend_score",
        module_path="aistock_agent.agents.workers.trend_score",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/trend_score.py",),
        tool_categories=("trend_score",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="ranking",
        case_sources=(),
        description="趋势股评分榜：RankingArtifact，切片回放 + top-k 命中率评分",
    ),
    "midday": IterableAgentAdapter(
        agent_id="midday",
        module_path="aistock_agent.agents.workers.midday",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/midday.py",),
        tool_categories=("midday",),
        data_deps={"market": "market_snapshot"},
        ground_truth_kind="briefing",
        case_sources=(),
        description="午报：BriefingEnvelope，关键字段 diff 评分",
    ),
    "midday_broadcast": IterableAgentAdapter(
        agent_id="midday_broadcast",
        module_path="aistock_agent.agents.workers.midday_broadcast",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/midday_broadcast.py",),
        tool_categories=("midday_broadcast",),
        data_deps={},
        ground_truth_kind="dual_layer",
        case_sources=(),
        description=(
            "午报播报：DualLayerScript，display/podcast 字段 diff 评分；"
            "回放已接线（midday_report 切片；音频合成在回放跳过）"
        ),
    ),
    "broadcast_evening": IterableAgentAdapter(
        agent_id="broadcast_evening",
        module_path="aistock_agent.agents.workers.broadcast",
        run_entry="run",
        workflow_files=("src/aistock_agent/agents/workers/broadcast.py",),
        tool_categories=("broadcast",),
        data_deps={},
        ground_truth_kind="dual_layer",
        case_sources=(),
        description="晚报播报：DualLayerScript，display/podcast 字段 diff 评分",
    ),
    # §5.9 回放就绪波次 1：morning 只接 D2 门控；产片方式见 Packet（手工 build_case，
    # case_sources 暂空，scheduler 会跳过）。
    "morning": IterableAgentAdapter(
        agent_id="morning",
        module_path="aistock_agent.agents.workers.morning",
        run_entry="run",
        prompt_files=("src/aistock_agent/prompts/workers/morning.py",),
        workflow_files=("src/aistock_agent/agents/workers/morning.py",),
        tool_categories=("morning",),
        data_deps={
            "news": "cls_telegraph",
            "market": "market_snapshot",
            "global": "global_markets",
        },
        ground_truth_kind="briefing",
        case_sources=(),
        description=(
            "晨报：BriefingEnvelope，关键字段 diff 评分；"
            "回放已接线（news 切片；global 字段 producer 待定）"
        ),
    ),
}


def get_adapter(agent_id: str) -> IterableAgentAdapter:
    """按 agent_id 取 adapter；未知 agent 抛 KeyError。"""
    return ITERABLE_AGENTS[agent_id]


def iterable_agent_ids() -> list[str]:
    """已注册的可迭代 agent id 列表（有序）。"""
    return list(ITERABLE_AGENTS.keys())
