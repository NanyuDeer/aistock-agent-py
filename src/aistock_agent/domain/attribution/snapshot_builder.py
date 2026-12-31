"""快照生成器 — 代码框架 + LLM 混合的流水线中间件

不是 agent，是 service。代码控制流程，LLM 只做语义判断。

代码层职责（确定性，不可被 LLM 覆盖）：
  - 文件读写（晨报/复盘/snapshot/manifest/rolling_stats）
  - JSON 组装
  - MA5/MA10/MA20 计算
  - manifest 维护
  - 板块字典第一级匹配
  - 异常降级

LLM 层职责（语义判断，Task 5 实现）：
  - 板块语义匹配（第二级）
  - 方向-强度打分
  - 归因相似度
  - 情绪分析

主入口：``build_snapshot(date_str)``
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import cast

import structlog
from langchain_core.messages import HumanMessage, SystemMessage

from aistock_agent.model.llm import get_deep_think
from aistock_agent.tools.data import sector_aliases_store
from aistock_agent.utils.date import shanghai_today

logger = structlog.get_logger()

# 存储路径
SNAPSHOT_DIR = Path("docs/agent-outputs/snapshots")
ROLLING_STATS_FILE = Path("docs/agent-outputs/rolling_stats.json")
MANIFEST_FILE = Path("docs/agent-outputs/manifest.json")
MORNING_DIR = Path("docs/agent-outputs/morning")
REVIEW_DIR = Path("docs/agent-outputs/review")

# LLM 4 维度评估 prompt（{{ }} 为 JSON 字面量大括号，str.format 不替换）
# {report_label} 默认「晨报」（晨报快照口径不变）；午/晚报评估传「午报」「晚报」。
_LLM_EVALUATION_PROMPT = """你是量化分析助手。对比{report_label}和复盘报告，
按以下4个维度评估，返回严格JSON格式。

## 输入
{report_label}报告：
{morning_text}

复盘报告：
{review_text}

代码未匹配的{report_label}板块：{unmatched_morning}
代码未匹配的复盘板块：{unmatched_review}

## 输出要求（严格JSON，不要有其他文本）

{{
  "dimension_2": {{
    "sectors": {{
      "<板块名>": {{"morning_score": <int>, "review_score": <int>, "deviation": <int>}}
    }},
    "direction_accuracy": <float 0到1>,
    "mean_deviation": <float>,
    "abs_mean_deviation": <float>
  }},
  "dimension_3": {{
    "sectors": {{
      "<板块名>": {{"similarity": <int>, "morning_cause": "<str>", "review_cause": "<str>"}}
    }},
    "attribution_match_rate": <float 0到1>
  }},
  "dimension_4": {{
    "morning_sentiment": <float -1到1>,
    "review_sentiment": <float -1到1>,
    "bias": <float 晨报减复盘>
  }},
  "new_aliases": {{
    "<标准板块名>": ["<别名1>", "<别名2>"]
  }}
}}

## 评分标准
- morning_score/review_score: -5(极度看空) 到 +5(极度看多)
- similarity: 1(完全不同) 到 5(完全一致)
- sentiment: -1(极度悲观) 到 +1(极度乐观)
- new_aliases: 代码未匹配的板块中，语义等价的板块对（用于扩充字典）
"""


def _load_aliases() -> dict[str, list[str]]:
    """加载板块别名字典（仓库文件 + 运行时学习文件合并，仓库优先）

    单点合并在 ``sector_aliases_store.load_merged_aliases``：人工维护的
    sector_aliases.json 是权威，运行时学到的 sector_aliases_learned.json 只补充
    仓库里不存在的标准名与别名；learned 缺失/损坏时退化为仓库内容（不抛错）。
    """
    try:
        return sector_aliases_store.load_merged_aliases()
    except Exception as e:  # pragma: no cover - load_merged_aliases 已 fail-safe
        logger.warning("load_aliases_failed", error=str(e))
        return {}


def load_sector_aliases() -> dict[str, list[str]]:
    """公开入口：加载板块别名字典（供 iterate 多时段评估等复用同一份字典）。"""
    return _load_aliases()


def extract_sectors_from_text(content: str) -> list[str]:
    """公开入口：从报告文本提取板块清单（SECTOR_LIST 标记块 → 表格/列表正则）。"""
    return _extract_sectors(content)


def _find_report(directory: Path, date_str: str) -> Path | None:
    """在目录中查找指定日期的报告文件（前缀匹配 YYYY-MM-DD）"""
    if not directory.exists():
        return None
    for filepath in sorted(directory.glob(f"{date_str}-*.md"), reverse=True):
        return filepath
    return None


def _norm_sector_name(name: str) -> str:
    """去常见后缀（概念/板块/行业/指数）后的核心名，用于粗/细粒度包含匹配。"""
    name = name.strip()
    for suffix in ("概念", "板块", "行业", "指数"):
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[: -len(suffix)]
    return name.strip("/").strip()


def _has_contains_match(name: str, norms: set[str]) -> bool:
    """name 与任一规范化板块名存在双向包含关系（如 半导体 ↔ 半导体设备）。

    仅作为别名字典匹配的补充兜底：morning 用粗粒度方向（AI/CPO/半导体），
    review 用行情细粒度概念（存储芯片/光刻机），纯字典精确匹配会全部落空。
    """
    n = _norm_sector_name(name)
    if len(n) < 2:
        return False
    for other in norms:
        if len(other) < 2:
            continue
        if n in other or other in n:
            return True
    return False


def match_sectors_code_level(
    morning_sectors: list[str],
    review_sectors: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """第一级板块匹配：代码字典精确匹配

    使用 sector_aliases.json 做别名映射，将晨报和复盘的板块列表匹配。

    一个别名可能对应多个标准名（如"贵金属"同时是黄金和白银的别名），
    因此采用标准名集合求交：只要两边存在公共标准名即视为命中。
    这避免了 last-write-wins 字典在别名碰撞时丢失映射的问题。

    Args:
        morning_sectors: 晨报提及的板块名称列表
        review_sectors: 复盘提及的板块名称列表

    Returns:
        (overlap_hits, missing_in_morning, over_focused)
        - overlap_hits: 两份报告都提及的板块（晨报名称）
        - missing_in_morning: 复盘有但晨报没有的板块（复盘名称）
        - over_focused: 晨报有但复盘没有的板块（晨报名称）
    """
    aliases = _load_aliases()

    # 构建别名 → 标准名集合（一对多：如"贵金属"同时归属黄金与白银）
    alias_to_standards: dict[str, set[str]] = {}
    for standard, alias_list in aliases.items():
        alias_to_standards.setdefault(standard, set()).add(standard)
        for alias in alias_list:
            alias_to_standards.setdefault(alias, set()).add(standard)

    def standards_for(name: str) -> set[str]:
        # 未登记的板块名自成一个标准名
        return alias_to_standards.get(name, {name})

    # 汇集两边的全部标准名，用于判断单个板块是否被对侧覆盖
    morning_all: set[str] = set()
    for s in morning_sectors:
        morning_all |= standards_for(s)
    review_all: set[str] = set()
    for s in review_sectors:
        review_all |= standards_for(s)

    # 规范化名集合，用于粗/细粒度包含匹配兜底
    morning_norms = {_norm_sector_name(s) for s in morning_sectors}
    review_norms = {_norm_sector_name(s) for s in review_sectors}

    overlap: list[str] = []
    over_focused: list[str] = []
    for s in morning_sectors:
        if (standards_for(s) & review_all) or _has_contains_match(s, review_norms):
            overlap.append(s)
        else:
            over_focused.append(s)

    missing: list[str] = []
    for s in review_sectors:
        if not (standards_for(s) & morning_all) and not _has_contains_match(s, morning_norms):
            missing.append(s)

    return overlap, missing, over_focused


def calculate_ma(records: list[dict[str, float]], window: int) -> dict[str, float]:
    """计算滑动平均指标

    Args:
        records: manifest 中的历史记录列表（每条含 hit_rate 等指标）
        window: 窗口大小（5/10/20）

    Returns:
        包含 hit_rate, direction_accuracy, mean_deviation,
        attribution_match_rate, sentiment_bias 的平均值字典
    """
    if not records:
        return {
            "hit_rate": 0.0,
            "direction_accuracy": 0.0,
            "mean_deviation": 0.0,
            "attribution_match_rate": 0.0,
            "sentiment_bias": 0.0,
        }

    # 取最近 window 条记录
    recent = records[-window:]
    count = len(recent)

    keys = ["hit_rate", "direction_accuracy", "mean_deviation",
            "attribution_match_rate", "sentiment_bias"]

    return {key: sum(r.get(key, 0.0) for r in recent) / count for key in keys}


def update_manifest(
    existing: dict[str, object],
    new_record: dict[str, object],
) -> dict[str, object]:
    """追加新记录到 manifest

    Args:
        existing: 现有 manifest 数据 ``{"records": [...]}``
        new_record: 新记录

    Returns:
        更新后的 manifest
    """
    records = existing.get("records", [])
    if not isinstance(records, list):
        records = []
    records.append(new_record)
    return {"records": records}


def update_rolling_stats(manifest: dict[str, object]) -> dict[str, object]:
    """根据 manifest 计算 rolling_stats

    Args:
        manifest: 完整 manifest 数据

    Returns:
        更新后的 rolling_stats
    """
    records = manifest.get("records", [])
    if not isinstance(records, list):
        records = []

    return {
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "ma5": calculate_ma(records, 5),
        "ma10": calculate_ma(records, 10),
        "ma20": calculate_ma(records, 20),
    }


# LLM 维度默认值（字段缺失或类型校验失败时降级使用）
_DEFAULT_DIM2: dict[str, object] = {
    "sectors": {},
    "direction_accuracy": 0.0,
    "mean_deviation": 0.0,
    "abs_mean_deviation": 0.0,
}
_DEFAULT_DIM3: dict[str, object] = {
    "sectors": {},
    "attribution_match_rate": 0.0,
}
_DEFAULT_DIM4: dict[str, object] = {
    "morning_sentiment": 0.0,
    "review_sentiment": 0.0,
    "bias": 0.0,
}


def _validate_llm_dimension(
    parsed_value: object,
    default: dict[str, object],
    numeric_fields: list[str],
) -> dict[str, object]:
    """校验 LLM 返回的单个维度结构，类型不符则降级到默认值

    全局约束要求"代码层做 JSON 解析 + schema 校验"。json.loads 只保证
    是合法 JSON，不保证结构正确（如 dimension_2 可能是字符串而非 dict，
    direction_accuracy 可能是字符串而非数值）。此函数做轻量 schema 校验：
      - parsed_value 必须是 dict，否则整维降级
      - numeric_fields 中的字段必须是 int/float（排除 bool，因为
        isinstance(True, int) 为真，但布尔值用于数值字段属于结构错误），
        否则该字段降级为默认值
    任何校验失败均记录 warning，便于排查 LLM 输出质量问题。
    """
    if not isinstance(parsed_value, dict):
        logger.warning(
            "llm_dim_invalid_type",
            expected="dict",
            actual=type(parsed_value).__name__,
        )
        return dict(default)

    # 用默认值补全缺失字段，再覆盖 LLM 返回值
    merged: dict[str, object] = dict(default)
    for key, value in parsed_value.items():
        merged[key] = value

    # 校验数值字段类型
    for field in numeric_fields:
        val = merged.get(field)
        if not isinstance(val, int | float) or isinstance(val, bool):
            logger.warning(
                "llm_numeric_field_invalid",
                field=field,
                actual=type(val).__name__ if val is not None else "None",
            )
            merged[field] = default[field]

    return merged


def llm_evaluate_dimensions(
    morning_text: str,
    review_text: str,
    unmatched_morning: list[str],
    unmatched_review: list[str],
    *,
    report_label: str = "晨报",
    learn_aliases: bool = True,
) -> dict[str, object]:
    """LLM 4 维度评估（维度2/3/4 + 板块语义匹配第二级）

    维度1（板块重叠度）由代码层完成，不在此函数中。

    Args:
        morning_text: 晨报全文（多时段评估时为该时段简报全文）
        review_text: 复盘全文
        unmatched_morning: 代码层未匹配的晨报板块（供 LLM 语义匹配）
        unmatched_review: 代码层未匹配的复盘板块（供 LLM 语义匹配）
        report_label: 报告称呼（默认「晨报」；午/晚报评估传「午报」「晚报」）
        learn_aliases: 是否把 new_aliases 回写共享别名字典（午/晚报评估传 False，
            避免时段评估改变晨报板块匹配的确定性）

    Returns:
        包含 dimension_2/3/4 和 new_aliases 的字典。
        LLM 失败时返回降级结果（零值 + error 标记）。
    """
    try:
        prompt = _LLM_EVALUATION_PROMPT.format(
            report_label=report_label,
            morning_text=morning_text[:3000],
            review_text=review_text[:3000],
            unmatched_morning=str(unmatched_morning),
            unmatched_review=str(unmatched_review),
        )

        llm = get_deep_think()
        response = llm.invoke([
            SystemMessage(content="你是量化分析助手。"),
            HumanMessage(content=prompt),
        ])
        # response.content 类型为 str | list[str | dict[...]]，json.loads 需要 str
        raw_content = response.content if hasattr(response, "content") else str(response)
        content = raw_content if isinstance(raw_content, str) else str(raw_content)

        parsed = json.loads(content)

        # schema 校验：每个维度必须是 dict，数值字段必须是数字，否则降级
        # （parsed 来自 json.loads 返回 Any，传入 object 参数安全）
        result: dict[str, object] = {
            "dimension_2": _validate_llm_dimension(
                parsed.get("dimension_2"),
                _DEFAULT_DIM2,
                ["direction_accuracy", "mean_deviation", "abs_mean_deviation"],
            ),
            "dimension_3": _validate_llm_dimension(
                parsed.get("dimension_3"),
                _DEFAULT_DIM3,
                ["attribution_match_rate"],
            ),
            "dimension_4": _validate_llm_dimension(
                parsed.get("dimension_4"),
                _DEFAULT_DIM4,
                ["morning_sentiment", "review_sentiment", "bias"],
            ),
            "new_aliases": parsed.get("new_aliases", {}),
        }

        # 追加新别名到运行时学习文件
        # 观察集合 = 代码未匹配的板块名单（晨报 over_focused ∪ 复盘 missing）：
        # new_aliases 的语义就是"代码未匹配的板块对"，标准名与别名都应出现在该名单中
        new_aliases = cast(dict[str, list[str]], result["new_aliases"])
        if new_aliases and learn_aliases:
            observed_sectors = set(unmatched_morning) | set(unmatched_review)
            _append_new_aliases(new_aliases, observed_sectors)

        return result

    except Exception as e:
        logger.warning("llm_evaluate_failed", error=str(e))
        return {
            "dimension_2": dict(_DEFAULT_DIM2),
            "dimension_3": dict(_DEFAULT_DIM3),
            "dimension_4": dict(_DEFAULT_DIM4),
            "new_aliases": {},
            "error": str(e),
        }


def _append_new_aliases(
    new_aliases: dict[str, list[str]],
    observed_sectors: set[str],
) -> None:
    """将 LLM 发现的新别名追加到运行时学习文件 sector_aliases_learned.json

    **绝不写回 sector_aliases.json**：那是人工维护的权威字典，运行时回写会让服务器
    工作区长期脏、`git pull` 必然冲突（历史事故，2026-09-18 修复）。

    LLM 输出的 ``new_aliases`` 未经 ``_validate_llm_dimension`` 校验
    （它不属于 4 个评估维度），因此必须在此处独立校验：
      - 结构：每个标准名对应的别名值必须是 ``list``，否则跳过该条目
        （若为字符串，``for alias in aliases`` 会逐字符迭代，静默损坏字典）；
        每个别名必须是 ``str``，否则跳过该别名。
      - 观察范围：标准名与该标准名的每个别名都必须出现在本次观察到的板块名单
        （``observed_sectors``）中，否则丢弃并 warning（``alias_rejected_not_observed``）。
        本函数的语义是"代码未匹配的**板块对**"，自由文本词汇（如"资金面""小盘风格"）
        不属于板块名，必须被此校验拦下。

    校验失败时记录 warning，便于排查 LLM 输出质量问题。
    """
    try:
        existing = sector_aliases_store.load_learned_aliases()
        updated = False
        for standard, aliases in new_aliases.items():
            if not isinstance(aliases, list):
                # 非列表值（如字符串）会导致逐字符迭代，损坏字典，必须拒绝
                logger.warning(
                    "aliases_value_not_list",
                    standard=standard,
                    actual_type=type(aliases).__name__,
                )
                continue
            if standard not in observed_sectors:
                # 标准名本身不在观察到的板块名单中 → 整条丢弃
                logger.warning(
                    "alias_rejected_not_observed",
                    standard=standard,
                    alias=standard,
                )
                continue
            accepted: list[str] = []
            for alias in aliases:
                if not isinstance(alias, str):
                    logger.warning(
                        "alias_not_str",
                        standard=standard,
                        actual_type=type(alias).__name__,
                    )
                    continue
                if alias not in observed_sectors:
                    logger.warning(
                        "alias_rejected_not_observed",
                        standard=standard,
                        alias=alias,
                    )
                    continue
                accepted.append(alias)
            if not accepted:
                continue
            if standard not in existing:
                existing[standard] = []
            for alias in accepted:
                if alias not in existing[standard]:
                    existing[standard].append(alias)
                    updated = True
        if updated:
            sector_aliases_store.LEARNED_ALIASES_FILE.write_text(
                json.dumps(existing, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            logger.info("aliases_learned", new_count=len(new_aliases))
    except Exception as e:
        logger.warning("append_aliases_failed", error=str(e))


def build_snapshot(date_str: str | None = None) -> dict[str, object]:
    """构建当日快照（代码层 + LLM 评估）

    本函数实现代码层职责：文件I/O、板块匹配、JSON组装、持久化。
    成功路径（晨报+复盘都存在）调用 llm_evaluate_dimensions 填充维度2/3/4。
    降级路径（文件缺失）返回零值快照，不调用 LLM。

    Args:
        date_str: 日期字符串 YYYY-MM-DD，默认今天

    Returns:
        快照字典。文件不存在时返回降级快照（标注 error）。
    """
    if date_str is None:
        # 默认报告日取上海自然日（与归档文件名日期前缀同源，见 archiver）
        date_str = shanghai_today().isoformat()

    # 查找晨报和复盘文件
    morning_file = _find_report(MORNING_DIR, date_str)
    review_file = _find_report(REVIEW_DIR, date_str)

    if not morning_file or not review_file:
        logger.warning(
            "snapshot_missing_reports",
            date=date_str,
            has_morning=bool(morning_file),
            has_review=bool(review_file),
        )
        return {
            "date": date_str,
            "morning_file": str(morning_file) if morning_file else "",
            "review_file": str(review_file) if review_file else "",
            "error": "missing_reports",
            "dimension_1_coverage": {
                "overlap_hits": [],
                "missing_in_morning": [],
                "over_focused": [],
                "hit_rate": 0.0,
                "new_coverage_rate": 0.0,
            },
            "dimension_2_direction": {
                "sectors": {},
                "direction_accuracy": 0.0,
                "mean_deviation": 0.0,
                "abs_mean_deviation": 0.0,
            },
            "dimension_3_attribution": {
                "sectors": {},
                "attribution_match_rate": 0.0,
            },
            "dimension_4_sentiment": {
                "morning_sentiment": 0.0,
                "review_sentiment": 0.0,
                "bias": 0.0,
            },
        }

    # 读取报告内容
    morning_content = morning_file.read_text(encoding="utf-8")
    review_content = review_file.read_text(encoding="utf-8")

    # 第一级板块匹配（代码字典）
    # 板块名称从报告附录B表格中提取（简单正则，LLM 层在 Task 5 补充语义匹配）
    morning_sectors = _extract_sectors(morning_content)
    review_sectors = _extract_sectors(review_content)

    overlap, missing, over_focused = match_sectors_code_level(
        morning_sectors, review_sectors
    )

    total_morning = len(morning_sectors)
    total_review = len(review_sectors)
    hit_rate = len(overlap) / total_morning if total_morning > 0 else 0.0
    new_coverage_rate = len(missing) / total_review if total_review > 0 else 0.0

    # LLM 4 维度评估（维度2/3/4 + 语义匹配）
    # over_focused=晨报有但复盘没有=morning-only→unmatched_morning；
    # missing=复盘有但晨报没有=review-only→unmatched_review
    llm_result = llm_evaluate_dimensions(
        morning_content, review_content,
        over_focused, missing,
    )

    # 组装完整快照
    snapshot: dict[str, object] = {
        "date": date_str,
        "morning_file": str(morning_file),
        "review_file": str(review_file),
        "dimension_1_coverage": {
            "overlap_hits": overlap,
            "missing_in_morning": missing,
            "over_focused": over_focused,
            "hit_rate": round(hit_rate, 4),
            "new_coverage_rate": round(new_coverage_rate, 4),
        },
        "dimension_2_direction": llm_result["dimension_2"],
        "dimension_3_attribution": llm_result["dimension_3"],
        "dimension_4_sentiment": llm_result["dimension_4"],
    }

    # 评估失败保留诊断，不能把默认零值写入晨报历史窗口。
    if "error" in llm_result:
        snapshot["evaluation_error"] = "evaluation_failed"
    _save_snapshot(snapshot, date_str)
    if "evaluation_error" not in snapshot:
        _update_manifest_and_rolling(snapshot, date_str)

    return snapshot


def _extract_sectors(content: str) -> list[str]:
    """从报告文本中提取板块名称

    策略（按优先级）：
    1. 优先解析 `<!--SECTOR_LIST_START-->...<!--SECTOR_LIST_END-->` 标记块（review prompt 附录E）
    2. 回退到正则匹配 Markdown 表格 + 列表项 + 黑名单过滤
    """
    seen: set[str] = set()
    sectors: list[str] = []

    # --- 优先路径：结构化板块清单（review prompt 附录E） ---
    sector_list_match = re.search(
        r"<!--SECTOR_LIST_START-->\s*\n(.*?)\n\s*<!--SECTOR_LIST_END-->",
        content, re.DOTALL,
    )
    if sector_list_match:
        for line in sector_list_match.group(1).split("\n"):
            name = line.strip().lstrip("- ").strip("* ").strip()
            if name and name not in seen and len(name) <= 15:
                seen.add(name)
                sectors.append(name)
        if sectors:
            return sectors

    # --- 回退路径：正则 + 黑名单过滤 ---
    _noise_terms: set[str] = {
        "维度", "板块", "板块名称", "指数", "事件名称",
        "序号", "强势方向", "承压方向", "噪音事件",
        "品种", "事件", "指标", "市场",
        "**涨停结构**", "**焦点个股**", "**债市信号**", "**ETF异动**",
        "涨停结构", "焦点个股", "债市信号", "ETF异动",
        "整体指数层面", "与外盘联动弱",
        # 晨报全球市场表格常见词（非A股板块）
        "标普500", "纳斯达克", "道琼斯", "日经225", "韩国KOSPI",
        "MSCI亚太指数", "恒生指数",
        "黄金", "原油", "布伦特", "WTI",
        "美元", "美元/人民币", "美元指数",
        "日元", "欧元",
        "北向资金", "融资融券",
        "地缘风险", "亚太早盘情绪", "全球宏观预期",
    }

    def _is_noise(name: str) -> bool:
        """判断提取到的名称是否为噪音"""
        stripped = name.strip()
        if not stripped:
            return True
        # Markdown 加粗包裹 → 比较前后 strip('* ')
        cleaned = stripped.strip("* ").strip()
        if cleaned in _noise_terms:
            return True
        # 排除纯序号/符号：**①**、1、2、--
        if len(cleaned) <= 2 and not any("\u4e00" <= c <= "\u9fff" for c in cleaned):
            return True
        # 排除分隔符行（表格 |---|）
        if cleaned.startswith("---"):
            return True
        return False

    # 匹配表格行：| 板块名称 | 涨跌幅 | ...
    table_pattern = r"^\|\s*([^|]+?)\s*\|"
    for match in re.finditer(table_pattern, content, re.MULTILINE):
        name = match.group(1).strip()
        if _is_noise(name):
            continue
        # 去 Markdown 加粗包裹：**半导体/存储芯片** → 半导体/存储芯片
        cleaned = name.strip("* ").strip()
        if cleaned not in seen and len(cleaned) <= 15:  # 板块名不超过15字
            seen.add(cleaned)
            sectors.append(cleaned)

    # 匹配列表项：- 板块名：或 - 板块名（
    list_pattern = r"^-\s*([^\s：()（）]+)"
    for match in re.finditer(list_pattern, content, re.MULTILINE):
        name = match.group(1).strip()
        if _is_noise(name):
            continue
        cleaned = name.strip("* ").strip()
        if cleaned and len(cleaned) <= 10 and cleaned not in seen:
            seen.add(cleaned)
            sectors.append(cleaned)

    return sectors


def _save_snapshot(snapshot: dict[str, object], date_str: str) -> None:
    """保存快照到文件"""
    try:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        filepath = SNAPSHOT_DIR / f"{date_str}.json"
        filepath.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        logger.info("snapshot_saved", path=str(filepath))
    except Exception as e:
        logger.error("snapshot_save_failed", error=str(e))


def _update_manifest_and_rolling(snapshot: dict[str, object], date_str: str) -> None:
    """更新 manifest 和 rolling_stats

    snapshot 顶层为 ``dict[str, object]``，嵌套维度字典取值需 ``cast`` 到
    ``dict[str, object]`` 才能下标访问（mypy strict 下 object 不可下标）。
    运行时结构由 build_snapshot 保证。
    """
    try:
        # 读取现有 manifest
        manifest: dict[str, object] = {"records": []}
        if MANIFEST_FILE.exists():
            manifest = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))

        # 追加新记录
        dim1 = cast(dict[str, object], snapshot["dimension_1_coverage"])
        dim2 = cast(dict[str, object], snapshot["dimension_2_direction"])
        dim3 = cast(dict[str, object], snapshot["dimension_3_attribution"])
        dim4 = cast(dict[str, object], snapshot["dimension_4_sentiment"])
        new_record: dict[str, object] = {
            "date": date_str,
            "snapshot_file": str(SNAPSHOT_DIR / f"{date_str}.json"),
            "hit_rate": dim1["hit_rate"],
            "direction_accuracy": dim2["direction_accuracy"],
            "mean_deviation": dim2["mean_deviation"],
            "attribution_match_rate": dim3["attribution_match_rate"],
            "sentiment_bias": dim4["bias"],
        }
        manifest = update_manifest(manifest, new_record)
        MANIFEST_FILE.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST_FILE.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 更新 rolling_stats
        rolling = update_rolling_stats(manifest)
        ROLLING_STATS_FILE.write_text(
            json.dumps(rolling, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        logger.error("manifest_update_failed", error=str(e))
