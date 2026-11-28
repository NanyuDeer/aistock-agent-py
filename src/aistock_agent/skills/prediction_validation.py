"""预判验证 skill（Spec B §4.1）—— 确定性判定之上的「画像读取 + 解释 + 反哺」复用层。

设计定位（不设独立 agent，预判 skill 同步调用）：
- 判定永远走确定性代码（prediction_validator._verify_horizon + run_once），
  本层只在判定之上做「画像读取 + LLM 解释」。
  （条件链路的 _verify_conditions 已于 2026-10-06 退役并物理删除，run_once 不再涉及。）
- 画像计算是纯函数（prediction_stats.build_validation_profile），本层管缓存与拉取编排。
- LLM 只做解释层（explain_verification，P3）；红线：只解释、不改判定、不产交易指令。

结构（对全局「四环三粒度」，验证环 §3.3）：
- read_validation_profile：缓存优先，miss 时拉 verified 重算（key 用 internal_id，§4.4）
- explain_verification / enrich_prediction_input：预判反哺入口（P3/P5 实现）

注意：profile 口径用 _PROFILE_METHODOLOGY_VERSION（=validator 现役 4.0），与
prediction_stats 默认的存量统计口径分开——本层框住 run_once 当前写入的现役档。
"""

from __future__ import annotations

import json
from typing import cast

import structlog
from pydantic import BaseModel, Field

from aistock_agent.schemas.market_trace import MarketTraceResult
from aistock_agent.schemas.target import Target
from aistock_agent.memory.cache.cache import (
    get_cached_validation_profile,
    set_cached_validation_profile,
)
from aistock_agent.tools.data.data_client import node_api
from aistock_agent.model.llm import get_quick_think, with_chat_structured_output
from aistock_agent.verification.prediction_stats import build_validation_profile

logger = structlog.get_logger()

# 画像口径 = 验证器现役写入版本（prediction_validator._METHODOLOGY_VERSION=4.0）。
# 与 stats 默认（存量统计口径）刻意分开：画像要框住 run_once 当前写入的现役档（防混桶）。
_PROFILE_METHODOLOGY_VERSION = "4.0"

# 画像缓存 TTL（秒）：run_once 每日 16:00 更新，86400 即每日失效重算。
_PROFILE_CACHE_TTL = 86400

# 渠道B回扫窗口（天）：回扫近 N 日 review 报告，抽"被现实印证的场景"确认信号。
_CNF_WINDOW_DAYS = 10


def _record_target(prediction: object) -> str | None:
    """取 prediction 的目标串（画像分 target 重算用）。

    Task 0.5：**优先**取结构化 ``prediction["target"]`` 的 ``internal_id``（稳定标识，
    数据卫生 §2.1；板块 = resolved ts_code，防改名断画像）→ ``name``（内层回退）；
    无结构化 target（旧记录）→ 回退首个非空 ``horizons[].target`` 字符串（向后兼容）。
    理由：板块预判的 ``horizons[].target`` 是 LLM 自由文本（prompt 要求"验证对象优先用
    指数名"），常写成"上证指数"，按字符串与板块 ts_code/板块名比对必然 miss（画像恒空）。
    """
    if not isinstance(prediction, dict):
        return None
    target = prediction.get("target")
    if isinstance(target, dict):
        for key in ("internal_id", "name"):
            value = target.get(key)
            if isinstance(value, str) and value:
                return value
    horizons = prediction.get("horizons")
    if isinstance(horizons, list):
        for h in horizons:
            if isinstance(h, dict) and h.get("target"):
                return str(h["target"])
    return None


def _slice_horizon(profile: dict[str, object], horizon: str) -> dict[str, object]:
    """把全量画像切成单一档位画像（读取时可选，不落缓存，避免 key 被单档污染）。"""
    hd = profile.get("horizon_breakdown")
    sub = hd.get(horizon) if isinstance(hd, dict) else None
    base = dict(profile)
    base["horizon"] = horizon
    if isinstance(sub, dict):
        base["n"] = sub.get("n", 0) or 0
        base["hits"] = sub.get("hits", 0) or 0
        base["hit_rate"] = sub.get("hit_rate", 0.0) or 0.0
        base["ci"] = sub.get("ci", [0.0, 0.0])
        base["sufficient_sample"] = bool(sub.get("sufficient_sample", False))
    else:
        base["n"] = 0
        base["hits"] = 0
        base["hit_rate"] = 0.0
        base["ci"] = [0.0, 0.0]
        base["sufficient_sample"] = False
    return base


async def _collect_target_entries(target: Target) -> list[dict[str, object]]:
    """从全部记录中收集该 target 的验证 entry（缓存 miss 时的重算数据源）。

    D3（2026-09-03）：数据源从 list_verified_predictions 改为 list_all_predictions
    （pending+verified 档位级扫描）——status=verified 需全档完结（long 2027），只读
    verified 画像恒空；short/mid 到期写入即有 result 即计入。
    按 record 级 target 字符串匹配（== internal_id 或 == name），把该记录的
    verification 下所有带 result 的 entry 归入 target。数据源故障返回空列表（降级，
    build_validation_profile 得零画像，不 crash）。
    """
    entries: list[dict[str, object]] = []
    try:
        records = await node_api.list_all_predictions()
    except Exception:
        logger.debug("read_validation_profile_fetch_failed", target=target.internal_id,
                     exc_info=True)
        return entries
    accepted = {target.internal_id, target.name}
    for rec in records:
        rt = _record_target(rec.get("prediction"))
        if rt is None or rt not in accepted:
            continue
        ver = rec.get("verification")
        if not isinstance(ver, dict):
            continue
        for entry in ver.values():
            if isinstance(entry, dict) and "result" in entry:
                entries.append(entry)
    return entries


def _extract_primary_confirmed(trace: dict[str, object]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    candidates = trace.get("candidates")
    if isinstance(candidates, list):
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            chain = candidate.get("chain")
            if not isinstance(chain, dict):
                continue
            cnf = chain.get("confirmed_prediction")
            if isinstance(cnf, list):
                for item in cnf:
                    if isinstance(item, dict):
                        out.append(item)
    return out


def _extract_root_confirmed(trace: dict[str, object]) -> list[dict[str, object]]:
    """取归因结论层（root）的渠道B 确认（2026-10-06：大盘 primary 链恒空，改由结论层承载）。

    脏值（None/非 list/非 dict 元素）一律过滤，不抛异常。
    """
    raw = trace.get("confirmed_prediction")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


async def _collect_target_confirmations(
    target: Target, window_days: int = _CNF_WINDOW_DAYS
) -> list[dict[str, object]]:
    """渠道B：回扫近 window_days 日 review 报告，抽 primary/alternative 链的确认证据.
    同一(idx prediction+scenario)的确认信号跨日去重，避免窗口重扫把同一次印证重复计数。
    失败/无报告统一降级返回 []。板块/个股画像渠道B回扫见计划跟随项。
    """
    from datetime import date as date_type
    from datetime import timedelta

    confirmations: list[dict[str, object]] = []
    seen: set[tuple[object, object]] = set()
    today = date_type.today()
    try:
        for offset in range(window_days):
            d = (today - timedelta(days=offset)).isoformat()
            reports = await node_api.list_analysis_reports("review", d)
            for rep in reports or []:
                if not isinstance(rep, dict) or rep.get("status") != "completed":
                    continue
                content = rep.get("content")
                market_trace = content.get("market_trace") if isinstance(content, dict) else None
                trace_data = market_trace.get("trace") if isinstance(market_trace, dict) else None
                if not isinstance(trace_data, dict):
                    continue
                try:
                    trace = MarketTraceResult.model_validate(trace_data).model_dump(mode="json")
                except Exception:
                    continue
                items = _extract_root_confirmed(trace) or _extract_primary_confirmed(trace)
                for item in items:
                    key = (item.get("prediction_id"), item.get("scenario"))
                    if key in seen:
                        continue
                    seen.add(key)
                    confirmations.append(item)
    except Exception:
        logger.debug("collect_confirmations_failed", target=target.internal_id, exc_info=True)
        return []
    return confirmations


async def read_validation_profile(
    target: Target,
    horizon: str | None = None,
    ttl: int = _PROFILE_CACHE_TTL,
) -> dict[str, object]:
    """读取 target 的历史验证画像（缓存优先，miss 时拉 verified 重算）。

    Target 维度（全局 §2.1）：入参为全局 Target 对象，缓存 key 用 ``internal_id``
    （稳定标识，防板块改名断画像 + 码空间冲突）。

    Returns: {target, n, hits, hit_rate, ci, sufficient_sample, condition_met_rate,
              condition_summary, miss_patterns, horizon_breakdown, degradation_rate,
              evidence_confirmed, scenario_harvest,
              source: "cache"|"rebuilt", cached: bool}（horizon 给定则叠加单档切片）。
    """
    cached = await get_cached_validation_profile(target.internal_id)
    if cached is not None:
        out = _slice_horizon(cached, horizon) if horizon else cached
        return {**out, "source": "cache", "cached": True}
    entries = await _collect_target_entries(target)
    confirmations = await _collect_target_confirmations(target)
    profile = build_validation_profile(
        entries, target.internal_id, methodology_version=_PROFILE_METHODOLOGY_VERSION,
        confirmations=confirmations,
    )
    await set_cached_validation_profile(target.internal_id, profile, ttl=ttl)
    out = _slice_horizon(profile, horizon) if horizon else profile
    return {**out, "source": "rebuilt", "cached": False}


class ValidationExplanation(BaseModel):
    """解释层结构化输出（Spec B §4.1）：把画像/条目解读成可读结论。"""

    summary: str = Field(description="一句话概括该 target 的历史验证表现")
    miss_reasons: list[str] = Field(description="失手原因归类，逐条概述")
    condition_met_insights: list[str] = Field(description="条件成立层面的规律洞察")
    prediction_implications: list[str] = Field(
        description="对后续预判输入的含义（仅供参考，不下判断、不产交易指令）"
    )


def _default_explanation(profile: dict[str, object]) -> dict[str, object]:
    """LLM 失效时的规则兜底解释（确定性，不依赖 LLM，仍满足红线：不改判定/不产交易指令）。"""
    n = int(cast(float, profile.get("n", 0)))
    rate = float(cast(float, profile.get("hit_rate", 0.0)))
    sufficient = bool(profile.get("sufficient_sample", False))
    cond_rate = profile.get("condition_met_rate")
    miss = profile.get("miss_patterns") or []
    miss_text = "；".join(
        f"{m.get('pattern')} x{m.get('count')}" for m in miss
    ) if isinstance(miss, list) else ""
    implications: list[str]
    if sufficient and rate < 0.5:
        implications = [f"该 target 命中率 {rate:.0%} 偏低且样本充足，预判时建议降档/补充条件"]
    elif not sufficient:
        implications = ["历史样本不足，暂不据此调整预判"]
    else:
        implications = ["命中率处于正常区间，历史验证对当前预判不做额外约束"]
    return {
        "summary": (
            f"该 target 已验证 {n} 档，命中率 {rate:.0%}，"
            f"样本{'充足' if sufficient else '不足'}"
        ),
        "miss_reasons": [miss_text] if miss_text else ["无失手样本可归类"],
        "condition_met_insights": (
            [f"条件化判定已确认 {cond_rate:.0%} 成立"] if isinstance(cond_rate, int | float)
            else ["条件化判定样本尚不足"]
        ),
        "prediction_implications": implications,
    }


# 低命中率判定阈值：sufficient_sample（样本充足）且 hit_rate 低于该值 → 提示降置信/补条件
_LOW_HIT_RATE_THRESHOLD = 0.5

# 档位级弱化置信门槛（B 期 Task5）：mid/long 档该档样本≥3 且命中率<0.4 → 附提示。
# 覆盖所有 mid/long 档（含 policy_macro/trend_fundamental 下 required 的 mid/long）：画像
# horizon_breakdown 不带 driver 上下文，无法区分 required/optional；optional 集合 ⊆ {mid,long}，
# 固定查 mid/long 即覆盖全部 optional 形态，required 形态一并覆盖（近似，控制器裁定接受）。
# 提示只用于弱化置信/谨慎表述，不裁剪产出——required 档不可裁语义由归一化强制层保证；
# 不查 short：short 恒为 required 主判定（预判必需），不做档位级提示。
_HORIZON_MIN_SAMPLES = 3
_HORIZON_LOW_HIT_RATE = 0.4
_HORIZON_CHECKED = ("mid", "long")


def _horizon_suppress_note(profile: dict[str, object]) -> str | None:
    """horizon_breakdown 中 mid/long 档「样本≥3 且命中率<0.4」→ 弱化置信提示文本。

    覆盖所有 mid/long 档（含 policy_macro/trend_fundamental 下 required 的 mid/long——画像
    horizon_breakdown 不带 driver 上下文，无法区分 required/optional，统一按档检查）。
    命中档位可能多个，合并进同一句（None 表示无档位命中，调用方不附 note）。
    提示仅供弱化置信/谨慎表述，不裁剪产出：required 档不可裁语义由归一化强制层保证。
    本层只读画像附加输入提示，不改写判定/不产交易指令（红线与 _LOW_HIT_RATE_THRESHOLD 分支一致）。
    """
    hd = profile.get("horizon_breakdown")
    if not isinstance(hd, dict):
        return None
    flagged: list[str] = []
    for h in _HORIZON_CHECKED:
        sub = hd.get(h)
        if not isinstance(sub, dict):
            continue
        n = int(cast(float, sub.get("n", 0) or 0))
        rate = float(cast(float, sub.get("hit_rate", 0.0) or 0.0))
        if n >= _HORIZON_MIN_SAMPLES and rate < _HORIZON_LOW_HIT_RATE:
            flagged.append(f"{h} 档（n={n}，命中率 {rate:.0%}）")
    if not flagged:
        return None
    return (
        "；".join(flagged)
        + "历史印证少，该档预判建议降低置信/补充更严条件或暂缓；仅供输入参考，不产交易指令。"
    )


def enrich_prediction_input(
    base_input: dict[str, object], profile: dict[str, object]
) -> dict[str, object]:
    """把验证画像并入预判 LLM 输入（Spec B §4.3 反哺接口，纯函数不改原 dict）。

    新增 ``validation_profile`` 块（target/n/hit_rate/sufficient_sample/condition_met_rate），
    样本充足且命中率低时附 ``note``（"该 target 同类条件历史命中率低，请降低置信/补充条件"）。
    另有 B 期 horizon 级反哺：horizon_breakdown 中 mid/long 档「样本≥3 且命中率<0.4」
    时，同键 ``note`` 附对应档位的弱化置信提示——覆盖所有 mid/long 档（含
    policy_macro/trend_fundamental 下 required 的 mid/long；提示仅供 LLM 弱化置信/谨慎表述，
    不裁剪产出，required 档不可裁语义由归一化强制层保证；与全局低命中提示并存时拼接）。

    红线：只作**输入参考**——不改写 hit/miss 判定、不产交易指令、不在代码层钳制
    confidence（A3 置信钳制仍由产出方后处理覆盖，此处仅是 LLM 输入提示词上下文）。

    当 profile 含被现实多轮印证的 ``scenario_harvest.confirmed`` 场景时，额外并入可选的
    ``scenario_signal`` 块（按印证次数降序排列，供 LLM 预判时适当提高对应条件权重）；
    无 confirmed 场景时不含该块。``validation_profile`` 行为保持不变。
    """
    n = int(cast(float, profile.get("n", 0)))
    rate = float(cast(float, profile.get("hit_rate", 0.0)))
    sufficient = bool(profile.get("sufficient_sample", False))
    ctx: dict[str, object] = {
        "target": profile.get("target"),
        "n": n,
        "hit_rate": rate,
        "sufficient_sample": sufficient,
        "condition_met_rate": profile.get("condition_met_rate"),
    }
    if sufficient and rate < _LOW_HIT_RATE_THRESHOLD:
        ctx["note"] = (
            f"该 target 同类条件历史命中率低（{rate:.0%}，n={n}），"
            "预判时刻意降低置信/补充更严条件；仅供输入参考，不产交易指令。"
        )
    # B 期 Task5：mid/long 档低命中反哺（覆盖全部 mid/long 档，含 required 形态）——命中档位
    # 附弱化置信提示（不裁剪产出，required 不可裁由归一化强制层保证）；与全局 note 并存时拼接
    horizon_note = _horizon_suppress_note(profile)
    if horizon_note:
        if ctx.get("note"):
            # 分号拼接前句尾句号去除其一，避免"句号；"连用病句
            ctx["note"] = f"{cast(str, ctx['note']).rstrip('。')}；{horizon_note}"
        else:
            ctx["note"] = horizon_note
    out = dict(base_input)
    out["validation_profile"] = ctx
    # Spec Cbis（渠道B）：被现实多次印证的场景 → 给 LLM 提权提示（纯输入参考）
    harvest = profile.get("scenario_harvest")
    confirmed = harvest.get("confirmed") if isinstance(harvest, dict) else None
    if isinstance(confirmed, dict):
        ranked = sorted(
            ((sc, c) for sc, c in confirmed.items() if c > 0),
            key=lambda kv: kv[1], reverse=True,
        )
        if ranked:
            out["scenario_signal"] = {
                "confirmed": [
                    {"scenario": sc, "count": c}
                    for sc, c in ranked
                ],
                # 2026-10-06 条件退役：原句"预判时可适当提高其 conditions[] 权重"指向已退役字段，
                # 会作为上下文注入 LLM 并引导其继续使用/产出 conditions（与生成侧退役相抵）→ 改写为
                # 不含 conditions 的参考提示；scenario_signal 的其余语义（排序/结果集）不变。
                "note": (
                    "以下场景在历史溯源中被现实多次印证，可作预判参考；"
                    "仅供输入参考，不产交易指令。"
                ),
            }
    return out


def _entries_digest(entries: list[dict[str, object]]) -> dict[str, object]:
    """把到期 entries 压缩成解释层可读的摘要（只取结构化字段，不塞原始 reason 长文本）。"""
    results: dict[str, int] = {}
    for e in entries:
        r = e.get("result")
        results[str(r)] = results.get(str(r), 0) + 1
    return {"result_counts": results, "entries": len(entries)}


async def explain_verification(
    profile: dict[str, object],
    entries: list[dict[str, object]],
) -> dict[str, object]:
    """LLM 解释层：把画像汇总成可读结论（Spec B §4.1）。

    LLM 只做解释，判定永远走确定性代码；LLM 失效时降级到规则兜底
    （_default_explanation），保证预判绑定不因解释失败中断。

    Returns: {summary, miss_reasons, condition_met_insights, prediction_implications}
    """
    inputs = {
        "profile_json": json.dumps(
            {
                "n": profile.get("n"),
                "hit_rate": profile.get("hit_rate"),
                "ci": profile.get("ci"),
                "sufficient_sample": profile.get("sufficient_sample"),
                "condition_met_rate": profile.get("condition_met_rate"),
                "condition_summary": profile.get("condition_summary"),
                "miss_patterns": profile.get("miss_patterns"),
            },
            ensure_ascii=False,
        ),
        "entries_summary": json.dumps(_entries_digest(entries), ensure_ascii=False),
    }
    try:
        llm = with_chat_structured_output(get_quick_think(), ValidationExplanation)
        out = await llm.ainvoke(inputs)
        return {
            "summary": out.summary,
            "miss_reasons": out.miss_reasons,
            "condition_met_insights": out.condition_met_insights,
            "prediction_implications": out.prediction_implications,
        }
    except Exception:  # noqa: BLE001
        logger.warning("explain_verification_llm_failed", target=profile.get("target"))
        return _default_explanation(profile)
