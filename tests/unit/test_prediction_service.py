import json
from collections.abc import Callable
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import HumanMessage
from pydantic import ValidationError

from aistock_agent.config import settings
from aistock_agent.domain.prediction.prediction_service import (
    PredictionRunResult,
    TraceUnavailableError,
    _apply_confidence_cap,
    _build_prediction_input,
    _load_horizon_stats,
    corroborate_evidence,
    predict_from_trace,
    render_prediction_markdown,
    run_chat_prediction,
    run_predict,
    save_skipped_prediction,
)
from aistock_agent.schemas.lineage import JudgmentLineage
from aistock_agent.schemas.market_trace import (
    CandidateExplanation,
    MarketTraceResult,
    MarketTraceSnapshot,
    ReviewArtifact,
)
from aistock_agent.schemas.prediction import PredictionHorizon, PredictionResult


def _make_snapshot(trade_date="2026-08-10") -> MarketTraceSnapshot:
    return MarketTraceSnapshot(
        snapshot_id="snap-1",
        trade_date=trade_date,
        captured_at=date(2026, 8, 10),
        a_share={"indices": [], "sectors": {}},
        sources={},
        missing_fields=[],
        phenomenon_discovery={
            "status": "detected",
            "primary": {
                "kind": "broad_decline",
                "summary": "大盘普跌",
                "fact_ids": ["m1"],
                "tags": [],
                "severity": "high",
            },
            "concurrent_phenomena": [],
            "data_readiness": {
                "market_data": "complete",
                "attribution_inputs": "complete",
                "causal_evidence": "ready",
            },
            "diagnostics": [],
        },
    )


def _make_trace(attribution_status="confirmed") -> MarketTraceResult:
    # 动态档位（Task4）：大盘溯源候选恒含 4 类（review 固定），confirmed/hypothesis 态
    # 主因 = supported 候选。取 market_positioning_liquidity（资金面）→ sector_rotation
    # 白名单 {short, mid}，与 _VALID_LLM_JSON 两档形态自洽（mid 不被裁剪、不 degraded）。
    # insufficient 态无主因（不进预测门禁，gate_skipped）。
    has_primary = attribution_status in {"confirmed", "hypothesis"}
    return MarketTraceResult(
        schema_version="1.1",
        attribution_status=attribution_status,
        candidates=[
            CandidateExplanation(
                id="market_positioning_liquidity",
                category="market_positioning_liquidity",
                status="supported",
                verdict="资金与情绪主导短线走势，无中期基本面依据",
                chain=None,
                supporting_evidence_ids=["m1"],
                counter_evidence_ids=[],
            ),
        ]
        if has_primary
        else [],
        primary_chain_id="market_positioning_liquidity" if has_primary else None,
        alternative_chain_id=None,
        confidence="high" if attribution_status == "confirmed" else "low",
        unresolved_questions=[],
    )


_VALID_LLM_JSON = """{
  "schema_version": "3.0",
  "prediction_status": "confirmed",
  "horizons": [
    {"horizon": "short", "remaining_estimate": "1-3 日", "phase": "decaying",
     "direction": "bearish", "target": "上证指数", "metric_projection": "短期弱震荡",
     "confidence": "high"},
    {"horizon": "mid", "remaining_estimate": "2-4 周", "phase": "peaking",
     "direction": "bearish", "target": "上证指数", "metric_projection": "指数区间下移",
     "confidence": "medium"}
  ],
  "evolution_narrative": "短线已兑现大半，中线延续，长线回归",
  "risks": [{"factor": "政策对冲", "invalidation": "超预期政策落地则失效"}],
  "evidence_ids": ["m1"],
  "attribution_summary": "利空影响短线衰减、中线延续"
}"""


@pytest.mark.asyncio
async def test_run_predict_returns_run_result_with_due_dates():
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert isinstance(result, PredictionRunResult)
    assert result.status == "ok"
    assert result.prediction is not None
    assert result.prediction.prediction_status == "confirmed"
    # 2026-08-10(周一) + 5 交易日 = 2026-08-17；+20 交易日跨周末
    assert result.due_dates["short"] == date(2026, 8, 17).isoformat()
    assert len(result.due_dates) == 2


@pytest.mark.asyncio
async def test_run_predict_gate_skipped_on_insufficient_attribution():
    result = await run_predict(_make_trace("insufficient"), _make_snapshot())
    assert result.status == "gate_skipped"
    assert result.prediction is None
    assert result.reason == "attribution_status=insufficient"


@pytest.mark.asyncio
async def test_run_predict_filters_unknown_evidence(capsys):
    """P1-1：证据 ID 幻觉被过滤而非一票否决——预测仍产出，只保留 allowed 子集并告警。"""
    bad = _VALID_LLM_JSON.replace('"m1"', '"m1", "made-up-id"')
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=bad)
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert isinstance(result, PredictionRunResult)
    assert result.status == "ok"
    assert result.prediction is not None
    assert result.prediction.evidence_ids == ["m1"]  # 只保留 allowed 子集
    assert "prediction.evidence_filtered" in capsys.readouterr().out  # 告警频率可观察


@pytest.mark.asyncio
async def test_run_predict_out_of_range_marks_approximate():
    """越年覆盖（chinese_calendar.is_workday 抛 NotImplementedError）→ due date 照常按
    「周末+已发布节假日(HOLIDAYS_EXTRA)」近似计算，档位标 approximate，不再整条 skipped
    （逐档容错，P2 裁决：精确日历对低信噪比验证无统计增益，越年显式标注优于停产）。"""
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.chinese_calendar.is_workday",
        side_effect=NotImplementedError("no holiday data for 2027"),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
            result = await run_predict(_make_trace(), _make_snapshot())
    assert result.status == "ok"
    assert result.prediction is not None
    # due date 照常产出（add_trading_days 内部 is_trading_day 对越年走周末+补充表兜底，不抛）
    assert result.due_dates["short"] == date(2026, 8, 17).isoformat()
    assert len(result.due_dates) == 2
    # 越年档显式标记近似（不再静默、也不再整条失败）
    assert result.approximate_horizons == ["short", "mid"]


@pytest.mark.asyncio
async def test_run_predict_partial_out_of_range_marks_only_that_horizon(monkeypatch):
    """部分档越年：仅越年档标 approximate，其余档精确（逐档容错，不整条失败）。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    real_add = ps.add_trading_days

    def _fake(d: date, n: int) -> date:
        if n == 20:  # mid 档偏移 → 2027 越年
            return date(2027, 2, 5)
        return real_add(d, n)

    monkeypatch.setattr("aistock_agent.domain.prediction.prediction_service.add_trading_days", _fake)
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert result.status == "ok"
    assert result.prediction is not None
    assert result.due_dates["short"] == date(2026, 8, 17).isoformat()  # short 精确
    assert result.due_dates["mid"] == "2027-02-05"  # mid 近似但照常产出
    assert result.approximate_horizons == ["mid"]


@pytest.mark.asyncio
async def test_run_predict_calendar_coverage_guard_allows_when_holidays_extra(monkeypatch):
    """越年放行：配置 HOLIDAYS_EXTRA 补充节假日表后，is_workday 抛 NotImplementedError
    （due date 超 2004-2026）不再失败——add_trading_days 已消费补充表，到期日精确。"""
    monkeypatch.setattr(settings, "holidays_extra", ["2027-01-01", "2027-10-01"])
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service.chinese_calendar.is_workday",
        side_effect=NotImplementedError("no holiday data for 2027"),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
            result = await run_predict(_make_trace(), _make_snapshot())
    assert result.status == "ok"


@pytest.mark.asyncio
async def test_run_predict_reraises_unexpected_errors():
    """未预期异常（非 LLM/parse 等已分类状态）→ logger.error + 重新抛出，不静默吞 bug。"""
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    with patch(
        "aistock_agent.domain.prediction.prediction_service._compute_due_dates",
        side_effect=RuntimeError("unexpected boom"),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
            with pytest.raises(RuntimeError, match="unexpected boom"):
                await run_predict(_make_trace(), _make_snapshot())


@pytest.mark.asyncio
async def test_run_predict_injects_missing_schema_version():
    """Bug A 双保险：LLM 缺 schema_version → 注入 3.0 后校验通过（834ddf9 之外再兜底）。"""
    bad = _VALID_LLM_JSON.replace('  "schema_version": "3.0",\n', "")
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=bad)
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert isinstance(result, PredictionRunResult)
    assert result.status == "ok"
    assert result.prediction is not None
    assert result.prediction.schema_version == "3.0"


@pytest.mark.asyncio
async def test_run_predict_drops_extra_keys():
    """P1-2：LLM 输出 thinking/analysis 等多余键 → 剔除后校验通过（extra=forbid 不再炸）。"""
    extra = _VALID_LLM_JSON.replace(
        '  "schema_version": "3.0",\n',
        '  "schema_version": "3.0",\n  "thinking": "先分析再输出",\n  "analysis": {"a": 1},\n',
    )
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=extra)
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert isinstance(result, PredictionRunResult)
    assert result.status == "ok"
    assert result.prediction is not None
    assert result.prediction.prediction_status == "confirmed"


@pytest.mark.asyncio
async def test_run_predict_extracts_json_from_fence_and_prefix():
    """LLM 输出带 ```json 围栏或前缀文本 → 仍提取成功。"""
    for raw in (
        "```json\n" + _VALID_LLM_JSON + "\n```",
        "好的，以下是预测结果：\n" + _VALID_LLM_JSON,
    ):
        llm = AsyncMock()
        llm.ainvoke.return_value = AsyncMock(content=raw)
        with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
            result = await run_predict(_make_trace(), _make_snapshot())
        assert isinstance(result, PredictionRunResult)
        assert result.status == "ok"
        assert result.prediction is not None
        assert result.prediction.prediction_status == "confirmed"


@pytest.mark.asyncio
async def test_run_predict_pure_text_returns_parse_failed():
    """LLM 输出完全非法（纯文本）→ status=parse_failed（失败原因可区分，非 None）。"""
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content="抱歉，我无法生成预测。")
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert result.status == "parse_failed"
    assert result.prediction is None


@pytest.mark.asyncio
async def test_run_predict_llm_failed_on_llm_error():
    llm = AsyncMock()
    llm.ainvoke.side_effect = RuntimeError("llm down")
    with patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm):
        result = await run_predict(_make_trace(), _make_snapshot())
    assert result.status == "llm_failed"
    assert result.prediction is None
    assert "llm down" in result.reason


# ---------- predict_from_trace（独立入口：缓存直读 → DB 重建 → run_predict → 落库） ----------


def test_build_prediction_input_a_share_indexes_block_not_empty():
    """快照真实键为 a_share.indexes → prompt 输入 a_share.indices 块非空。

    旧实现只读 a_share["indices"]（生产快照不存在该键）→ 指数事实整块为 None，
    LLM 拿不到大盘指数背景。key 名保持输出侧契约不变（indices）。
    """
    snapshot = _make_snapshot()
    snapshot.a_share = {
        "indexes": {
            "SH000001": {
                "ts_code": "000001.SH",
                "name": "上证指数",
                "close": 3200.0,
                "change_pct": -0.9,
            }
        },
        "sectors": {"top_losers": [{"name": "半导体"}]},
    }
    prompt_input = _build_prediction_input(_make_trace(), snapshot)
    a_share_input = prompt_input["a_share"]
    assert isinstance(a_share_input, dict)
    assert a_share_input["indices"]  # 非空（此前恒 None）
    assert a_share_input["sectors"] == {"top_losers": [{"name": "半导体"}]}


def test_build_prediction_input_a_share_indices_legacy_key_compatible():
    """向后兼容：快照用旧键 indices 时仍原样透传。"""
    snapshot = _make_snapshot()
    snapshot.a_share = {"indices": [{"name": "上证指数", "change_pct": -0.9}], "sectors": {}}
    prompt_input = _build_prediction_input(_make_trace(), snapshot)
    a_share_input = prompt_input["a_share"]
    assert isinstance(a_share_input, dict)
    assert a_share_input["indices"] == [{"name": "上证指数", "change_pct": -0.9}]


def _make_review_artifact_dict(trade_date="2026-08-10") -> dict[str, object]:
    """构造合法 ReviewArtifact 的 dict 表示（对齐 set_cached_review 缓存内容）。"""
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=_make_snapshot(trade_date),
        trace=_make_trace(),
        markdown="# md",
        trace_summary="sum",
        sectors=[],
    )
    return artifact.model_dump(mode="json")


def _make_db_report_dict(trade_date="2026-08-10") -> dict[str, object]:
    """构造 DB 落库 report dict（对齐 _build_review_report 的 content.market_trace 结构）。"""
    return {
        "content": {
            "market_trace": {
                "snapshot": _make_snapshot(trade_date).model_dump(mode="json"),
                "trace": _make_trace().model_dump(mode="json"),
            }
        }
    }


def _make_ok_llm() -> AsyncMock:
    llm = AsyncMock()
    llm.ainvoke.return_value = AsyncMock(content=_VALID_LLM_JSON)
    return llm


@pytest.mark.asyncio
async def test_predict_from_trace_cache_hit_persists_ok():
    """缓存直读路径：合法 artifact → run_predict ok → save_prediction 被调且 payload 正确。"""
    llm = _make_ok_llm()
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=_make_review_artifact_dict()),
    ) as mock_cache:
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.get_analysis_report = AsyncMock()
            mock_api.save_prediction = AsyncMock(return_value={"id": 1})
            with patch(
                "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
            ):
                result, record = await predict_from_trace("trace-1", "2026-08-10")
    mock_cache.assert_awaited_once_with("2026-08-10")
    mock_api.get_analysis_report.assert_not_awaited()  # 缓存命中不查 DB
    assert result.status == "ok"
    assert record == {"id": 1}
    payload = mock_api.save_prediction.await_args.args[0]
    assert payload["source_type"] == "market_trace"
    assert payload["source_id"] == "review:2026-08-10"
    assert payload["schema_version"] == "3.0"
    assert payload["prediction"]["prediction_status"] == "confirmed"
    assert payload["due_dates"]["short"] == "2026-08-17"
    assert "status" not in payload  # ok 不传 status，Node 默认 pending
    assert "due_dates_approximate" not in payload  # 全精确档不携带标记键（向后兼容）


@pytest.mark.asyncio
async def test_predict_from_trace_market_parent_requires_review_judgment_id():
    """规则 16：review artifact 带规范 judgment_id 才引用父；缺失标 parent_missing。"""
    llm = _make_ok_llm()
    artifact = _make_review_artifact_dict()
    artifact["trace"]["lineage"] = JudgmentLineage(
        judgment_id="review:2026-08-10",
        profile="review",
        trade_date="2026-08-10",
    ).model_dump(mode="json")
    with (
        patch(
            "aistock_agent.domain.prediction.prediction_service.get_cached_review",
            AsyncMock(return_value=artifact),
        ),
        patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api,
        patch(
            "aistock_agent.domain.prediction.prediction_service.get_deep_think",
            return_value=llm,
        ),
    ):
        mock_api.get_analysis_report = AsyncMock()
        mock_api.save_prediction = AsyncMock(return_value={"id": 1})
        await predict_from_trace("trace-1", "2026-08-10")

    lineage = mock_api.save_prediction.await_args.args[0]["prediction"]["lineage"]
    assert lineage["parent_judgment_ids"] == ["review:2026-08-10"]
    assert lineage["parent_status"] == "ok"
    assert lineage["relation"] == "carry_forward"


@pytest.mark.asyncio
async def test_predict_from_trace_market_parent_missing_without_review_lineage():
    llm = _make_ok_llm()
    with (
        patch(
            "aistock_agent.domain.prediction.prediction_service.get_cached_review",
            AsyncMock(return_value=_make_review_artifact_dict()),
        ),
        patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api,
        patch(
            "aistock_agent.domain.prediction.prediction_service.get_deep_think",
            return_value=llm,
        ),
    ):
        mock_api.get_analysis_report = AsyncMock()
        mock_api.save_prediction = AsyncMock(return_value={"id": 1})
        await predict_from_trace("trace-1", "2026-08-10")

    lineage = mock_api.save_prediction.await_args.args[0]["prediction"]["lineage"]
    assert lineage["parent_judgment_ids"] == []
    assert lineage["parent_status"] == "parent_missing"
    assert lineage["relation"] is None


@pytest.mark.asyncio
async def test_predict_from_trace_ok_carries_approximate_horizons():
    """ok 且存在近似档 → payload 携带 due_dates_approximate（Node 合并进 prediction jsonb）。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    real_add = ps.add_trading_days

    def _fake(d: date, n: int) -> date:
        if n == 20:  # mid 档偏移 → 2027 越年
            return date(2027, 2, 5)
        return real_add(d, n)

    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=_make_review_artifact_dict()),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.get_analysis_report = AsyncMock()
            mock_api.save_prediction = AsyncMock(return_value={"id": 5})
            with patch(
                "aistock_agent.domain.prediction.prediction_service.add_trading_days", _fake
            ):
                with patch(
                    "aistock_agent.domain.prediction.prediction_service.get_deep_think",
                    return_value=_make_ok_llm(),
                ):
                    result, record = await predict_from_trace("trace-1", "2026-08-10")
    assert result.status == "ok"
    assert record == {"id": 5}
    payload = mock_api.save_prediction.await_args.args[0]
    assert payload["due_dates_approximate"] == ["mid"]
    assert payload["due_dates"]["mid"] == "2027-02-05"


@pytest.mark.asyncio
async def test_predict_from_trace_db_rebuild_path():
    """DB 重建路径：缓存未命中 → get_analysis_report 重建 trace/snapshot → run_predict 落库。"""
    llm = _make_ok_llm()
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=None),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.get_analysis_report = AsyncMock(return_value=_make_db_report_dict())
            mock_api.save_prediction = AsyncMock(return_value={"id": 2})
            with patch(
                "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
            ):
                result, record = await predict_from_trace("trace-1", "2026-08-10")
    mock_api.get_analysis_report.assert_awaited_once_with("review", "2026-08-10")
    assert result.status == "ok"
    assert record == {"id": 2}
    payload = mock_api.save_prediction.await_args.args[0]
    assert payload["source_id"] == "review:2026-08-10"


@pytest.mark.asyncio
async def test_predict_from_trace_trade_date_mismatch_raises():
    """trade_date 校验：snapshot.trade_date != 参数 trade_date → TraceUnavailableError。"""
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=_make_review_artifact_dict(trade_date="2026-08-09")),
    ):
        with pytest.raises(TraceUnavailableError, match="trade_date"):
            await predict_from_trace("trace-1", "2026-08-10")


@pytest.mark.asyncio
async def test_predict_from_trace_both_sources_unavailable_raises():
    """两条读取链都失败（缓存 None + DB None）→ TraceUnavailableError。"""
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=None),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.get_analysis_report = AsyncMock(return_value=None)
            with pytest.raises(TraceUnavailableError, match="2026-08-10"):
                await predict_from_trace("trace-1", "2026-08-10")


@pytest.mark.asyncio
async def test_predict_from_trace_gate_skipped_persists_skipped():
    """gate_skipped → 落 skipped 记录：status=skipped、prediction.skip_reason、due_dates={}。"""
    artifact = ReviewArtifact(
        schema_version="1.1",
        snapshot=_make_snapshot(),
        trace=_make_trace("insufficient"),
        markdown="# md",
        trace_summary="sum",
        sectors=[],
    )
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=artifact.model_dump(mode="json")),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.save_prediction = AsyncMock(return_value={"id": 3})
            result, record = await predict_from_trace("trace-1", "2026-08-10")
    assert result.status == "gate_skipped"
    assert record == {"id": 3}
    payload = mock_api.save_prediction.await_args.args[0]
    assert payload["status"] == "skipped"
    assert payload["prediction"] == {"skip_reason": "attribution_status=insufficient"}
    assert payload["due_dates"] == {}
    assert payload["source_type"] == "market_trace"
    assert payload["source_id"] == "review:2026-08-10"
    assert payload["schema_version"] == "1.0"


@pytest.mark.asyncio
async def test_predict_from_trace_llm_failed_does_not_persist():
    """llm_failed → 瞬时失败不落库（由调用方决定重试），record=None。"""
    llm = AsyncMock()
    llm.ainvoke.side_effect = RuntimeError("llm down")
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_cached_review",
        AsyncMock(return_value=_make_review_artifact_dict()),
    ):
        with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
            mock_api.save_prediction = AsyncMock(return_value={"id": 4})
            with patch(
                "aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm
            ):
                result, record = await predict_from_trace("trace-1", "2026-08-10")
    assert result.status == "llm_failed"
    assert record is None
    mock_api.save_prediction.assert_not_awaited()


@pytest.mark.asyncio
async def test_predict_from_trace_replay_branch(monkeypatch):
    """P4：REPLAY_CASE_ID 存在 → 顶部转调 _replay_predict_from_case，从 case meta
    重建输入、并入验证反馈，且不落库（record=None）。

    验证：
    - run_predict 被调且 replay_context 含 replay/recorded_prediction/
      verification_feedback/target（验证反哺注入）；
    - node_api.save_prediction 不被调（回放只读）；
    - 返回 (result, None)。
    """
    case = {
        "case_id": "case_p4_replay",
        "meta": {
            "target": "600519.SH",
            "trade_date": "2026-08-12",
            "prediction": {"schema_version": "3.0", "prediction_status": "confirmed"},
            "verification": {
                "short": {
                    "result": "hit", "horizon": "short", "actual": "+1.5%",
                    "grade": "hit", "condition_met": True,
                }
            },
        },
    }
    fake_run = AsyncMock(return_value=PredictionRunResult(
        status="ok",
        prediction=PredictionResult(
            schema_version="3.0",
            prediction_status="confirmed",
            horizons=[PredictionHorizon(
                horizon="short", remaining_estimate="1-3日", phase="decaying",
                direction="bullish", target="600519.SH", metric_projection="+2%",
                confidence="high",
            )],
            evolution_narrative="延续", risks=[], evidence_ids=[],
        ),
        due_dates={"short": "2026-08-17"},
    ))
    monkeypatch.setenv("REPLAY_CASE_ID", "case_p4_replay")
    with patch(
        "aistock_agent.iterate.case_builder.load_case", return_value=case
    ), patch(
        "aistock_agent.domain.prediction.prediction_service.run_predict", new=fake_run
    ) as mocked_run, patch(
        "aistock_agent.domain.prediction.prediction_service.node_api"
    ) as mock_api:
        mock_api.save_prediction = AsyncMock()
        result, record = await predict_from_trace("trace-1", "2026-08-12")

    mocked_run.assert_awaited_once()
    rc = mocked_run.await_args.kwargs["replay_context"]
    assert rc["replay"] is True
    assert rc["recorded_prediction"]["prediction_status"] == "confirmed"
    assert rc["verification_feedback"][0]["result"] == "hit"
    assert rc["target"] == "600519.SH"
    assert result.status == "ok"
    assert record is None
    mock_api.save_prediction.assert_not_awaited()  # 回放只读不落库


@pytest.mark.asyncio
async def test_predict_from_trace_replay_trade_date_mismatch(monkeypatch):
    """P4：回放 case.meta.trade_date 与参数 trade_date 不一致 → TraceUnavailableError
    （防旧切片误用，对齐非回放路径的 snapshot.trade_date 校验先例）。"""
    monkeypatch.setenv("REPLAY_CASE_ID", "case_p4_replay")
    case = {
        "case_id": "case_p4_replay",
        "meta": {
            "target": "600519.SH",
            "trade_date": "2026-08-12",
            "prediction": {},
            "verification": {},
        },
    }
    with patch(
        "aistock_agent.iterate.case_builder.load_case", return_value=case
    ), patch(
        "aistock_agent.domain.prediction.prediction_service.run_predict", new=AsyncMock()
    ) as mocked_run:
        with pytest.raises(TraceUnavailableError, match="replay case meta trade_date"):
            await predict_from_trace("trace-1", "2026-08-13")
    mocked_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_skipped_prediction_payload():
    """save_skipped_prediction：独立导出的 skipped 落库辅助（供 TraceUnavailableError 场景）。"""
    with patch("aistock_agent.domain.prediction.prediction_service.node_api") as mock_api:
        mock_api.save_prediction = AsyncMock(return_value={"id": 9})
        record = await save_skipped_prediction("review:2026-08-10", "no trace available")
    assert record == {"id": 9}
    payload = mock_api.save_prediction.await_args.args[0]
    assert payload["status"] == "skipped"
    assert payload["prediction"] == {"skip_reason": "no trace available"}
    assert payload["due_dates"] == {}
    assert payload["schema_version"] == "1.0"


def test_render_prediction_markdown():
    from aistock_agent.schemas.prediction import (
        PredictionHorizon,
        PredictionResult,
        PredictionRisk,
    )

    prediction = PredictionResult(
        schema_version="3.0",
        prediction_status="confirmed",
        horizons=[PredictionHorizon(
            horizon="mid",
            remaining_estimate="2-4 周",
            phase="peaking",
            direction="bullish",
            target="上证指数",
            metric_projection="上证指数维持 3500-3600 区间",
            confidence="medium",
        )],
        evolution_narrative="中线延续",
        risks=[PredictionRisk(factor="政策转向", invalidation="宽松转紧失效")],
        evidence_ids=["m1"],
        attribution_summary="政策利好传导 2-4 周",
    )
    md = render_prediction_markdown(prediction)
    assert "## 影响持续性预判" in md
    assert "中线(1-4周)" in md
    assert "政策转向" in md
    assert "- 演化路径：中线延续" in md


def test_render_prediction_markdown_uses_evolution_steps_when_present():
    # B2 结构化演化路径：有 evolution_steps 时逐条渲染，不再整段输出 narrative
    from aistock_agent.schemas.prediction import (
        EvolutionStep,
        PredictionHorizon,
        PredictionResult,
    )

    prediction = PredictionResult(
        schema_version="3.0",
        prediction_status="confirmed",
        horizons=[PredictionHorizon(
            horizon="short",
            remaining_estimate="1-3 日",
            phase="decaying",
            direction="bearish",
            target="上证指数",
            metric_projection="短线弱势震荡",
            confidence="high",
        )],
        evolution_narrative="短线情绪宣泄后，市场转向关注财政补贴",
        evolution_steps=[
            EvolutionStep(label="短线", text="情绪宣泄后弱势震荡"),
            EvolutionStep(label="中线", text="市场转向关注财政补贴实际到账"),
        ],
        risks=[],
        evidence_ids=["m1"],
    )
    md = render_prediction_markdown(prediction)
    assert "## 影响持续性预判" in md
    assert "短线：情绪宣泄后弱势震荡" in md
    assert "中线：市场转向关注财政补贴实际到账" in md
    assert "- 演化路径：短线情绪宣泄后" not in md


# ---------- run_chat_prediction（Phase 4-1 对话内预测，无溯源入口） ----------


def _make_chat_snapshot(**overrides: object) -> dict:
    """对话内预测输入快照（quote/flow 对齐 stock_snapshot/capital_flow raw 结构）。"""
    snapshot = {
        "symbol": "600519",
        "trade_date": "2026-08-10",
        "quote": {"name": "贵州茅台", "price": 1500.0, "change_pct": 2.5},
        "flow": {"main_in": 120000000.0, "main_out": 80000000.0, "net_amount": 40000000.0},
    }
    snapshot.update(overrides)
    return snapshot


def _make_chat_llm(
    prediction: PredictionResult | None = None,
    *,
    side_effect: Callable[[object], object] | Exception | None = None,
) -> tuple[MagicMock, AsyncMock]:
    """构造新调用链 mock（对齐 test_qa_router 手法）：get_quick_think 工厂 →
    with_chat_structured_output(json_mode) → structured.ainvoke 直接产出已解析的
    PredictionResult，或按 side_effect 抛异常（如 pydantic ValidationError）。
    """
    llm = MagicMock()
    structured_ainvoke = AsyncMock()
    structured_ainvoke.return_value = prediction
    if side_effect is not None:
        structured_ainvoke.side_effect = side_effect
    llm.with_structured_output = MagicMock(
        return_value=MagicMock(ainvoke=structured_ainvoke)
    )
    return llm, structured_ainvoke


def _chat_prediction(text: str) -> PredictionResult:
    """把合法 LLM 输出文本解析为 PredictionResult（结构化输出返回对象而非文本）。"""
    return PredictionResult.model_validate_json(text)


@pytest.mark.asyncio
async def test_chat_prediction_hard_validation_redacts_absolute_point():
    """P0-3：chat 输出含绝对点位（如'上证指数维持 3500-3600 区间'）→ 剥离 + 独立日志，不静默。"""
    from aistock_agent.domain.prediction.prediction_service import _contains_absolute_point

    assert _contains_absolute_point("上证指数维持 3500-3600 区间") is True
    assert _contains_absolute_point("涨至 10.5 元") is True
    assert _contains_absolute_point("围绕当前价位窄幅整理") is False
    assert _contains_absolute_point("涨幅 20%，成交放大") is False  # 不误杀相对/涨幅描述
    # D5：裸数字点位补丁——无动词/区间/元后缀的绝对点位也要拦截
    assert _contains_absolute_point("目标点位 12000") is True
    assert _contains_absolute_point("上证指数 12000") is True
    assert _contains_absolute_point("成交额达 1000 亿") is False  # D5：量词描述不误杀

    # 端到端：构造含点位的 LLM 输出 → run_chat_prediction 返回剥离后结果
    snapshot = {"symbol": "600519", "trade_date": "2026-08-14", "quote": {"price": 1400}}
    prediction = PredictionResult(
        schema_version="3.0",   # D6：与 schema_version 升 3.0 同步（H3 版本分桶）
        prediction_status="hypothesis",
        horizons=[{"horizon": "short", "remaining_estimate": "1-2周", "phase": "peaking",
                   "direction": "bullish", "target": "上证指数",
                   "metric_projection": "上证指数维持 3500-3600 区间",
                   "confidence": "medium"}],
        evolution_narrative="短线情绪延续，上证指数看至 3600 点。",
        evolution_steps=[],
        risks=[{"factor": "政策", "invalidation": "不及预期"}],
        evidence_ids=["quote:600519"],
    )
    with (
        patch("aistock_agent.domain.prediction.prediction_service.get_quick_think"),
        patch(
            "aistock_agent.domain.prediction.prediction_service.with_chat_structured_output"
        ) as structured,
    ):
        structured.return_value.ainvoke = AsyncMock(return_value=prediction)
        result = await run_chat_prediction(snapshot, [], {"question": "大盘会涨到哪"})
    assert result is not None
    assert "3500" not in result.horizons[0].metric_projection
    assert "3600" not in result.evolution_narrative


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "snapshot_kwargs",
    [
        {"quote": {}},
        {"quote": None},
        {"trade_date": ""},
        {"trade_date": "not-a-date"},
    ],
)
async def test_run_chat_prediction_gate_returns_none_on_missing_key_fields(snapshot_kwargs):
    """门禁：快照缺行情关键字段（quote 非空、trade_date 可解析）→ None 不调 LLM。

    flow 为可选（指数无个股资金流属"不适用"而非"缺失"），不再构成门禁字段。
    """
    llm, structured_ainvoke = _make_chat_llm()
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(**snapshot_kwargs), [], {})
    assert result is None
    structured_ainvoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_chat_prediction_without_flow_passes_gate():
    """指数快照（仅 quote、无 flow）→ 门禁通过、LLM 被调用、evidence 集合不含 flow id。"""
    llm, structured_ainvoke = _make_chat_llm(
        prediction=_chat_prediction(_VALID_LLM_JSON.replace('"m1"', '"quote:000001"'))
    )
    snapshot = _make_chat_snapshot(symbol="000001")
    snapshot.pop("flow", None)
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(snapshot, [], {})
    assert result is not None
    assert result.prediction_status == "hypothesis"
    assert result.evidence_ids == ["quote:000001"]
    structured_ainvoke.assert_awaited()
    prompt_input = json.loads(structured_ainvoke.await_args.args[0][1].content)
    assert "capital_flow" not in prompt_input  # 指数无个股资金流 → LLM 输入不含 capital_flow 块


@pytest.mark.asyncio
async def test_run_chat_prediction_empty_flow_treated_as_absent():
    """flow 存在但为空 dict → 视同缺失（指数场景），门禁通过不降级。"""
    llm, _ = _make_chat_llm(
        prediction=_chat_prediction(_VALID_LLM_JSON.replace('"m1"', '"quote:600519"'))
    )
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(flow={}), [], {})
    assert result is not None
    assert result.prediction_status == "hypothesis"


@pytest.mark.asyncio
async def test_run_chat_prediction_forces_hypothesis_status():
    """后处理强制 hypothesis：LLM 输出 confirmed 也降为 hypothesis（无溯源链不得 confirmed）。"""
    llm, _ = _make_chat_llm(prediction=_chat_prediction(_VALID_LLM_JSON))  # status=confirmed
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(), [], {})
    assert result is not None
    assert result.prediction_status == "hypothesis"


@pytest.mark.asyncio
async def test_run_chat_prediction_filters_evidence_ids_to_input_items():
    """evidence_ids 只取输入快照/新闻存在项：编造 id 被过滤，不抛错（run_predict 是 raise）。"""
    chat_json = _VALID_LLM_JSON.replace(
        '"m1"', '"quote:600519", "flow:600519", "news:1", "made-up-id"'
    )
    llm, _ = _make_chat_llm(prediction=_chat_prediction(chat_json))
    news = [{"evidence_id": "news:1", "title": "贵州茅台提价公告"}]
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(), news, {})
    assert result is not None
    assert result.evidence_ids == ["quote:600519", "flow:600519", "news:1"]


@pytest.mark.asyncio
async def test_run_chat_prediction_missing_schema_version_degrades():
    """LLM 输出缺 schema_version → 结构化解析抛 ValidationError → 返回 None（永不 500）。

    Phase 4-1 冒烟实测根因：PREDICTION_CHAT_PROMPT 未要求输出 schema_version，
    而 PredictionResult.schema_version 是必填 Literal["3.0"] → 线上恒降级。
    本测试锁定新调用链（json_mode 结构化输出）的降级语义：缺字段走异常 → None，
    skill 层落到 degraded 提示而非 500。
    """
    bad_json = _VALID_LLM_JSON.replace('  "schema_version": "3.0",\n', "")
    with pytest.raises(ValidationError):
        PredictionResult.model_validate_json(bad_json)  # 夹具自证：缺 schema_version 必校验失败

    async def _structured_validate(_messages: object) -> PredictionResult:
        # 模拟 with_structured_output(json_mode) 内部 pydantic 校验：LLM 文本缺字段
        return PredictionResult.model_validate_json(bad_json)

    llm, _ = _make_chat_llm(side_effect=_structured_validate)
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(), [], {})
    assert result is None


@pytest.mark.asyncio
async def test_run_chat_prediction_falls_back_on_llm_error():
    """LLM 失败 → None（'永不 500'铁律，与 run_predict 一致）。"""
    llm, _ = _make_chat_llm(side_effect=RuntimeError("llm down"))
    with patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm):
        result = await run_chat_prediction(_make_chat_snapshot(), [], {})
    assert result is None


@pytest.mark.asyncio
async def test_run_chat_prediction_restores_due_dates_and_persists(monkeypatch):
    """方案A（Spec A §4.2/§9-2）：恢复 _compute_due_dates 到期日计算，并落库 prediction_records。

    _VALID_LLM_JSON 的 horizons[0].target=上证指数（index）→ 分流 status=pending 纳入
    16:00 到期验证（非 stock skipped）。
    """
    called: list[object] = []
    monkeypatch.setattr(
        "aistock_agent.domain.prediction.prediction_service._compute_due_dates",
        lambda *a, **k: (called.append(1), ({"short": "2026-09-08"}, []))[1],
    )
    saved: dict[str, object] = {}

    async def _fake_save(_self, payload: dict[str, object]) -> dict[str, object]:
        saved.update(payload)
        return {"id": 1, **payload}

    # 必须 patch 类方法：实例属性还原会在 node_api 单例上留下遮蔽类属性的实例属性（污染回放隔离）
    monkeypatch.setattr(
        "aistock_agent.tools.data.data_client.NodeApiClient.save_prediction", _fake_save
    )
    llm, structured_ainvoke = _make_chat_llm(prediction=_chat_prediction(_VALID_LLM_JSON))
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm
    ):
        result = await run_chat_prediction(_make_chat_snapshot(), [], {})
    assert result is not None
    assert result.prediction_status == "hypothesis"
    structured_ainvoke.assert_awaited()
    assert len(called) == 1  # 到期日计算已恢复
    assert saved["source_type"] == "chat_prediction"
    assert saved["due_dates"] == {"short": "2026-09-08"}
    assert "status" not in saved  # index target → pending（不显式打 skipped）


@pytest.mark.asyncio
async def test_run_chat_prediction_stock_target_routed_to_pending(monkeypatch):
    """方案A（Spec A §4.2/§11，2026-09-02）：个股 target → status=pending 纳入 16:00 到期验证。

    Spec B 个股数据源已接入（验证器支持 6 位裸码/带后缀 ts_code），不再分流 skipped；
    个股对话预判成为个股验证/迭代的即时样本源。
    """
    monkeypatch.setattr(
        "aistock_agent.domain.prediction.prediction_service._compute_due_dates",
        lambda *a, **k: ({"short": "2026-09-08"}, []),
    )
    saved: dict[str, object] = {}

    async def _fake_save(_self, payload: dict[str, object]) -> dict[str, object]:
        saved.update(payload)
        return {"id": 1, **payload}

    monkeypatch.setattr(
        "aistock_agent.tools.data.data_client.NodeApiClient.save_prediction", _fake_save
    )
    llm, structured_ainvoke = _make_chat_llm(
        prediction=PredictionResult(
            schema_version="3.0",
            prediction_status="hypothesis",
            horizons=[{"horizon": "short", "remaining_estimate": "1-2周", "phase": "peaking",
                       "direction": "bullish", "target": "600519",
                       "metric_projection": "相对现价区间波动", "confidence": "medium"}],
            evolution_narrative="短线情绪延续",
            evolution_steps=[{"label": "短线", "text": "情绪延续"}],
            risks=[],
            evidence_ids=["quote:600519"],
        )
    )
    with patch(
        "aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm
    ):
        result = await run_chat_prediction(_make_chat_snapshot(), [], {})
    assert result is not None
    # stock target → pending（不显式打 skipped，验证器已支持个股）
    assert "status" not in saved
    assert "skip_reason" not in saved["prediction"]


# ---------- A3 确定性钳制：_apply_confidence_cap（confidence_source 接线） ----------


def test_apply_cap_short_capped_when_bucket_loses():
    stats = {
        "short": (
            {"n": 40, "hits": 10, "hit_rate": 0.25, "ci": (0.13, 0.41)},
            {"n": 40, "hits": 24, "hit_rate": 0.60},
        )
    }
    conf, source = _apply_confidence_cap("short", "high", stats, mid_enabled=False)
    assert conf == "medium"
    assert source == "deterministic"


def test_apply_cap_keeps_llm_when_bucket_wins():
    stats = {
        "short": (
            {"n": 40, "hits": 28, "hit_rate": 0.7, "ci": (0.54, 0.82)},
            {"n": 40, "hits": 20, "hit_rate": 0.5},
        )
    }
    conf, source = _apply_confidence_cap("short", "high", stats, mid_enabled=False)
    assert conf == "high"
    assert source == "llm"


def test_apply_cap_mid_disabled_keeps_llm():
    conf, source = _apply_confidence_cap("mid", "high", None, mid_enabled=False)
    assert conf == "high"
    assert source == "llm"


def test_apply_cap_long_never_capped():
    conf, source = _apply_confidence_cap("long", "high", None, mid_enabled=False)
    assert conf == "high"
    assert source == "llm"


# ---------- A3 per-horizon 聚合：_load_horizon_stats（Task 3） ----------


def _entry(result, baseline=None):
    # 对齐验证器真实回写结构：methodology_version=4.0 是 hit_rate_summary /
    # baseline_neutral_summary 的过滤前提（缺失会被整体过滤为 n=0，fixture 偏差已修正）
    e = {"methodology_version": "4.0", "result": result}
    if baseline is not None:
        e["baseline_neutral"] = baseline
    return e


def test_load_horizon_stats_groups_by_horizon_and_excludes_early_exit():
    records = [
        {
            "id": "p1",
            "horizons": {"short": {}, "mid": {}, "long": {}},
            "verification": {
                "short": _entry("hit", True),
                "mid": _entry("miss", False),
                "long": {"early_exit": {"state": "armed"}},  # 无 result，应剔除
            },
        },
    ]
    stats = _load_horizon_stats(records)
    assert "short" in stats and "mid" in stats
    assert "long" not in stats  # early_exit-only 不参与统计
    assert stats["short"][0]["n"] == 1
    assert stats["short"][0]["hits"] == 1
    assert stats["short"][1]["hit_rate"] == 1.0  # baseline_neutral=True → baseline 命中


def test_load_horizon_stats_empty_records():
    assert _load_horizon_stats([]) == {}


# ---------- A2 独立源冲突检测：corroborate_evidence（Task 6） ----------


def test_corroborated_two_channels_with_non_price():
    out = corroborate_evidence(
        quote_dir=1, flow_dir=1, news_dirs=[], direction="bullish",
    )
    assert out["verdict"] == "corroborated"
    assert out["independent_sources"] == 2
    assert out["non_price_sources"] == 1


def test_insufficient_single_price_source_only():
    out = corroborate_evidence(quote_dir=1, flow_dir=None, news_dirs=[], direction="bullish")
    assert out["verdict"] == "insufficient"
    assert out["non_price_sources"] == 0


def test_zero_sources_insufficient_no_conflict():
    out = corroborate_evidence(
        quote_dir=None, flow_dir=None, news_dirs=[], direction="bullish",
    )
    assert out["verdict"] == "insufficient"
    assert out["conflict"] is False


def test_conflict_when_price_opposes_direction():
    out = corroborate_evidence(
        quote_dir=-1, flow_dir=1, news_dirs=[], direction="bullish",
    )
    assert out["verdict"] == "conflicted"
    assert out["conflict"] is True


def test_news_majority_direction():
    out = corroborate_evidence(
        quote_dir=1, flow_dir=None, news_dirs=[1, 1, -1], direction="bullish",
    )
    assert out["verdict"] == "corroborated"


# ---------- A2 接线：run_chat_prediction 填充 evidence_corroboration（Task 7） ----------


@pytest.mark.asyncio
async def test_run_chat_prediction_fills_corroboration_without_touching_confidence():
    """A2 接线：LLM 返回后填充 evidence_corroboration，且 confidence 不被佐证信号覆盖。"""
    horizon = PredictionHorizon(
        horizon="short", remaining_estimate="2-4 周", phase="building",
        direction="bullish", target="上证指数", metric_projection="站上 4000",
        confidence="high",
    )
    result = PredictionResult(
        schema_version="3.0",
        prediction_status="hypothesis", horizons=[horizon],
        evolution_narrative="n", risks=[], evidence_ids=["e1"],
    )
    llm, _ = _make_chat_llm(prediction=result)
    with (
        patch("aistock_agent.domain.prediction.prediction_service.get_quick_think", return_value=llm),
        patch("aistock_agent.domain.prediction.prediction_service._corroboration_inputs",
              return_value=(1, 1, [])),
    ):
        out = await run_chat_prediction(
            {"symbol": "600519", "trade_date": "2026-08-14", "quote": {"price": 1400}},
            [], {},
        )
    assert out is not None
    assert out.evidence_corroboration is not None
    assert out.horizons[0].confidence == "high"  # 佐证信号不覆盖 confidence


# ---------- Spec B P5：预判产出方绑定（验证画像并入 chat LLM 输入） ----------


@pytest.mark.asyncio
async def test_enrich_chat_input_with_profile_adds_profile_block():
    """Spec B §4.3：symbol 可解析 → read_validation_profile 结果经 enrich 并入输入。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    base = {"input_mode": "snapshot_driven", "symbol": "600519"}
    with (
        patch("aistock_agent.skills.prediction_validation.read_validation_profile",
              new=AsyncMock(return_value={
                  "target": "600519.SH", "n": 40, "hit_rate": 0.25,
                  "sufficient_sample": True, "condition_met_rate": None},
              )) as rp,
    ):
        out = await ps._enrich_chat_input_with_profile(base, "600519")
    assert "validation_profile" in out
    vp = out["validation_profile"]
    assert vp["target"] == "600519.SH" and vp["hit_rate"] == 0.25
    assert "note" in vp and "命中率低" in vp["note"]
    rp.assert_awaited_once()


@pytest.mark.asyncio
async def test_enrich_chat_input_with_profile_unresolvable_returns_unchanged():
    """Spec B §4.3：symbol 无法解析为 Target → 原样返回（不阻断产出）。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    base = {"input_mode": "snapshot_driven", "symbol": "没有标点词的抽象表述"}
    with patch(
        "aistock_agent.skills.prediction_validation.read_validation_profile",
        new=AsyncMock(),
    ) as rp:
        out = await ps._enrich_chat_input_with_profile(base, "没有标点词的抽象表述")
    assert out == base
    rp.assert_not_awaited()


@pytest.mark.asyncio
async def test_enrich_chat_input_with_profile_read_failure_degrades():
    """Spec B §4.3：画像读取异常 → 原样返回（红线：反哺失败不阻断预判产出）。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    base = {"input_mode": "snapshot_driven", "symbol": "600519"}
    with patch(
        "aistock_agent.skills.prediction_validation.read_validation_profile",
        new=AsyncMock(side_effect=RuntimeError("redis down")),
    ):
        out = await ps._enrich_chat_input_with_profile(base, "600519")
    assert out == base


@pytest.mark.asyncio
async def test_enrich_market_predict_input_adds_profile_block():
    """Spec B §4.3 run_predict：市场指数可解析 → 上证指数画像经 enrich 并入输入。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    base = {"input_mode": "trace_driven"}
    with patch(
        "aistock_agent.skills.prediction_validation.read_validation_profile",
        new=AsyncMock(return_value={
            "target": "000001.SH", "n": 40, "hit_rate": 0.25,
            "sufficient_sample": True, "condition_met_rate": None},
        ),
    ) as rp:
        out = await ps._enrich_market_predict_input(base)
    assert "validation_profile" in out
    vp = out["validation_profile"]
    assert vp["target"] == "000001.SH" and vp["hit_rate"] == 0.25
    assert "note" in vp and "命中率低" in vp["note"]
    rp.assert_awaited_once()


@pytest.mark.asyncio
async def test_enrich_market_predict_input_read_failure_degrades():
    """Spec B §4.3 run_predict：画像读取异常 → 原样返回（不阻断大盘溯源产出）。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    base = {"input_mode": "trace_driven"}
    with patch(
        "aistock_agent.skills.prediction_validation.read_validation_profile",
        new=AsyncMock(side_effect=RuntimeError("redis down")),
    ):
        out = await ps._enrich_market_predict_input(base)
    assert out == base


@pytest.mark.asyncio
async def test_run_predict_prompt_includes_validation_profile():
    """Spec B §4.3 run_predict 集成：产出前并入市场指数画像 → LLM 输入含 validation_profile。"""
    from aistock_agent.domain.prediction import prediction_service as ps

    captured: dict = {}
    llm = AsyncMock()
    llm.ainvoke = AsyncMock(side_effect=lambda msgs: _capture_and_return(msgs, captured))
    with (
        patch("aistock_agent.domain.prediction.prediction_service.get_deep_think", return_value=llm),
        patch(
            "aistock_agent.skills.prediction_validation.read_validation_profile",
            new=AsyncMock(return_value={
                "target": "000001.SH", "n": 40, "hit_rate": 0.25,
                "sufficient_sample": True, "condition_met_rate": None},
            ),
        ),
    ):
        result = await ps.run_predict(_make_trace(), _make_snapshot())
    assert result.status == "ok"
    prompt_input = json.loads(captured["human"])
    assert "validation_profile" in prompt_input
    assert prompt_input["validation_profile"]["n"] == 40


def _capture_and_return(messages, captured: dict):
    """test helper：捕获 HumanMessage 输入并返回合法 LLM JSON（避免内联 lambda 阻塞断言）。"""
    for m in messages:
        if isinstance(m, HumanMessage):
            captured["human"] = m.content
    return AsyncMock(content=_VALID_LLM_JSON)
