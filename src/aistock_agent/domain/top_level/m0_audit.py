"""V1-M0 数据与字段审计：把「字段到底有没有」变成可复核的机器输出。

为什么要有这个模块：F2/F3 的每条硬规则（首次公开时间、观测时间、契约截止、
首发值与修订值分离）都依赖源头真的提供了这些字段。口头确认「数据里有」不算数，
所以审计结果必须能被脚本重新算出来、能进测试夹具。

三类审计：

1. ``audit_evidence_schema``：``SourceRecord`` 与 ``EvidenceEnvelope`` 的字段对齐
   （直接读两个模型的 ``model_fields``，字段增删会自动反映）；
2. ``audit_evidence_values``：某份冻结来源里时间字段的**取值**情况
   （``published_at`` 有没有值、``occurred_at`` 是不是抓取时间冒充的）；
3. ``audit_macro_pipeline``：``macro_expectations`` 的列清单 vs 写入/读取列清单，
   判断「共识值、首发实际值、修订值、修订时间」是否有落库与读出的路径。

本模块不读库、不联网：输入是冻结样本与列清单，输出是纯 JSON 结构。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any, Literal

from aistock_agent.schemas.market_trace import MarketMoveProfile, SourceRecord
from aistock_agent.schemas.top_level_contract import EvidenceEnvelope, SlotEnvelope

AuditStatus = Literal["ok", "partial", "missing", "derived"]

# EvidenceEnvelope 字段 ← SourceRecord 的对应来源。None 表示源头没有这个字段，
# 值由投影派生（派生逻辑见 domain/top_level/evidence_projection.py）。
EVIDENCE_FIELD_MAP: dict[str, str | None] = {
    "evidence_id": "source_id",
    "kind": "kind",
    "source": "provider",
    "source_ref": None,
    "title": "title",
    "content": "content",
    "occurred_at": "occurred_at",
    "published_at": "published_at",
    "observed_at": None,
    "fetched_at": "captured_at",
    "admission": None,
    "source_quality": "quality",
}


def _finding(field: str, status: AuditStatus, note: str) -> dict[str, str]:
    return {"field": field, "status": status, "note": note}


def _hour_truncated(rows: Sequence[Mapping[str, Any]]) -> bool:
    """``as_of`` 是否截断到小时（分、秒、微秒全为 0）。"""
    stamps = [row.get("as_of") for row in rows if row.get("as_of") is not None]
    if not stamps:
        return True
    for stamp in stamps:
        try:
            parsed = datetime.fromisoformat(str(stamp))
        except ValueError:
            return False
        if parsed.minute or parsed.second or parsed.microsecond:
            return False
    return True


def audit_evidence_schema() -> list[dict[str, str]]:
    """字段级审计：EvidenceEnvelope 的每个字段，源头有没有直接对应。

    - 有对应字段 → ``ok``；
    - 有对应字段但要改写语义/加前缀 → ``partial``；
    - 源头没有 → ``derived``（可由投影确定性派生）或 ``missing``（无来源，只能缺）。
    """
    source_fields = set(SourceRecord.model_fields)
    notes = {
        "evidence_id": "source_id 是来源命名（BREADTH_ALL / INDEX_000300_SH），跨日复用，投影时须加交易日前缀",
        "source_ref": "SourceRecord 无 source_ref；投影退化为 url 或 provider:source_id",
        "observed_at": "SourceRecord 无 observed_at；日频事实按当日收盘派生，事件类留空",
        "admission": "SourceRecord 无 admission（只有 quality=来源权威性），准入完全由投影判定",
        "occurred_at": "market_fact 是交易日 UTC 零点；event_evidence 由 scrape_at 填充（抓取时间冒充业务时间）",
        "published_at": "事件类首次公开时间；字段已加，历史事件 payload 多无该值",
    }
    findings: list[dict[str, str]] = []
    for field in EvidenceEnvelope.model_fields:
        mapped = EVIDENCE_FIELD_MAP.get(field)
        note = notes.get(field, "")
        if field not in EVIDENCE_FIELD_MAP:
            findings.append(_finding(field, "missing", "SourceRecord 与本映射都没有该字段"))
            continue
        if mapped is None:
            status: AuditStatus = "missing" if field in {"source_ref"} else "derived"
            findings.append(_finding(field, status, note))
            continue
        status = "ok" if mapped in source_fields else "missing"
        if mapped in source_fields and field in {"evidence_id", "occurred_at", "published_at"}:
            status = "partial"
        findings.append(_finding(field, status, note or f"{field} ← SourceRecord.{mapped}"))
    return findings


def audit_evidence_values(
    sources: Mapping[str, SourceRecord],
    *,
    trade_date: date,
    slot: SlotEnvelope,
) -> dict[str, Any]:
    """取值级审计：这份冻结来源里，业务时间到底有没有值。"""
    market_facts = [record for record in sources.values() if record.kind == "market_fact"]
    events = [record for record in sources.values() if record.kind == "event_evidence"]
    with_published = [record for record in events if record.published_at is not None]
    with_occurred = [record for record in events if record.occurred_at is not None]
    # event_evidence 的 occurred_at 由 scrape_at 填充：与 captured_at 同源的条数
    scrape_shaped = [
        record
        for record in events
        if record.occurred_at is not None and record.occurred_at == record.captured_at
    ]

    if events:
        occurred_status: AuditStatus = "ok" if len(with_occurred) == len(events) else "partial"
        occurred_note = (
            f"事件类 {len(with_occurred)}/{len(events)} 条有 occurred_at，"
            f"其中 {len(scrape_shaped)} 条等于 captured_at（抓取时间冒充业务时间）"
        )
        published_status: AuditStatus = (
            "ok"
            if len(with_published) == len(events)
            else "partial"
            if with_published
            else "missing"
        )
        published_note = f"事件类 {len(with_published)}/{len(events)} 条有首次公开时间"
    else:
        occurred_status = "missing"
        occurred_note = "本案例没有事件类证据；occurred_at 的语义只能对 market_fact 逐条判"
        published_status = "missing"
        published_note = "本案例没有事件类证据，published_at 无值可验"

    fields = [
        _finding("evidence_id", "ok", f"{len(sources)} 条来源均有 source_id"),
        _finding(
            "source_ref",
            "partial" if any(record.url for record in sources.values()) else "missing",
            (
                f"{sum(1 for r in sources.values() if r.url)} 条有 url，其余只能退化为 provider:source_id"
            ),
        ),
        _finding("occurred_at", occurred_status, occurred_note),
        _finding("published_at", published_status, published_note),
        _finding(
            "observed_at",
            "derived",
            f"结构化 {len(market_facts)} 条按当日收盘 {trade_date} 15:00 派生，事件类留空",
        ),
        _finding(
            "fetched_at",
            "ok" if all(record.captured_at for record in sources.values()) else "missing",
            "全部来源都有 captured_at，可直接作 fetched_at",
        ),
        _finding(
            "admission",
            "derived",
            "由 check_evidence_admission + 投影上限派生，源头无该字段",
        ),
        _finding(
            "data_cutoff",
            "ok",
            f"slot.data_cutoff={slot.data_cutoff.isoformat()}（来自运行截面，不在来源里）",
        ),
        _finding(
            "as_of",
            "ok",
            f"slot.as_of={slot.as_of.isoformat()}（来自运行截面，不在来源里）",
        ),
    ]
    return {
        "trade_date": trade_date.isoformat(),
        "source_count": len(sources),
        "market_fact_count": len(market_facts),
        "event_evidence_count": len(events),
        "fields": fields,
    }


def audit_market_move_coverage(profile: MarketMoveProfile | None) -> dict[str, Any]:
    """F1 行情分类在真实历史数据上的可判定性。"""
    if profile is None:
        return {"kind": None, "classifiable": False, "missing_fields": [], "note": "缺少 F1 行情现象"}
    return {
        "kind": profile.kind,
        "classifiable": profile.kind != "insufficient_data",
        "missing_fields": list(profile.missing_fields),
        "note": (
            "等权/中位涨跌幅缺失，历史快照无法分类"
            if profile.kind == "insufficient_data"
            else "可分类"
        ),
    }


def build_m0_report(
    *,
    sources: Mapping[str, SourceRecord],
    trade_date: date,
    slot: SlotEnvelope,
    market_move: MarketMoveProfile | None,
    macro_rows: Sequence[Mapping[str, Any]],
    table_columns: Sequence[str],
    written_columns: Sequence[str],
    read_columns: Sequence[str],
    macro_indicator: str = "CN_CPI_YOY",
    macro_period: str = "",
) -> dict[str, Any]:
    """把三类审计拼成一份可冻结、可对比的机器可读报告。"""
    return {
        "_note": (
            "由 build_m0_report 重新计算即可复现；market_case 的输入是冻结行情来源，"
            "expectation_event 的输入是 macro_expectations 的建表/写入/读取列清单。"
        ),
        "market_case": {
            "trade_date": trade_date.isoformat(),
            "schema": audit_evidence_schema(),
            "values": audit_evidence_values(sources, trade_date=trade_date, slot=slot),
            "market_move": audit_market_move_coverage(market_move),
        },
        "expectation_event": {
            "indicator": macro_indicator,
            "period": macro_period,
            "pipeline": audit_macro_pipeline(
                macro_rows,
                table_columns=table_columns,
                written_columns=written_columns,
                read_columns=read_columns,
            ),
        },
    }


def audit_macro_pipeline(
    rows: Sequence[Mapping[str, Any]],
    *,
    table_columns: Sequence[str],
    written_columns: Sequence[str],
    read_columns: Sequence[str],
) -> dict[str, Any]:
    """宏观预期链路的 PIT 审计：共识、首发实际值、修订值、修订时间。

    ``table_columns`` 取建表语句，``written_columns`` 取写入语句，``read_columns``
    取读取语句——三者不一致的地方就是「字段存在但不生效」的地方。
    """
    columns = set(table_columns)
    written = set(written_columns)
    read = set(read_columns)

    publish_in_table = "publish_at" in columns
    publish_written = "publish_at" in written
    publish_read = "publish_at" in read
    revision_columns = sorted(
        name
        for name in columns
        if any(token in name for token in ("revision", "revised", "first_published"))
    )

    forecast_rows = [row for row in rows if row.get("forecast") is not None]
    actual_rows = [row for row in rows if row.get("actual") is not None]
    hour_truncated = _hour_truncated(rows)

    fields = [
        _finding(
            "consensus_value",
            "ok" if forecast_rows else "missing",
            f"{len(forecast_rows)}/{len(rows)} 行有 forecast；同一 (indicator, period, as_of) 冲突时原地覆盖",
        ),
        _finding(
            "actual_first_published",
            "missing" if not revision_columns else "partial",
            (
                "actual 列既承载首发值也承载修订值，写入走 ON CONFLICT DO UPDATE 原地覆盖，"
                "没有区分首发与修订的列"
            ),
        ),
        _finding(
            "revised_value",
            "missing" if not revision_columns else "partial",
            f"修订列：{revision_columns or '无'}",
        ),
        _finding(
            "revision_time",
            "missing" if not revision_columns else "partial",
            "无修订时间列；as_of 是抓取时刻，不是修订公开时刻",
        ),
        _finding(
            "publish_at",
            (
                "ok"
                if publish_in_table and publish_written and publish_read
                else "partial"
                if publish_in_table
                else "missing"
            ),
            (
                f"建表={'有' if publish_in_table else '无'}、"
                f"写入={'有' if publish_written else '无'}、"
                f"读取={'有' if publish_read else '无'}"
                "（源接口的 public_date 在写入路径被丢弃）"
            ),
        ),
        _finding(
            "as_of",
            "ok" if "as_of" in written and "as_of" in read else "partial",
            "as_of = 抓取时刻（截断到小时）：可作 PIT 过滤键，不能当发布时刻",
        ),
        _finding(
            "same_hour_dedup",
            "ok" if hour_truncated else "partial",
            "as_of 截断到小时（分秒恒为 0），同一小时重复抓取幂等，不会被误当成多条新信息"
            if hour_truncated
            else "as_of 未截断到小时：同一小时多次抓取会产生多条快照，可能被误当成多次新信息",
        ),
    ]
    consensus_admissible = publish_in_table and publish_written and publish_read
    return {
        "row_count": len(rows),
        "actual_row_count": len(actual_rows),
        "columns": {
            "table": sorted(columns),
            "written": sorted(written),
            "read": sorted(read),
        },
        "fields": fields,
        "verdict": {
            "consensus_admissible": consensus_admissible,
            "first_published_actual_distinguishable": bool(revision_columns),
            "surprise_computable": consensus_admissible and bool(actual_rows),
            "reason": (
                "共识快照的发布时间未进写入/读取路径，且实际值首发与修订未分列："
                "V1 不得据此判定「事前共识已知」或计算 surprise"
                if not consensus_admissible
                else "发布时间与修订口径齐备"
            ),
        },
    }
