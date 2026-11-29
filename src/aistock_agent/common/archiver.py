"""统一文件归档服务 — morning / review / market_trace 报告落盘

从 ``agents/workers/morning.py`` 的 ``_archive_morning`` 和
``agents/workers/review.py`` 的 ``_archive_review`` 迁出，统一管理。

Task 5 新增不可变事实归档：
- ``archive_market_trace_snapshot`` 先把 ``MarketTraceSnapshot`` 落盘为
  ``<snapshot_id>-facts.json``，使用 ``Path.open("x")`` 保证不可覆盖。
- ``archive_review`` 仅在 facts.json 存在时才创建 Markdown，确保事实先于
  展示层归档。

C7/C9 新增长期事实账本（FACT）通道：
- ``archive_fact_entries`` 把一次 run 的事实条目 append 到
  ``docs/agent-outputs/facts/<YYYY-MM-DD>.jsonl``，按 ``fact_id`` 幂等去重；
- ``read_fact_records`` 读取指定交易日的事实条目（跨 run 溯源用）；
- 均为附加动作：写入失败只 warning，不阻断主链路。
"""

import json
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path

import structlog

from aistock_agent.schemas.market_trace import MarketTraceSnapshot
from aistock_agent.utils.date import shanghai_now

logger = structlog.get_logger()

# 归档目录
MORNING_OUTPUT_DIR = Path("docs/agent-outputs/morning")
REVIEW_OUTPUT_DIR = Path("docs/agent-outputs/review")
# C7/C9：长期事实账本（按交易日一个 JSONL，append-only）
FACT_OUTPUT_DIR = Path("docs/agent-outputs/facts")


def _date_prefix(report_date: str | None) -> str:
    """归档文件名日期前缀：历史回补用 report_date，实时链路用上海自然日。

    snapshot_builder._find_report 按 report_date 前缀查找报告；回补 11-20 时
    若用当天自然日（11-22）命名，快照会报 snapshot_missing_reports。
    """
    day = report_date or shanghai_now().strftime("%Y-%m-%d")
    return f"{day}-{shanghai_now().strftime('%H%M')}"


def archive_morning(content: str, report_date: str | None = None) -> None:
    """将晨报报告归档到文件（供 snapshot_builder.build_snapshot() 读取）。

    Args:
        content: 晨报正文。
        report_date: 报告归属交易日（YYYY-MM-DD）；历史回补必须传入，
            否则文件名用当前自然日、快照按交易日找不到晨报。

    失败不抛异常，不阻塞主流程（review agent 同模式）。
    """
    try:
        MORNING_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        # 文件名日期前缀被 snapshot_builder._find_report 按日期匹配消费 →
        # 必须用上海自然日，否则 UTC 容器下归档日与查询日错位、晨报找不到
        timestamp = _date_prefix(report_date)
        filepath = MORNING_OUTPUT_DIR / f"{timestamp}-briefing.md"
        filepath.write_text(content, encoding="utf-8")
        logger.info("morning_archived", path=str(filepath))
    except Exception as e:
        logger.warning("morning_archive_failed", error=str(e))


def archive_market_trace_snapshot(snapshot: MarketTraceSnapshot) -> Path:
    """将市场溯源快照归档为不可变 ``<snapshot_id>-facts.json``。

    使用 ``Path.open("x", encoding="utf-8")`` 写入，文件已存在时抛
    ``FileExistsError``，保证同一 snapshot_id 不会被覆盖。写入成功才返回路径。

    Args:
        snapshot: 已冻结的 ``MarketTraceSnapshot`` 实例。

    Returns:
        facts.json 的 ``Path``。

    Raises:
        FileExistsError: 同 snapshot_id 的 facts.json 已存在。
    """
    REVIEW_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    facts_path = REVIEW_OUTPUT_DIR / f"{snapshot.snapshot_id}-facts.json"
    with facts_path.open("x", encoding="utf-8") as f:
        json.dump(snapshot.model_dump(mode="json"), f, ensure_ascii=False, indent=2)
    logger.info("market_trace_snapshot_archived", path=str(facts_path))
    return facts_path


def archive_review(
    markdown: str, snapshot_id: str, report_date: str | None = None
) -> bool:
    """将复盘报告归档到文件。

    仅在 ``<snapshot_id>-facts.json`` 存在时才创建 Markdown，确保事实先于
    展示层归档。在报告最前写入 ``快照编号：<snapshot_id>``，保留原有
    ``YYYY-MM-DD-HHMM-review.md`` 命名后缀以兼容
    ``snapshot_builder._find_report`` 的日期前缀匹配。

    失败不抛异常，但通过返回值让 review 流程感知归档成败：
    - True：facts.json 存在且 Markdown 写入成功；
    - False：facts.json 不存在或写入异常。

    Args:
        markdown: ``render_market_trace_markdown`` 渲染出的复盘 Markdown。
        snapshot_id: 关联的事实快照编号，用于校验 facts.json 存在并写入报告头部。
        report_date: 报告归属交易日（YYYY-MM-DD）；历史回补必须传入，
            否则文件名用当前自然日、快照按交易日找不到复盘。

    Returns:
        归档是否成功。
    """
    try:
        REVIEW_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        facts_path = REVIEW_OUTPUT_DIR / f"{snapshot_id}-facts.json"
        if not facts_path.exists():
            logger.warning(
                "review_archive_skipped_no_facts",
                snapshot_id=snapshot_id,
            )
            return False
        # 日期前缀同样被 _find_report 消费（见 archive_morning 注释）
        timestamp = _date_prefix(report_date)
        filepath = REVIEW_OUTPUT_DIR / f"{timestamp}-review.md"
        content = f"快照编号：{snapshot_id}\n{markdown}"
        filepath.write_text(content, encoding="utf-8")
        logger.info("review_archived", path=str(filepath))
        return True
    except Exception as e:
        logger.warning("review_archive_failed", error=str(e))
        return False


# ============================================================================
# C7/C9：长期事实账本（FACT）— 按交易日 JSONL，append-only
# ============================================================================


def _validate_fact_day(day: str) -> None:
    """校验交易日为严格 ``YYYY-MM-DD``（回补历史日必须显式传入，禁止猜自然日）。

    宽松格式（``2026-7-17``）与路径穿越（``../evil``）都挡在落盘之前。
    """
    try:
        parsed = date.fromisoformat(day)
    except ValueError as e:
        raise ValueError(
            f"非法事实账本日期：{day!r}（要求严格 YYYY-MM-DD）"
        ) from e
    if parsed.isoformat() != day:
        raise ValueError(f"非法事实账本日期：{day!r}（要求严格 YYYY-MM-DD）")


def _read_existing_fact_ids(path: Path) -> set[str]:
    """读文件内已有的 ``fact_id`` 集合（用于幂等去重）；坏行跳过。"""
    if not path.exists():
        return set()
    ids: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(parsed, dict):
            continue
        fact_id = parsed.get("fact_id")
        if isinstance(fact_id, str):
            ids.add(fact_id)
    return ids


def archive_fact_entries(
    records: Sequence[Mapping[str, object]],
    *,
    report_date: str,
) -> int:
    """把一次 run 的事实条目追加到 <report_date>.jsonl，返回本次新写入条数。

    - report_date 必须严格 YYYY-MM-DD（回补历史日必须显式传入，禁止用当前自然日猜）；
    - append-only：按 fact_id 对文件内已有记录去重（同一文件重复写入幂等）；
    - records 为空时直接返回 0，不创建空文件；
    - 任何写入异常只 warning 并返回 0，不向上抛（持久化是附加动作，不阻断主链路）。
    """
    if not records:
        return 0

    # 日期非法是调用方错误：必须在落盘之前暴露，不能被下面的 warning 吞掉。
    _validate_fact_day(report_date)

    try:
        FACT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        path = FACT_OUTPUT_DIR / f"{report_date}.jsonl"
        seen_ids = _read_existing_fact_ids(path)
        written = 0
        deduped = 0
        with path.open("a", encoding="utf-8") as f:
            for record in records:
                data = dict(record)
                fact_id = data.get("fact_id")
                # fact_id 缺失的记录照常写入（不猜、不丢），只是无法参与去重
                if isinstance(fact_id, str):
                    if fact_id in seen_ids:
                        deduped += 1
                        continue
                    seen_ids.add(fact_id)
                f.write(json.dumps(data, ensure_ascii=False) + "\n")
                written += 1
        logger.info(
            "fact_entries_archived",
            report_date=report_date,
            written=written,
            deduped=deduped,
        )
        return written
    except Exception as e:
        logger.warning(
            "fact_archive_failed",
            report_date=report_date,
            error=str(e),
        )
        return 0


def read_fact_records(day: str) -> list[dict[str, object]]:
    """读取 <day>.jsonl；文件不存在返回 []；坏行跳过并汇总 warning。"""
    _validate_fact_day(day)
    path = FACT_OUTPUT_DIR / f"{day}.jsonl"
    if not path.exists():
        return []

    records: list[dict[str, object]] = []
    skipped = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(parsed, dict):
            skipped += 1
            continue
        records.append({str(key): value for key, value in parsed.items()})

    if skipped:
        logger.warning("fact_record_line_invalid", day=day, skipped=skipped)
    return records
