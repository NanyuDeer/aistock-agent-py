"""外围/国内事件地域判定（纯函数，零 LLM）— 单一真源。"""

from __future__ import annotations

import re
from typing import Any

from aistock_agent.tools.data.stock_basic_index import match_stock_names

# 源白名单：这些源整体视为外围资讯
_PERIPHERAL_SOURCES: frozenset[str] = frozenset({"global_markets"})

# 混合源：同一来源同时发布境内/海外快讯，整源白名单会误伤境内事实。
# 2026-11-04 生产事故：jin10 的「沪深两市成交额」「科创半导体ETF」被标
# peripheral，复盘校验拒绝引用，3 次重试后整份报告降级且不落库。
_MIXED_SOURCES: frozenset[str] = frozenset(
    {
        "jin10",
        # 检索通道（A2 按需搜索）：搜索引擎/快讯工具**天然混合**境内与海外内容，
        # 整源白名单必然误判——按内容（境内强标记 > 海外宏观强词）重算才对。
        # SourceRecord.provider 实际会落成 tavily / anysearch 等短名，不能只认
        # 工具注册名 tavily_finance_search。
        "tavily",
        "anysearch",
        "tavily_finance_search",
        "search_cls_news",
        "get_cls_news",
    }
)

# 混合源的境内强标记（高精度）：只收 A 股/境内政策的明确特征，避免把
# 「美国财政部」「日本央行」这类海外新闻误判为境内；未命中时回退 unknown，
# 不再整源回落 peripheral。
_DOMESTIC_MARKERS: tuple[str, ...] = (
    "A股", "沪深", "两市", "上证", "深证", "创业板", "科创", "中证", "北交所",
    "涨停", "跌停", "板块", "北向资金", "主力资金", "融资融券", "龙虎榜",
    "国内期货", "上交所", "深交所", "人民银行", "证监会", "发改委", "工信部",
    "国资委", "商务部", "我国", "国内", "离岸人民币", "在岸人民币", "人民币",
    # 境内基金/资管监管（2026-12-01：中基协新规被误判 unknown→peripheral，
    # 复盘影子 domestic_macro_policy 引用被拒）
    "中基协", "基金业协会", "公募基金", "私募基金",
    # 境内货币政策工具（2026-11-20：金十「LPR 按兵不动」因「降息」被误判
    # 外围，复盘引用被拒 → 整份复盘失败；这些词只用于境内政策语境）
    "LPR", "贷款市场报价利率", "政策利率", "公开市场操作", "逆回购", "MLF",
    "降准", "存款准备金率",
    # 地方/中央党政机关（2026-12-03 生产事故：金十「深圳市委常委会」被存量为
    # peripheral，复盘新链引用 domestic_macro_policy 被拒；这类词精度高，优先于
    # 文中的「亚太」「APEC」等海外宏观词）。
    "市委", "省委", "省政府", "常委会", "国务院", "地方政府", "产业创新",
    "现代化产业体系",
)

# 境内「央行」：排除海外央行前缀与「日央行」简称，避免把日本/欧洲央行
# 误判境内（境外内容宁可 unknown，也不冒充境内）。
_DOMESTIC_CB_RE = re.compile(
    r"(?<!日)(?<!日本)(?<!欧洲)(?<!英国)(?<!美国)(?<!韩国)(?<!澳洲)"
    r"(?<!加拿大)(?<!瑞士)央行"
)

# 海外宏观强词（宏观域；刻意与 event_scoring 的 A 股强/弱词表分离）
OVERSEAS_MACRO_KEYWORDS: tuple[str, ...] = (
    "美联储", "联储", "鲍威尔", "加息", "降息", "非农", "CPI", "PCE", "美债",
    "国债收益率", "美元指数", "离岸人民币", "汇率", "欧央行", "日央行", "日经",
    "韩国", "KOSPI", "亚太", "OPEC", "布伦特", "隔夜美股", "纳指", "标普", "道琼斯",
    "关税", "制裁", "地缘",
)

# 「日央行」是日本央行简称，但「N日央行」（日期 + 境内央行）会天然拼出该
# 子串：2026-11-06 生产事故，「2026年11月2日央行、金融监管总局…」被判外围，
# 复盘引用被 _validate_origin_consumption 拒绝，整份报告降级。故「日央行」
# 单独走正则：前置为数字或日期词时不命中，其余文本保持原有召回。
_JAPAN_CB_SHORTHAND_RE = re.compile(r"(?<![\d昨今当次本])日央行")


def _matches_overseas_macro(text: str) -> bool:
    """海外宏观强词命中（「日央行」防日期拼接误判，其余关键词仍纯子串）。"""
    if _JAPAN_CB_SHORTHAND_RE.search(text):
        return True
    return any(k in text for k in OVERSEAS_MACRO_KEYWORDS if k != "日央行")


def is_mixed_source(source: str) -> bool:
    """混合源判定：存量地域标签不可信，读写路径都应按内容重算。"""
    return str(source or "").strip() in _MIXED_SOURCES


def derive_event_origin(source: str, title: str, summary: str) -> tuple[str, str, float]:
    """判定事件地域：peripheral / domestic / unknown。

    优先级：
    - 整体外围源 > 其余规则；
    - 混合源：境内强标记（mixed_source_rule）> 海外宏观强词（content_rule）
      > 股票实体命中（entity_rule）> unknown（不默认 domestic）；
    - 其他源：海外宏观强词 > 股票实体命中 > unknown（不默认 domestic）。
    """

    def _fmt(s: str) -> str:
        return str(s or "").strip()

    src = _fmt(source)
    if src in _PERIPHERAL_SOURCES:
        return ("peripheral", "source_whitelist", 0.95)
    text = f"{_fmt(title)} {_fmt(summary)}"
    if src in _MIXED_SOURCES:
        if any(k in text for k in _DOMESTIC_MARKERS) or _DOMESTIC_CB_RE.search(text):
            return ("domestic", "mixed_source_rule", 0.85)
    if _matches_overseas_macro(text):
        return ("peripheral", "content_rule", 0.7)
    if match_stock_names(text):
        return ("domestic", "entity_rule", 0.8)
    return ("unknown", "unknown", 0.0)  # 不默认 domestic


def resolve_record_origin(
    source: str,
    title: str,
    summary: str,
    stored_origin: str | None = None,
) -> str:
    """消费侧的统一地域解析：混合源/无存量标签时按内容重算。

    为什么需要它：SourceRecord 里的 ``origin`` 可能是旧版整源白名单写下的
    peripheral；``_validate_origin_consumption`` 若直接信任旧标签，就会把
    金十的境内政策证据拒掉。混合源必须读时重算。
    """
    if is_mixed_source(source) or not stored_origin:
        return derive_event_origin(source, title, summary)[0]
    return stored_origin


def is_peripheral(ev: dict[str, Any]) -> bool:
    """谓词：读时重算后的 event_origin 是否为 peripheral（唯一入口）。

    已带 event_origin 字段则直接读取；缺省或混合源时按源/标题/摘要重算
    （混合源存量标签可能是整源白名单误判，必须按内容重判）。
    """
    source = str(ev.get("source") or "")
    origin = ev.get("event_origin")
    if not origin or is_mixed_source(source):
        origin = derive_event_origin(
            source, str(ev.get("title") or ""), str(ev.get("summary") or "")
        )[0]
    return origin == "peripheral"
