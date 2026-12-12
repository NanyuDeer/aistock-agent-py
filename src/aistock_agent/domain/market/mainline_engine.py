"""主线判定确定性引擎（spec §5.1）——纯函数 + 常量，无 IO 判定；IO 取数在 worker。

阈值一律绝对锚定（H1），禁止 min-max 批内归一。
"""
from __future__ import annotations

import json
import logging
import os
import re
from math import isfinite
from pathlib import Path
from typing import Any

from aistock_agent.config import settings
from aistock_agent.schemas.rhythm_master import CandidateOutlook
from aistock_agent.utils.paths import package_data_dir

logger = logging.getLogger(__name__)

DEFAULT_CANDIDATES_PATH = (
    package_data_dir() / "mainline_candidates.json"
)


def resolve_candidates_path(
    *,
    env_value: str | None = None,
    settings_value: str | None = None,
) -> Path:
    """候选清单路径优先级：显式 env > settings（.env.*）> 默认 v5 基线。

    生产用 pydantic-settings 读 `.env.production`，它不会把配置回写 os.environ；
    若只认 os.environ，运维把 MAINLINE_CANDIDATES_PATH 写进 env 文件也不生效
    （2026-12-10 实测：生产一直加载 5 条冻结基线而非 35 条活动配置）。
    """
    raw = env_value or settings_value
    return Path(raw) if raw else DEFAULT_CANDIDATES_PATH


CANDIDATES_PATH = resolve_candidates_path(
    env_value=os.environ.get("MAINLINE_CANDIDATES_PATH"),
    settings_value=settings.mainline_candidates_path,
)

# ---- 阈值表（spec T1 / T2，本文件为唯一权威）----
RET_WINDOW = 20            # 累计涨幅窗口（交易日）
QUICK_RET_WINDOW = 5      # 短期确认窗口（佐证）
MA20_MIN_BARS = 20        # 候选板块最少 K 线根数
MIN_CANDIDATES = 3        # 有效候选数下限
EXCESS_WEAK = 0.0         # 跑赢基准下限（%）
EXCESS_STRONG = 5.0       # 强主线下限（%）
GAP_EXCESS = 2.0          # Top1-Top2 超额间距下限（pct）
SECTOR_BREAKDOWN_MIN_BARS = 65
SECTOR_BREAKDOWN_MA_WINDOW = 20
SECTOR_BREAKDOWN_ARM_DAYS = 3

# §5.10.3 名称一致性：板名归一化仅用于"相等比较"，不用于展示
_BOARD_NAME_NOISE_RE = re.compile(r"[\s【】（）()·\-—_/]+")


def normalize_board_name(name: str) -> str:
    """板名归一：去空白/括号/连接符 + 小写。"""
    return _BOARD_NAME_NOISE_RE.sub("", (name or "")).lower()


def candidate_name_matches(candidate: dict[str, Any], board_name: str) -> bool:
    """候选名一致性（spec §5.10.3）：`name` 或 `aliases` 之一归一化后与板名相等。

    单靠"代码 ∈ 板块表"会放行"代码存在但语义错"的板块（§5.10.1 实测：占位代码
    分别指向医美概念 / 烟草 / 换电概念且日 K 完整）→ 会用无关板块行情产出错误主线。
    """
    board = normalize_board_name(board_name)
    if not board:
        return False
    pool = [str(candidate.get("name") or "")]
    pool += [str(a) for a in (candidate.get("aliases") or [])]
    return any(normalize_board_name(p) == board for p in pool)


def build_mainline_notes(
    *,
    valid_count: int,
    min_candidates: int,
    code_skipped: int,
    name_skipped: int,
    thin_skipped: int,
    fetch_failed: int,
    unscorable: int = 0,
) -> list[str]:
    """主线留痕文案（硬约束 12：取数失败不得被归因为"序列不足"）。

    取数失败（路由非 200 / 网络异常 → None）与数据不足（行数 < MA20_MIN_BARS）
    是两类不同根因，混写会把排查方向带偏——2026-09-19 生产实测：Python 传 ISO 日期
    致路由恒 400，却被写成"5 个板块数据太短"，使团队误判为数据问题。四类根因
    （代码对不上 / 名字不符 / 数据太短 / 取数失败）逐项列出，不合并成一句笼统归因。
    """
    notes: list[str] = []
    if name_skipped:
        notes.append(f"有 {name_skipped} 个板块名字对不上，已剔除")
    if fetch_failed:
        notes.append(f"有 {fetch_failed} 个板块数据取不到")
    if valid_count < min_candidates:
        detail = (
            f"{code_skipped} 个代码对不上、{name_skipped} 个名字不符、"
            f"{thin_skipped} 个数据太短"
        )
        if fetch_failed:
            detail += f"、{fetch_failed} 个取数失败"
        notes.append(
            f"主线板块不够用（只凑到 {valid_count} 个，至少需要 {min_candidates} 个）：{detail}"
        )
    # 入库门槛（MA20_MIN_BARS）与可评分门槛（RET_WINDOW+1）是两道不同语义的闸门：
    # 恰好 20 根的候选能进 valid、却算不出超额（_excess_pct 需 window+1 根）→ 会被
    # 静默丢弃并让最终文案误报"候选齐备但无清晰主线"。此处独立留痕以拆开归因。
    if unscorable:
        notes.append(f"有 {unscorable} 个板块 K 线太短，算不出超额")
    return notes


def load_mainline_candidates() -> tuple[bool, list[dict[str, Any]]]:
    """加载候选清单。失败返回 (False, [])，且【失败不缓存】（H5/H7 不静默降级）。

    用模块级函数而非 lru_cache：失败时不得把空表缓存（对齐 sector_resolver 修复，
    spec §5.6）。
    """
    try:
        raw = json.loads(CANDIDATES_PATH.read_text(encoding="utf-8"))
        cands = raw.get("candidates", [])
        valid = [c for c in cands if isinstance(c, dict)
                 and c.get("name") and c.get("group") and c.get("tag_code")]
        if not valid:
            logger.warning("主线候选清单为空（mainline_candidates.json）")
            return False, []
        # 确定性去重（tag_code 与板名归一化双唯一）：保留**文件中首次出现**者（文件即
        # 已声明的顺序语义），重复项计数留痕。刻意不用 fail-close —— 单条配置错误不应
        # 关闭整条主线能力（对齐"降级必留痕、不静默"，且避免把"重复项"误报为"清单缺失"）。
        deduped: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        seen_names: set[str] = set()
        dropped = 0
        for c in valid:
            code = str(c.get("tag_code") or "")
            nname = normalize_board_name(str(c.get("name") or ""))
            if code in seen_codes or nname in seen_names:
                dropped += 1
                continue
            seen_codes.add(code)
            seen_names.add(nname)
            deduped.append(c)
        if dropped:
            logger.warning("主线候选清单存在重复项（%d 个，已确定性剔除并保留首次）", dropped)
        return True, deduped
    except (OSError, ValueError) as exc:
        logger.warning("主线候选清单缺失/解析失败：%s", exc)
        return False, []


def _normalize_ymd(value: object) -> str | None:
    """把 trade_date 归一为 YYYYMMDD（容忍 YYYY-MM-DD / 空）。"""
    if value is None:
        return None
    text = str(value).replace("-", "").strip()
    return text or None


def align_candidates_by_common_date(
    candidates: list[dict[str, Any]],
    index_rows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[float], str | None]:
    """把候选与指数序列截到**共同最后交易日**，再交给 judge_mainline。

    为什么必须对齐（2026-12-10）：收盘定档 17:30 取 Tushare `ths_daily` 时，
    当日板块日线尚未更新（官方 19:20/21:00 才更新），而指数 K 线已含当日。
    原实现各取序列末尾 21 根，等于用错开一天的窗口算超额；生产实测同一张卡
    写着半导体 +0.15，按日期对齐复算为 -3.12。

    入参：
    - `candidates`：每项含 `pct_chgs` 与一一对应的 `trade_dates`（YYYYMMDD）。
    - `index_rows`：指数 K 线行，含 `trade_date` / `pct_chg`。

    返回 `(aligned_candidates, aligned_index_pct_chgs, as_of_ymd)`：
    - `as_of_ymd` = 所有候选与指数共同拥有的最大交易日；无交集 → None。
    - 无交集时原样返回 candidates、空指数序列，由调用方留痕并判不可用（不猜）。
    """
    index_pairs: list[tuple[str, float]] = []
    for row in index_rows:
        d = _normalize_ymd(row.get("trade_date"))
        if d is None or row.get("pct_chg") is None:
            continue
        index_pairs.append((d, float(row["pct_chg"])))
    index_pairs.sort(key=lambda x: x[0])

    if not candidates or not index_pairs:
        return [dict(c) for c in candidates], [], None

    candidate_pairs: list[list[tuple[str, float]]] = []
    for c in candidates:
        dates = c.get("trade_dates") or []
        pcts = c.get("pct_chgs") or []
        pairs: list[tuple[str, float]] = []
        for d, p in zip(dates, pcts):
            nd = _normalize_ymd(d)
            if nd is not None:
                pairs.append((nd, float(p)))
        pairs.sort(key=lambda x: x[0])
        candidate_pairs.append(pairs)

    common = {d for d, _ in index_pairs}
    for pairs in candidate_pairs:
        common &= {d for d, _ in pairs}
    if not common:
        return [dict(c) for c in candidates], [], None

    as_of = max(common)
    aligned: list[dict[str, Any]] = []
    for c, pairs in zip(candidates, candidate_pairs):
        kept = [(d, p) for d, p in pairs if d <= as_of]
        item = dict(c)
        item["trade_dates"] = [d for d, _ in kept]
        item["pct_chgs"] = [p for _, p in kept]
        item["last_trade_date"] = item["trade_dates"][-1] if item["trade_dates"] else None
        aligned.append(item)
    aligned_index = [p for d, p in index_pairs if d <= as_of]
    return aligned, aligned_index, as_of


def nav_from_pct(pct_chgs: list[float]) -> list[float]:
    """日涨跌幅累乘净值（基准 1.0），确定性。"""
    if not pct_chgs:
        return []
    nav: list[float] = []
    cur = 1.0
    for p in pct_chgs:
        cur *= 1.0 + p / 100.0
        nav.append(cur)
    return nav


def detect_sector_breakdown(pct_chgs: list[float]) -> dict[str, object]:
    """板块破位（H4：只用 pct_chg 累乘 nav 代理 close；D2）。"""
    if len(pct_chgs) < SECTOR_BREAKDOWN_MIN_BARS:
        return {"insufficient": True, "breakdown": False}
    nav = nav_from_pct(pct_chgs)
    ma20 = sum(nav[-SECTOR_BREAKDOWN_MA_WINDOW:]) / SECTOR_BREAKDOWN_MA_WINDOW
    last3 = nav[-SECTOR_BREAKDOWN_ARM_DAYS:]
    return {
        "insufficient": False,
        "nav_last": nav[-1],
        "nav_ma20": ma20,
        "breakdown": nav[-1] < ma20 and all(v < ma20 for v in last3),
    }


def detect_breakdown(
    closes: list[float], nav: list[float] | None = None
) -> dict[str, object]:
    """指数/主线破位单一判据（spec §5.4.2 / D3，唯一真相源）。

    - 指数：closes < 65 根 → insufficient=True（MA60 状态未知，H5 禁止加仓）；
      否则 index_breakdown = close<ma20 且 ma5<ma10<ma20。
    - 板块：nav is None 或 len<65 → mainline_breakdown=None（状态未知，H5 禁止加仓）；
      否则 mainline_breakdown = nav[-1]<nav_ma20 且 近 3 日 nav<nav_ma20。
    """
    index_breakdown = False
    index_insufficient = len(closes) < 65
    if not index_insufficient:
        c = closes[-1]
        ma5 = sum(closes[-5:]) / 5
        ma10 = sum(closes[-10:]) / 10
        ma20 = sum(closes[-20:]) / 20
        index_breakdown = c < ma20 and ma5 < ma10 < ma20
    mainline_breakdown: bool | None = None
    if nav is not None and len(nav) >= 65:
        nav_ma20 = sum(nav[-SECTOR_BREAKDOWN_MA_WINDOW:]) / SECTOR_BREAKDOWN_MA_WINDOW
        last3 = nav[-SECTOR_BREAKDOWN_ARM_DAYS:]
        mainline_breakdown = nav[-1] < nav_ma20 and all(v < nav_ma20 for v in last3)
    return {
        "index_breakdown": index_breakdown,
        "mainline_breakdown": mainline_breakdown,
        "insufficient": index_insufficient,
    }


def _excess_pct(nav: list[float], index_nav: list[float], window: int) -> float | None:
    """候选相对基准的 window 日累计超额（百分点）。数据不足 → None。"""
    if len(nav) < window + 1 or len(index_nav) < window + 1:
        return None
    if index_nav[-1 - window] <= 0 or nav[-1 - window] <= 0:
        return None
    return (nav[-1] / nav[-1 - window] - index_nav[-1] / index_nav[-1 - window]) * 100.0


def _pool_best(pool: list[dict[str, Any]], index_nav: list[float],
               ret_window: int) -> list[tuple[dict[str, Any], float]]:
    scored: list[tuple[dict[str, Any], float]] = []
    for c in pool:
        excess = _excess_pct(nav_from_pct(c["pct_chgs"]), index_nav, ret_window)
        if excess is not None and isfinite(excess):
            scored.append((c, excess))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored


def _established_top1(scored: list[tuple[dict[str, Any], float]], *, weak: float,
                      strong: float, gap: float) -> tuple[dict[str, Any], float] | None:
    """判池内是否成立；单候选时收窄为 strong（spec 自审 4c，防间距不可算放松）。"""
    if not scored:
        return None
    if len(scored) == 1:
        return scored[0] if scored[0][1] >= strong else None
    top1, top2 = scored[0], scored[1]
    if top1[1] >= weak and (top1[1] - top2[1]) >= gap:
        return top1
    return None


def judge_mainline(
    candidates: list[dict[str, Any]],
    index_pct_chgs: list[float],
    evidence_date: str,
    *,
    ret_window: int = RET_WINDOW,
    min_bars: int = MA20_MIN_BARS,
    min_candidates: int = MIN_CANDIDATES,
    excess_weak: float = EXCESS_WEAK,
    excess_strong: float = EXCESS_STRONG,
    gap_excess: float = GAP_EXCESS,
) -> dict[str, object]:
    """主线三态判定（spec §5.1.2）。候选含 pct_chgs 序列；index 为基准序列。"""
    index_nav = nav_from_pct(index_pct_chgs)
    valid = [c for c in candidates if len(c.get("pct_chgs") or []) >= min_bars]
    if len(valid) < min_candidates:
        return {"state": "unavailable", "name": None, "strength": None,
                "excess": None, "data_date": None, "attention": "有效候选不足"}

    def _pick(pool_name: str, pool: list[dict[str, Any]]) -> dict[str, object] | None:
        scored = _pool_best(pool, index_nav, ret_window)
        hit = _established_top1(scored, weak=excess_weak, strong=excess_strong, gap=gap_excess)
        if hit is None:
            return None
        c, excess = hit
        return {"state": "established", "name": c["name"],
                "strength": "strong" if excess >= excess_strong else "weak",
                "excess": round(excess, 2), "data_date": evidence_date,
                "attention": pool_name}

    ai = [c for c in valid if c.get("group") == "ai_tech"]
    if ai:
        hit = _pick("ai_tech", ai)
        if hit:
            return hit
    hit = _pick("all", valid)
    if hit:
        return hit
    return {"state": "none", "name": None, "strength": None,
            "excess": None, "data_date": None, "attention": "候选齐备但无清晰主线"}


def rank_candidates(
    candidates: list[dict[str, Any]],
    index_pct_chgs: list[float],
    *,
    ret_window: int = RET_WINDOW,
    limit: int = 3,
) -> list[CandidateOutlook]:
    """主线候选排名（因果输出 spec §6.4）：按 ret_window 日超额降序，最多 `limit` 个。

    与 `judge_mainline` 同源：同样走 `_pool_best`（nav 换算 + 超额 + 降序），
    只做展示层截断——**不改判据、不影响主线成立与否**。供变奏观察点的
    「候选池前 3 名」使用：只给「最高 +0.8」用户无代入感，给出是谁在领先才有。

    候选不足 `limit` → 有几个返回几个（不补位）；无候选或全算不出超额 → []。
    """
    if limit <= 0:
        return []
    # 调用方可能传「取数后全量」而非 judge_mainline 内部的 valid 子集；
    # 无 pct_chgs 的条目直接跳过（与 _excess_pct「数据不足 → None」同语义）。
    pool = [c for c in candidates if c.get("pct_chgs")]
    scored = _pool_best(pool, nav_from_pct(index_pct_chgs), ret_window)
    return [
        CandidateOutlook(name=str(c["name"]), excess=round(excess, 2))
        for c, excess in scored[:limit]
    ]
