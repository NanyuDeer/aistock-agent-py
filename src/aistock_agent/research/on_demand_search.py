"""按需搜索研究循环 + 证据账本（A2：review 从「单次生成」到「边搜边分析」）。

北极星 §3.1「按需搜索」的四条工程判据落地在这里：

- 分析阶段必须能按需检索，不是只读预置材料 → ``run_research_loop`` 用
  ``create_agent`` + advisor 组的搜索工具，由模型自己决定搜什么；
- 检索结果必须能进证据账本并被研判引用（append-only）→ ``EvidenceLedger``；
- 时间边界：``published_at > as_of`` 的结果不得入账 → 严格 PIT 入账（见下）；
- 有预算：每次 run 的检索配额 / 条数上限 / 去重 / 截断 → ``SearchBudget`` + 包装工具。

**时间边界为什么是「严格 PIT」**（2026-11-28 决策，业界做法核对过）：
防止前视偏差（look-ahead bias）的主流做法是把「as_of 之前存在」当作硬约束——
HINDCAST 把模型钉在 t0 只允许读 t0 前发布的帖子；DatedGPT 按年切死训练数据；
Hermes BackSearch 的 ``as_of`` 只返回该日期前被爬取的文档。故本实现：

1. 请求层下推上界：Tavily ``end_date=as_of`` + ``filter_by_published_date``（服务端截断，
   连无发布时间的也丢）——同时修掉「SDK ``days`` 默认从今天往前 3 天」在补跑历史日期时
   必然越界的问题；
2. 结果层再按 ``published_at`` **精确到时刻**复核（``end_date`` 只到天粒度，
   同日收盘后发的稿子要在这里挡住）；
3. 没有可识别发布时间的结果一律不入账（``excluded_undated`` 计数留痕）——
   无法证明 as_of 前存在，就不能用。

设计边界（A2 spec 只做「搜索补证」这一环）：

- 检索结果**不改写冻结快照的 sources**。MarketTraceResult 的 evidence_ids 仍只能
  引用快照 source_id（``validate_trace_against_snapshot`` 的硬约束），否则等于让
  搜索污染事实源、破坏可回放。检索记录以「研究小结 + 账本」进入汇总裁决的推理
  输入。
- 账本只在本次 run 内（AgentState.evidence_ledger），不做跨 run 持久化——那是记忆层
  的事（gap-inventory C7）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog
from langchain.agents.middleware import AgentMiddleware, ModelCallLimitMiddleware
from langchain_core.tools import BaseTool, StructuredTool

from aistock_agent.config import settings
from aistock_agent.memory.facts import derive_quality
from aistock_agent.research.token_meter import (
    TokenBudgetExceededError,
    meter_config,
    meter_kwargs,
)
from aistock_agent.schemas.market_trace import MarketTraceSnapshot, SourceRecord
from aistock_agent.tools.policy import enforce_tool_policy

logger = structlog.get_logger()

# ============================================================================
# 常量 — 预算与截断（spec 决策 3）
# ============================================================================

# 每次 run 的检索次数上限（不是「每席位」，review 单席位）
DEFAULT_MAX_SEARCHES = 3
# 每次 run 的总轮次上限（agent 回合数 = 模型调用次数）。由 ModelCallLimitMiddleware
# 硬终止；LangGraph 的 recursion_limit 只作最后保险。
#
# 为什么是「检索预算 + 1」：第 k 轮只有两种结局——模型要工具（消耗检索预算）或不要
# 工具（图直接结束）。检索 N 次 ⇒ 最多 N 个"要工具"的轮次 + 1 个"写小结"的轮次；
# 第 N+2 轮起必然拿不到新证据，属结构性空转（北极星 §3.8：只压重复、不压深度）。
DEFAULT_MAX_ROUNDS = DEFAULT_MAX_SEARCHES + 1
# 单次检索入账的结果条数上限（provider 一次通常返回 5 条）
MAX_ITEMS_PER_SEARCH = 5
# 单条结果入账时的字符上限（原文可能上千字，不截断会撑爆裁决上下文）
ITEM_SUMMARY_CHARS = 300
# 单次检索入账文本总长上限（模型看到的就是这段文本）
ENTRY_TEXT_CHARS = 2400

_SHANGHAI = ZoneInfo("Asia/Shanghai")

# 带时刻的写法（自有契约：财联社 `[YYYY-MM-DD HH:MM:SS]`、Tavily 文本里的日期时间）
_DATETIME_PATTERNS = (
    re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2}))?"),
    re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日\s*(\d{1,2}):(\d{2})(?::(\d{2}))?"),
)
# 只有日期的写法
_DATE_PATTERNS = (
    re.compile(r"(20\d{2})-(\d{1,2})-(\d{1,2})"),
    re.compile(r"(20\d{2})年(\d{1,2})月(\d{1,2})日"),
    re.compile(r"(20\d{2})/(\d{1,2})/(\d{1,2})"),
)
# 财联社快讯的时间前缀（`_format_news_list` 产出，本仓库自有契约）
_BRACKET_TIME_RE = re.compile(r"^\[([^\]]+)\]\s*")
_EPOCH_RE = re.compile(r"^\[(\d{10})\]$")
_URL_RE = re.compile(r"https?://\S+")

# 中间件硬终止时注入的提示（不是研究产出，不能当小结用）
_BUDGET_NOTICE_MARKERS = ("Model call limits exceeded", "Tool call limit reached")


# ============================================================================
# 时间解析
# ============================================================================


def extract_published_at(text: str) -> datetime | None:
    """从文本里抽发布时间（带时区），抽不到返回 None。

    优先级：带时刻的写法（精确）> 只有日期的写法（按当日 00:00 上海时间）。
    对同一段文本取**最早**出现的时间——新闻正文常顺带提未来事件日期，
    取最早可避免把当日稿件误判成未来稿而误杀。
    """
    if not text:
        return None
    found: list[datetime] = []
    for pattern in _DATETIME_PATTERNS:
        for match in pattern.finditer(text):
            parts = [int(g) for g in match.groups() if g is not None]
            while len(parts) < 6:
                parts.append(0)
            try:
                found.append(
                    datetime(
                        parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], tzinfo=_SHANGHAI
                    )
                )
            except ValueError:
                continue
    if found:
        return min(found)
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(text):
            year, month, day = (int(g) for g in match.groups())
            try:
                # 只知道到「天」→ 按当日**结束**取 knowledge time（PIT 保守口径）：
                # 双时间戳模型里 valid_time 与 knowledge_time 必须分开，精度不足时
                # 只能取该粒度的上界，否则等于假装「当天 00:00 就拿得到」。
                # 代价：as_of 落在当天的检索会丢掉这类结果（无法证明它早于 as_of）。
                found.append(datetime(year, month, day, 23, 59, 59, tzinfo=_SHANGHAI))
            except ValueError:
                continue
    return min(found) if found else None


def extract_published_date(text: str) -> date | None:
    """只要日期版本（保留给账本摘要/测试使用的轻量接口）。"""
    stamp = extract_published_at(text)
    return stamp.date() if stamp else None


def as_of_date(as_of: datetime) -> date:
    """as_of 的上海自然日：快照 captured_at 可能是 UTC，按 UTC 日切会错一天。"""
    if as_of.tzinfo is None:
        return as_of.date()
    return as_of.astimezone(_SHANGHAI).date()


# ============================================================================
# 搜索结果项
# ============================================================================


@dataclass(frozen=True)
class SearchItem:
    """一条搜索结果（入账前的原始形态）。"""

    title: str
    content: str
    url: str | None
    published_at: datetime | None


def _strip_bracket_time(text: str) -> str:
    return _BRACKET_TIME_RE.sub("", text).strip()


def _items_from_text(raw_text: str) -> list[SearchItem]:
    """把格式化文本切成结果项（tavily / 财联社两种格式共用）。

    时间来源按优先级：``[epoch]`` 时间戳 > 文本里的日期时间 > 纯日期。
    """
    blocks: list[str] = []
    current: list[str] = []
    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            if current:
                blocks.append("\n".join(current))
            current = [stripped[2:].strip()]
        elif current and stripped:
            current.append(stripped)
    if current:
        blocks.append("\n".join(current))

    out: list[SearchItem] = []
    for block in blocks:
        if not block.strip():
            continue
        first_line = block.splitlines()[0].strip()
        epoch = _EPOCH_RE.match(first_line)
        if epoch:
            stamp = datetime.fromtimestamp(int(epoch.group(1)), tz=_SHANGHAI)
            title = _strip_bracket_time(first_line) or first_line
            published: datetime | None = stamp
        else:
            published = extract_published_at(block)
            title = _strip_bracket_time(first_line) or first_line
        out.append(
            SearchItem(
                title=title[:120],
                content=block,
                url=_item_url(block),
                published_at=published,
            )
        )
    return out


def _items_from_structured(result: dict[str, object]) -> list[SearchItem]:
    """把 TavilyService.search 的结构化返回转成结果项（published_at 精确到时刻）。"""
    rows = result.get("results")
    if not isinstance(rows, list):
        return []
    items: list[SearchItem] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_published = row.get("published_at")
        if isinstance(raw_published, datetime):
            published: datetime | None = raw_published
        elif isinstance(raw_published, str) and raw_published.strip():
            try:
                published = datetime.fromisoformat(raw_published.replace("Z", "+00:00"))
            except ValueError:
                published = extract_published_at(raw_published)
        else:
            published = None
        if published is not None and published.tzinfo is None:
            published = published.replace(tzinfo=UTC)
        items.append(
            SearchItem(
                title=str(row.get("title") or "无标题")[:120],
                content=str(row.get("content") or ""),
                url=(str(row["url"]) if row.get("url") else None),
                published_at=published,
            )
        )
    return items


def _item_url(item: str) -> str | None:
    """从「来源: URL」或正文里抽 URL。"""
    match = _URL_RE.search(item)
    return match.group(0) if match else None


# ============================================================================
# 证据账本
# ============================================================================


@dataclass(frozen=True)
class EvidenceEntry:
    """一条检索记录（append-only，创建后不再修改）。

    Attributes:
        seq: 本次 run 内的检索序号（从 1 开始）
        query: 检索关键词（模型实际输入的 query）
        tool: 实际调用的工具名（provenance）
        summary: 入账结果摘要（已按条数/字符截断、已剔除越界与无时间的结果，
            每条带 ``[发布时间]``）
        sources: 入账结果来源 ``{title, url, published_at}`` 列表
        published_at: 入账结果中最早的发布时间（代表证据时间）
        searched_at: 本次检索发生的时刻（审计用）
        excluded_future: 因晚于 as_of 被剔除的结果条数
        excluded_undated: 因无发布时间被剔除的结果条数（严格 PIT）
        note: 补充说明
    """

    seq: int
    query: str
    tool: str
    summary: str
    sources: tuple[dict[str, str | None], ...]
    published_at: datetime | None
    searched_at: datetime
    excluded_future: int = 0
    excluded_undated: int = 0
    note: str = ""
    # 入账项原文（只在内存里用于构造 SourceRecord；不进 AgentState，避免体积翻倍）
    booked_items: tuple[SearchItem, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """转为 JSON 可序列化 dict（写入 AgentState.evidence_ledger）。"""
        return {
            "seq": self.seq,
            "query": self.query,
            "tool": self.tool,
            "summary": self.summary,
            "sources": [dict(s) for s in self.sources],
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "searched_at": self.searched_at.isoformat(),
            "excluded_future": self.excluded_future,
            "excluded_undated": self.excluded_undated,
            "note": self.note,
        }


def _render_item(item: SearchItem) -> str:
    """单条入账文本：``[发布时间] 标题`` + 截断正文（时间进文本，模型与审计都看得见）。"""
    stamp = (
        item.published_at.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")
        if item.published_at
        else "unknown"
    )
    return f"[{stamp}] {item.title}\n{item.content[:ITEM_SUMMARY_CHARS]}"


def _book_items(items: list[SearchItem], as_of: datetime) -> tuple[list[SearchItem], int, int, int]:
    """按严格 PIT 过滤 + 截断，返回 ``(入账项, 越界数, 无时间数, 截断数)``。"""
    booked: list[SearchItem] = []
    excluded_future = 0
    excluded_undated = 0
    truncated = 0
    used_chars = 0

    for item in items:
        if item.published_at is None:
            # 严格 PIT：无法证明 as_of 前存在 → 不入账
            excluded_undated += 1
            continue
        if item.published_at > as_of:
            excluded_future += 1
            continue
        if len(booked) >= MAX_ITEMS_PER_SEARCH:
            truncated += 1
            continue
        text = _render_item(item)
        if used_chars + len(text) > ENTRY_TEXT_CHARS:
            truncated += 1
            continue
        used_chars += len(text)
        booked.append(item)

    return booked, excluded_future, excluded_undated, truncated


def _render_summary(booked: list[SearchItem]) -> str:
    return "\n\n".join(_render_item(item) for item in booked)


@dataclass
class EvidenceLedger:
    """本次 run 的证据账本（append-only）。

    只提供 ``record``/``find``/查询，不提供删除或改写——北极星 §3.1 要求账本
    append-only，任何「修正」都应是新增一条记录。
    """

    as_of: datetime
    _entries: list[EvidenceEntry] = field(default_factory=list)
    _by_query: dict[str, EvidenceEntry] = field(default_factory=dict)

    @property
    def entries(self) -> tuple[EvidenceEntry, ...]:
        return tuple(self._entries)

    @property
    def window_end(self) -> str:
        """下推给 provider 的 as-of 上界（YYYY-MM-DD，上海自然日）。"""
        return as_of_date(self.as_of).isoformat()

    @staticmethod
    def normalize_query(query: str) -> str:
        """去重口径：折叠空白 + 小写（模型常把同一关键词写成不同大小写/空格）。"""
        return " ".join((query or "").split()).lower()

    def find(self, query: str) -> EvidenceEntry | None:
        """查同 query 的历史记录（去重用）。"""
        return self._by_query.get(self.normalize_query(query))

    def record(
        self,
        *,
        query: str,
        tool: str,
        items: list[SearchItem] | None = None,
        raw_text: str | None = None,
        searched_at: datetime | None = None,
        note: str = "",
    ) -> EvidenceEntry:
        """把一次检索结果记入账本（严格 PIT + 截断在这里施加）。

        Args:
            items: 结构化结果项（Tavily 通道；published_at 精确到时刻）
            raw_text: 文本结果（财联社/测试桩通道；时间从文本解析）
        """
        parsed = items if items is not None else _items_from_text(raw_text or "")
        booked, excluded_future, excluded_undated, truncated = _book_items(parsed, self.as_of)
        summary = _render_summary(booked)

        reasons: list[str] = []
        if excluded_future:
            reasons.append(f"{excluded_future} 条晚于 as_of 已剔除")
        if excluded_undated:
            reasons.append(f"{excluded_undated} 条无发布时间已剔除（严格 PIT）")
        if truncated:
            reasons.append(f"{truncated} 条因截断未入账")
        if not summary:
            # 一条都没入账：把原因说清楚（否则模型与审计都以为「没搜到」）
            summary = f"（本次检索无可入账结果：{'；'.join(reasons) or '未找到相关结果'}）"
        if reasons:
            note = "；".join(filter(None, [note, "；".join(reasons)]))

        published = min(
            (item.published_at for item in booked if item.published_at is not None),
            default=None,
        )
        entry = EvidenceEntry(
            seq=len(self._entries) + 1,
            query=query,
            tool=tool,
            summary=summary,
            sources=tuple(
                {
                    "title": item.title,
                    "url": item.url,
                    "published_at": (
                        item.published_at.astimezone(_SHANGHAI).isoformat()
                        if item.published_at
                        else None
                    ),
                }
                for item in booked
            ),
            published_at=published,
            searched_at=searched_at or datetime.now(UTC),
            excluded_future=excluded_future,
            excluded_undated=excluded_undated,
            note=note,
            booked_items=tuple(booked),
        )
        self._entries.append(entry)
        self._by_query.setdefault(self.normalize_query(query), entry)
        logger.info(
            "on_demand_search_booked",
            seq=entry.seq,
            query=query,
            tool=tool,
            booked=len(booked),
            excluded_future=excluded_future,
            excluded_undated=excluded_undated,
        )
        return entry

    def to_state(self) -> list[dict[str, object]]:
        """转成 AgentState.evidence_ledger（JSON 可序列化、顺序即 seq）。"""
        return [entry.to_dict() for entry in self._entries]

    def to_source_records(self) -> dict[str, SourceRecord]:
        """把入账证据登记成可在 MarketTraceResult 里引用的 SourceRecord。

        Citation Attribution 模式（业界通用）：检索时给每条证据发**稳定 ID**，
        生成时只允许引用登记表里的 ID，校验再按登记表核对——模型只能「选」，
        不能「造」。ID 形如 ``SEARCH_01_02``（检索序号_结果序号），同一次 run
        内确定、可回放。

        origin 复用 ``domain.event.event_origin.derive_event_origin`` 这一**单一真源**
        （与事件库/快照同一套规则），并**失败关闭**：只有判定为 domestic 才给
        domestic，unknown 一律 peripheral——不能让无法判定的外媒稿去支撑境内政策。
        """
        from aistock_agent.domain.event.event_origin import derive_event_origin

        records: dict[str, SourceRecord] = {}
        for entry in self._entries:
            for idx, item in enumerate(entry.booked_items, start=1):
                source_id = f"SEARCH_{entry.seq:02d}_{idx:02d}"
                derived, _rule, _conf = derive_event_origin(entry.tool, item.title, item.content)
                records[source_id] = SourceRecord(
                    source_id=source_id,
                    kind="event_evidence",
                    provider=f"search:{entry.tool}",
                    title=item.title or "无标题",
                    content=(item.content or "")[:500],
                    url=item.url,
                    occurred_at=item.published_at,
                    captured_at=entry.searched_at,
                    source_level="reporting",
                    # C9：检索证据的 quality 与 FACT 账本同源（同一确定性推导）
                    quality=derive_quality(
                        "reporting",
                        captured_at=entry.searched_at,
                        as_of=self.as_of,
                        fresh_hours=settings.fact_quality_fresh_hours,
                        stale_hours=settings.fact_quality_stale_hours,
                    ),
                    origin="domestic" if derived == "domestic" else "peripheral",
                )
        return records

    def to_prompt_registry(self) -> str:
        """渲染「可引用的检索证据 ID 清单」给汇总裁决（模型只能从这选）。"""
        records = self.to_source_records()
        if not records:
            return "（本次无新增可引用的检索证据）"
        lines: list[str] = []
        for source_id, record in records.items():
            stamp = (
                record.occurred_at.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")
                if record.occurred_at
                else "unknown"
            )
            # 必须逐条标出地域：模型看不到 origin 就无法遵守「外围不得支撑境内政策」，
            # 只能反复违规 → 校验失败 → 整份影子/增强报告降级（2026-12-01 复盘事故）。
            origin_label = "境内" if record.origin == "domestic" else "外围"
            lines.append(
                f"- {source_id}｜{origin_label}｜{record.title}｜{stamp}｜{record.url or '无 URL'}"
            )
        return "\n".join(lines)

    def to_prompt_text(self) -> str:
        """渲染给汇总裁决看的账本文本（每条含 query/来源/时间/摘要）。"""
        if not self._entries:
            return "（本次分析未发生按需检索）"
        blocks: list[str] = []
        for entry in self._entries:
            meta = [
                f"#{entry.seq}",
                f"query={entry.query}",
                f"tool={entry.tool}",
                f"published_at={entry.published_at.isoformat() if entry.published_at else 'unknown'}",
            ]
            urls = [s["url"] for s in entry.sources if s.get("url")]
            if urls:
                meta.append("urls=" + ",".join(str(u) for u in urls[:3]))
            block = " ".join(meta) + "\n" + entry.summary
            if entry.note:
                block += f"\n（备注：{entry.note}）"
            blocks.append(block)
        return "\n\n".join(blocks)


# ============================================================================
# 预算
# ============================================================================


@dataclass
class SearchBudget:
    """每次 run 的检索预算（spec 决策 3）。

    - ``max_searches``：检索次数硬上限（同 query 去重不计次）；
    - ``max_rounds``：ReAct 回合上限（= 模型调用次数上限），由中间件硬终止。
    """

    max_searches: int = DEFAULT_MAX_SEARCHES
    max_rounds: int = DEFAULT_MAX_ROUNDS
    searches: int = 0

    def can_search(self) -> bool:
        return self.searches < self.max_searches

    def consume(self) -> None:
        self.searches += 1

    @property
    def recursion_limit(self) -> int:
        """最后保险：给 LangGraph 的 ``recursion_limit``。

        为什么不是 ``2*rounds+1``：``create_agent`` 挂了中间件后，一回合占用
        **3 个超步**（中间件 hook 节点 + 模型节点 + 工具节点，2026-11-28 实测：
        rounds=6 时 2*6+1=13 会在第 4 轮就抛 GraphRecursionError，抢在
        ``ModelCallLimitMiddleware`` 之前切断，导致软提示根本来不及生效）。
        这里按 3 步/回合 + 收尾余量给足，让中间件成为真正的停止点，
        recursion_limit 只防「中间件失效」这种异常情况。
        """
        return 3 * self.max_rounds + 4


# ============================================================================
# 工具包装：预算 + 去重 + 入账
# ============================================================================

#: 结构化检索器：接收工具入参（研究层用它把 as-of 窗口下推到 provider）。
#: 用 ``**kwargs`` 而非只传 query，是因为财联社工具的检索参数是 symbol / limit。
StructuredSearch = Callable[..., Awaitable[dict[str, object]]]


def describe_query(tool_name: str, kwargs: dict[str, Any]) -> str:
    """从工具入参里取「人可读的检索意图」作为账本 query。

    搜索类工具的第一个字符串参数就是 query/keyword/symbol；无字符串参数
    （如 ``get_cls_news(limit=10)``）退化为「工具名 + 参数 JSON」。
    优先按语义键取：工具新增 ``scope`` 等字符串参数后，不能把 "global" 当成 query。
    """
    for key in ("query", "keyword", "symbol"):
        value = kwargs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for value in kwargs.values():
        if isinstance(value, str) and value.strip():
            return value.strip()
    if kwargs:
        return f"{tool_name}:{json.dumps(kwargs, ensure_ascii=False, sort_keys=True)}"
    return tool_name


def wrap_evidence_tool(
    tool: BaseTool,
    ledger: EvidenceLedger,
    budget: SearchBudget,
    *,
    structured_search: StructuredSearch | None = None,
) -> BaseTool:
    """给搜索工具套上「预算 + 去重 + 入账」三道护栏，返回同名新工具。

    行为契约：
    - 同 query 已检索过 → 不重复调用底层工具、不消耗预算，回放前次摘要；
    - 预算耗尽 → 不调用底层工具，返回「预算用完，请基于现有证据收尾」提示
      （不抛异常：ReAct 里抛异常会中断整轮研究）；
    - 正常 → 调底层能力、按严格 PIT 入账、**只把入账摘要交给模型**
      （模型看到的就是已剔除越界/无时间、已截断的版本，避免它引用未入账内容）；
    - 底层调用抛异常 → 不冒泡，返回可读失败文本（已消耗的预算不退回，
      防 provider 全挂时无限重试）；模型据此换关键词/换工具/收尾。

    Args:
        structured_search: 结构化检索器。给了就走结构化通道（能拿到精确
            ``published_at``、并能把 as-of 上界下推给 provider），否则退回
            底层工具的文本输出（时间从文本解析）。
    """

    async def _call(**kwargs: Any) -> str:
        # C11 阶段 3：structured_search 分支绕过底层工具的 safe_tool_call，
        # 故包装层必须自己查授权（否则该通道成为门禁缺口）。
        denial = enforce_tool_policy(tool.name)
        if denial is not None:
            return denial
        query = describe_query(tool.name, kwargs)
        previous = ledger.find(query)
        if previous is not None:
            return f"（重复检索：该关键词本次已搜过，复用前次结果）\n{previous.summary}"
        if not budget.can_search():
            return (
                f"（检索预算已用完 {budget.searches}/{budget.max_searches}）"
                "请基于已有证据与快照完成分析，并给出研究小结。"
            )
        budget.consume()
        # 工具层失败不得冒泡：一层搜索通道挂了（provider 全挂 / 400）不该让整轮
        # 研究作废——异常一旦穿出 agent.astream，研究阶段被判 failed 并降级回
        # baseline，已花的 token 全部白费（2026-11-30 生产事故）。把失败说清楚，
        # 让模型自己决定换关键词、换工具还是收尾。
        try:
            if structured_search is not None:
                items = _items_from_structured(await structured_search(**kwargs))
                entry = ledger.record(query=query, tool=tool.name, items=items)
            else:
                raw = str(await tool.ainvoke(kwargs))
                entry = ledger.record(query=query, tool=tool.name, raw_text=raw)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "on_demand_search_tool_failed",
                tool=tool.name,
                query=query,
                error=f"{type(e).__name__}: {e}"[:300],
            )
            return (
                f"（检索失败 {tool.name}：{type(e).__name__}: {str(e)[:200]}。"
                f"已消耗 1 次检索预算 {budget.searches}/{budget.max_searches}；"
                "请换关键词或换工具，或基于已有证据收尾。）"
            )
        return entry.summary

    return StructuredTool.from_function(
        coroutine=_call,
        name=tool.name,
        description=tool.description or tool.name,
        args_schema=tool.args_schema,
    )


def build_read_source_tool(
    snapshot: MarketTraceSnapshot,
    *,
    max_calls: int = 6,
    max_chars: int = 1200,
    max_batch: int = 3,
) -> BaseTool:
    """研究阶段专用：按 source_id 读冻结快照里某条来源的正文（不联网）。

    为什么必须有它：研究阶段的上下文用"事实全量 + 来源索引"（正文只留前 120 字）
    以省 token；若模型看到 `NEWS_003` 觉得关键却读不到全文，那就是**砍深度**。
    这个工具把被压缩的正文变成"一次调用可取回"，是压缩成立的前提（北极星 §3.8）。

    它不消耗检索预算（不联网、不产生新证据），但有自己的读取条数/长度上限。
    读全文虽然不花检索配额，但每次调用都是一轮模型调用；单条串行读会把轮次
    全部吃掉（2026-11-30 生产事故：3 轮全在读全文、0 次检索，撞 recursion
    limit 后小结只剩 30 字）。故提供 ``source_ids`` 批量读（一次最多 3 条）：
    同一轮读多条只多内容 token，不多一次 4 万 token 的模型调用。
    """
    state = {"calls": 0}

    async def _read(source_id: str = "", source_ids: list[str] | None = None) -> str:
        # C11 阶段 3：read_source 是动态工具（不在 registry），无法靠 safe_tool_call
        # 的门禁，必须显式检查；拒绝时直接返回拒绝文本，不读快照。
        denial = enforce_tool_policy("read_source")
        if denial is not None:
            return denial
        ids: list[str] = []
        for raw in [source_id, *(source_ids or [])]:
            sid = str(raw).strip() if raw else ""
            if sid and sid not in ids:
                ids.append(sid)
        if not ids:
            return '（请提供 source_id 或 source_ids，如 ["NEWS_001", "SEARCH_001"]）'
        if len(ids) > max_batch:
            return (
                f"（一次最多读 {max_batch} 条，本次传了 {len(ids)} 条）"
                "请分批读，或只挑最关键的几条。"
            )
        remaining = max_calls - state["calls"]
        if remaining <= 0:
            return (
                f"（读全文次数已用完 {state['calls']}/{max_calls} 条）"
                "如需补证请改用搜索工具；否则请基于已有证据与索引直接输出研究小结。"
            )
        blocks: list[str] = []
        for sid in ids[:remaining]:
            source = snapshot.sources.get(sid)
            if source is None:
                blocks.append(f"（source_id {sid} 不存在于冻结快照，请改用索引里的 id）")
                continue
            state["calls"] += 1
            stamp = (
                source.occurred_at.astimezone(_SHANGHAI).strftime("%Y-%m-%d %H:%M")
                if source.occurred_at
                else "时间未知"
            )
            blocks.append(
                f"[{stamp}] {source.title}\n"
                f"来源: {source.provider} | {source.url or '无 URL'} | origin={source.origin or 'unknown'}\n"
                f"{source.content[:max_chars]}"
            )
        return "\n\n".join(blocks)

    return StructuredTool.from_function(
        coroutine=_read,
        name="read_source",
        description=(
            "读取冻结快照里来源的正文（研究阶段用）。"
            '用 source_ids 一次传入 1-3 个 id（如 ["NEWS_003", "SEARCH_002"]）批量读；'
            "也兼容单个 source_id。快照索引只给了正文前 120 字，要判断细节时用它取全文。"
            "总读取额度 6 条，不消耗检索预算。"
        ),
    )


# ============================================================================
# 研究循环
# ============================================================================


class WrapUpNudgeMiddleware(AgentMiddleware):
    """软提示：临近轮次上限时注入一次「请收尾」。

    为什么需要：硬终止（``ModelCallLimitMiddleware``）只是让图停下来，被切断时
    模型还没写过任何文字小结，汇总裁决只能拿到账本。提前一两轮提示模型收尾，
    能显著提高「截断前拿到可用小结」的概率；硬终止仍负责兜底（不听话也必停）。
    """

    WRAP_UP_MARK = "【预算提示·收尾】"

    def __init__(self, *, after_rounds: int = DEFAULT_MAX_ROUNDS - 1) -> None:
        super().__init__()
        self.after_rounds = after_rounds

    def before_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:  # noqa: ARG002
        from langchain_core.messages import AIMessage, HumanMessage

        messages = state.get("messages", []) if isinstance(state, dict) else []
        if any(
            isinstance(m, HumanMessage) and self.WRAP_UP_MARK in str(m.content) for m in messages
        ):
            return None  # 已提示过，不重复注入
        rounds = sum(1 for m in messages if isinstance(m, AIMessage))
        if rounds < self.after_rounds:
            return None
        return {
            "messages": [
                HumanMessage(
                    content=(
                        f"{self.WRAP_UP_MARK}检索与轮次预算即将用尽。请立刻输出研究小结"
                        "（初始假设是否被证据支持/推翻、仍缺什么、改了哪些判断），"
                        "不要再调用任何工具。"
                    )
                )
            ]
        }


def _is_budget_notice(text: str) -> bool:
    return any(marker in text for marker in _BUDGET_NOTICE_MARKERS)


def _last_ai_text(state: dict[str, Any]) -> str:
    """取最后一条非空 AI 文本（研究小结）。中间件的限流提示不算研究产出。"""
    from langchain_core.messages import AIMessage

    for message in reversed(state.get("messages", []) or []):
        if isinstance(message, AIMessage):
            content = message.content
            text = content if isinstance(content, str) else str(content)
            if text.strip() and not _is_budget_notice(text):
                return text.strip()
    return ""


async def _fallback_memo(llm: object, ledger: EvidenceLedger) -> str:
    """轮次被硬切断时的兜底：再跑一次**不绑工具**的调用，把研究小结要回来。

    没有这一步，汇总裁决拿到的 memo 会是空串，只能靠账本硬推；补一次小调用
    成本远低于少一份研究小结。失败不抛（返回空串，让上层用「未产出小结」）。
    """
    from langchain_core.messages import HumanMessage, SystemMessage

    prompt = (
        "你的检索轮次预算已用尽。请**只**基于下面的检索账本，输出 300 字以内的"
        "研究小结：初始假设、检索证据支持/推翻了哪条、仍不确定什么、结论倾向。\n\n"
        f"{ledger.to_prompt_text()}"
    )
    try:
        message = await llm.ainvoke(  # type: ignore[attr-defined]
            [
                SystemMessage(content="你是 A 股收盘溯源分析师，正在收尾研究阶段。"),
                HumanMessage(content=prompt),
            ],
            **meter_kwargs(),
        )
        content = getattr(message, "content", "")
        text = content if isinstance(content, str) else str(content)
        return text.strip()
    except Exception as e:  # noqa: BLE001
        logger.warning("on_demand_search_fallback_memo_failed", error=str(e))
        return ""


async def run_research_loop(
    llm: object,
    *,
    tools: list[BaseTool],
    system_prompt: str,
    human_content: str,
    as_of: datetime,
    structured_searches: dict[str, StructuredSearch] | None = None,
    side_tools: Sequence[BaseTool] | None = None,
    budget: SearchBudget | None = None,
    ledger: EvidenceLedger | None = None,
) -> tuple[str, EvidenceLedger]:
    """跑一轮「发现缺口 → 搜索 → 继续分析」的研究循环，返回 (研究小结, 证据账本)。

    用 ``create_agent`` 让模型自由选工具/写关键词（北极星 §1.1 原话），预算与账本
    由包装后的工具强制；轮次由三层共同约束（stop contract）：

    1. **语义预算**：搜索 ≤ N 次、同 query 去重（包装工具）；
    2. **软提示**：临近上限时 ``WrapUpNudgeMiddleware`` 注入「请收尾」，让模型自己
       把小结写出来（提高截断前的产出质量）；
    3. **硬终止**：``ModelCallLimitMiddleware(exit_behavior="end")`` 到点直接结束
       （不是抛异常），``recursion_limit`` 仅作最后保险。

    被硬切断且没有小结时，补一次无工具调用拿小结（``_fallback_memo``）。
    其它异常（provider 全挂等）向上抛，由调用方降级回旧链路。

    Args:
        side_tools: 只读型辅助工具（如 ``read_source``）——**不参与**预算与账本包装：
            它们读的是冻结快照，不产生新证据，也不该消耗检索配额。
        budget: 预算（默认：搜索 ≤3 / 轮次 = 搜索+1）；注入点便于测试与灰度调参
        ledger: 已有证据账本（P0-RK-04 定向补证复用本 run 的账本，append-only）；
            默认新建一个（旧链路语义不变）
    """
    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage, SystemMessage
    from langgraph.errors import GraphRecursionError

    budget = budget or SearchBudget()
    if ledger is None:
        ledger = EvidenceLedger(as_of)
    overrides = structured_searches or {}
    wrapped = [
        wrap_evidence_tool(tool, ledger, budget, structured_search=overrides.get(tool.name))
        for tool in tools
    ]
    wrapped.extend(side_tools or [])
    # llm 在本层保持 object（调用方/测试替身形态不一），运行时是 BaseChatModel。
    agent = create_agent(  # type: ignore[call-overload]
        model=llm,
        tools=wrapped,
        middleware=[
            WrapUpNudgeMiddleware(after_rounds=max(1, budget.max_rounds - 1)),
            ModelCallLimitMiddleware(run_limit=budget.max_rounds, exit_behavior="end"),
        ],
    )

    state: dict[str, Any] = {}
    try:
        async for chunk in agent.astream(
            {
                "messages": [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=human_content),
                ]
            },
            config={**meter_config(), "recursion_limit": budget.recursion_limit},
            stream_mode="values",
        ):
            if isinstance(chunk, dict):
                state = chunk
    except TokenBudgetExceededError as e:
        # 预算到顶：保留已有证据收尾，不当作失败（北极星 §3.8 第 2 条：结构化降级）
        logger.warning(
            "on_demand_search_token_budget_exhausted",
            max_rounds=budget.max_rounds,
            searches=budget.searches,
            error=str(e),
        )
    except GraphRecursionError:
        logger.warning(
            "on_demand_search_recursion_limit",
            max_rounds=budget.max_rounds,
            searches=budget.searches,
        )

    memo = _last_ai_text(state)
    if not memo:
        logger.info("on_demand_search_memo_fallback", searches=budget.searches)
        memo = await _fallback_memo(llm, ledger)

    logger.info(
        "on_demand_search_loop_done",
        searches=budget.searches,
        entries=len(ledger.entries),
        memo_chars=len(memo),
    )
    return memo, ledger
