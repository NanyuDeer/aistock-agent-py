from aistock_agent.agents.workers.review import attach_review_lineage
from aistock_agent.domain.prediction.prediction_service import attach_prediction_lineage
from aistock_agent.schemas.market_trace import MarketTraceResult
from aistock_agent.schemas.prediction import PredictionResult


def test_review_lineage() -> None:
    trace = MarketTraceResult.model_construct(confidence="high")
    attach_review_lineage(
        trace,
        "2026-11-30",
        parent_judgment_ids=["morning:2026-11-30"],
        parent_status="parent_missing",
    )
    assert trace.lineage is not None
    assert trace.lineage.judgment_id == "review:2026-11-30"
    assert trace.lineage.parent_judgment_ids == ["morning:2026-11-30"]
    assert trace.lineage.parent_status == "parent_missing"
    # 父缺失时不得声明 verify（关系由 relation_selector 确定性推导）。
    assert trace.lineage.relation is None
    assert trace.lineage.confidence == "high"


def test_market_prediction_lineage() -> None:
    prediction = PredictionResult.model_construct()
    attach_prediction_lineage(
        prediction,
        profile="prediction_market",
        report_date="2026-11-30",
        parent_judgment_ids=["review:2026-11-30"],
        relation="carry_forward",
    )
    assert prediction.lineage.judgment_id == "prediction:2026-11-30:market"


def test_sector_prediction_lineage() -> None:
    prediction = PredictionResult.model_construct()
    attach_prediction_lineage(
        prediction,
        profile="prediction_sector",
        report_date="2026-11-30",
        parent_judgment_ids=["sector_trace:2026-11-30:半导体"],
        relation="explain",
        scope="sector:半导体",
    )
    assert prediction.lineage.judgment_id == "prediction:2026-11-30:sector:半导体"
