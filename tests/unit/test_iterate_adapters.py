"""Agent 适配注册表 —— 多 Agent 通用框架核心"""

import pytest

from aistock_agent.iterate.adapters import (
    ITERABLE_AGENTS,
    CaseSourceSpec,
    get_adapter,
    iterable_agent_ids,
)


def test_registry_contains_review_and_event_analyst_and_prediction() -> None:
    # Spec C §4.1：预判接入迭代注册表（验证驱动，非归因监督式）
    # Spec D（D6）：板块溯源/预判两条链路浅挂载（attribution/verification 评分器分离）
    # Spec D 同构：个股预判 stock_prediction 并入验证驱动迭代环（与 sector_prediction 同为
    # verification 评分器，入口 predict_stock，回放由 case.meta 重建）
    # P2/§5.9：wind_leader / hot_burst / midday / broadcast_evening / morning 只接 D2 门控
    # （案例由 worker 冻结 fixture 或手工产片提供，无自动产片源），因此也登记在
    # 这里供 flag_gate 解析。
    # T19：trend_score D1 标准包（1 档，切片回放 + 无自动产片源，与 wind_leader 同档）
    # T18：stock D1（ReportArtifact + stock_snapshot 切片回放；D2 产片源已接）
    # 新链 D1 / T11：节奏大师接入回放（取数走 rhythm_source 接缝，切片直塞）
    assert set(iterable_agent_ids()) == {
        "alert",
        "stock_trace",
        "review",
        "event_analyst",
        "prediction",
        "rhythm_master",
        "sector_trace",
        "sector_prediction",
        "stock_prediction",
        "wind_leader",
        "hot_burst",
        "trend_score",
        "sector",
        "stock",
        "midday",
        "midday_broadcast",
        "broadcast_evening",
        "morning",
    }
    assert len(ITERABLE_AGENTS) == 18


def test_review_adapter_fields() -> None:
    adapter = get_adapter("review")
    assert adapter.module_path == "aistock_agent.agents.workers.review"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "attribution"
    # data_deps 只声明实际可回放的键（sector 数据在 market_snapshot 内，见 Global Constraints）
    assert set(adapter.data_deps) == {"news", "market", "global"}
    assert adapter.prompt_files and adapter.workflow_files


def test_morning_adapter_fields() -> None:
    """§5.9 回放就绪波次 1：morning 登记 adapter，产片源暂空（手工产片）。"""
    adapter = get_adapter("morning")
    assert adapter.module_path == "aistock_agent.agents.workers.morning"
    assert adapter.run_entry == "run"
    assert adapter.ground_truth_kind == "briefing"
    assert set(adapter.data_deps) == {"news", "market", "global"}
    assert adapter.case_sources == ()


def test_event_analyst_data_deps() -> None:
    adapter = get_adapter("event_analyst")
    assert adapter.module_path == "aistock_agent.agents.workers.event"
    # C1（round 2）：event 工具经 registry 持有的 BaseTool 调用，模块属性 patch
    # 拦截不到（search_cls_news 的 event_news 目标已删除）；回放隔离下沉到服务层
    # （_SERVICE_ISOLATION_TARGETS 的 node_read/tavily_search），data_deps 仅保留
    # cls_telegraph 映射文档（news/search 均读该切片字段）。
    assert set(adapter.data_deps) == {"news", "search"}
    assert all(field == "cls_telegraph" for field in adapter.data_deps.values())


def test_get_adapter_unknown_raises() -> None:
    with pytest.raises(KeyError):
        get_adapter("not_exist")


def test_adapters_are_immutable() -> None:
    review = get_adapter("review")
    with pytest.raises(Exception):
        setattr(review, "description", "mutated")  # frozen dataclass 禁止修改


# ---- 二期 case-sourcing：产片源声明 ----

def test_review_registers_market_close_snapshot_source() -> None:
    adapter = get_adapter("review")
    assert adapter.case_sources == (CaseSourceSpec("market_close_snapshot"),)


def test_event_analyst_registers_telegraph_scan_source() -> None:
    adapter = get_adapter("event_analyst")
    # 四期：事件库主源在前（去重优先），电报后备
    assert adapter.case_sources == (
        CaseSourceSpec("event_store_scan", {"window_days": 30}),
        CaseSourceSpec("telegraph_keyword_scan", {"window_days": 30}),
    )


def test_stock_registers_snapshot_source() -> None:
    """T18-D2：stock 产片源 stock_snapshot（4 类行情 + 个股新闻切片）。"""
    adapter = get_adapter("stock")
    assert adapter.ground_truth_kind == "report"
    assert adapter.case_sources == (CaseSourceSpec("stock_snapshot"),)


def test_case_sourcing_agents_declare_sources() -> None:
    # 二期硬约束：case_sources 非空才参与产片。
    # P2 例外：gate-only adapter（P2 门控接入）案例来自 worker 冻结 fixture，
    # 不声明产片源；scheduler 会跳过它们。
    gate_only = {
        "alert",  # T14 uses the shadow-archive case producer.
        "stock_trace",  # T15 builds cases from local shadow archives.
        "wind_leader",
        "hot_burst",
        "midday",
        "midday_broadcast",
        "broadcast_evening",
        "morning",
        # T19：trend_score D1（切片回放 + 无自动产片源，与 wind_leader 同档）
        "trend_score",
    }
    for agent_id, adapter in ITERABLE_AGENTS.items():
        if agent_id in gate_only:
            assert not adapter.case_sources, f"{agent_id} 应为 gate-only，不应声明产片源"
            continue
        assert adapter.case_sources, f"{agent_id} 未声明产片源"


def test_prediction_adapter_fields() -> None:
    """Spec C §4.1：prediction 走验证驱动迭代（ground_truth_kind=verification）。"""
    adapter = get_adapter("prediction")
    assert adapter.module_path == "aistock_agent.domain.prediction.prediction_service"
    assert adapter.run_entry == "predict_from_trace"
    assert adapter.ground_truth_kind == "verification"
    assert set(adapter.data_deps) == {"market"}
    assert adapter.case_sources == (CaseSourceSpec("prediction_verified_scan"),)
