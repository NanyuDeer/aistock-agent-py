"""A4 方法学习闭环：error_tags/轴 按周聚合 → draft 候选 → 离线 A/B → 晋级门禁。

接线图（全部复用既有实现，本模块只做「聚合 + 接线」）：

```
evaluate_attribution → ScoreDetail.error_tags / error_axes（已有）
  → aggregate_error_axes     按「方向轴 + 周窗口」聚合，某轴 >=N 次才触发
  → candidate_from_error_axes 生成 draft 候选（P4 已实现，不重写）
  → run_method_ab             固定案例集回放新旧两臂（复用 replay_runner）
  → compare_method_ab         「新卡不劣于旧卡才晋级」（P4）
  → promote_after_ab          达标 → ab_passed（仅"可提交人工复核"，P4）
  → 人工复核后才改 prompts/methods/*.yaml（人工步骤，代码不做）
```

硬纪律（north-star §3.5/§4）：

- **绝不线上自动改方法**：本模块不提供任何写 ``prompts/methods/*.yaml`` 的路径；
  候选卡写进数据目录（``data/method_candidates/``）供人工复核，生产卡全程只读。
- **不打补丁**：单条错误永不触发候选——必须「同一方法的同一方向轴」在周窗口内
  累计命中 >= ``method_learning_min_axis_hits`` 次（默认 3）。
- **fail-closed**：固定案例集为空 / 案例读不到 / 回放失败时停在 draft，绝不产出
  ``ab_passed``（宁可不出结论，不发假结论）。
- **零回归**：``method_learning_enabled=False``（默认）时本模块不做任何事。

聚合只统计**基线轮**（round == 1）：变体轮的错误反映的是实验补丁，不是生产方法。
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import structlog

from aistock_agent.config import settings
from aistock_agent.iterate.candidates import MethodCandidate, record_replay
from aistock_agent.iterate.case_builder import get_data_dir
from aistock_agent.iterate.evaluator import ScoreDetail
from aistock_agent.research.methods.evaluator import (
    ABComparison,
    candidate_from_error_axes,
    compare_method_ab,
    evaluate_method_card,
    promote_after_ab,
)
from aistock_agent.research.methods.method_selector import (
    load_method_card,
    read_method_version,
    select_method,
)
from aistock_agent.research.verification.error_retrieval import (
    MethodCardHit,
    retrieve_method_candidates,
)
from aistock_agent.research.verification.error_tags import ErrorAxis

logger = structlog.get_logger()

#: 固定标签 → 方向轴（迁移前旧记录只有标签，没有 error_axes 时用它兜底）。
_TAG_TO_AXIS: dict[str, str] = {
    "direction_wrong": "direction",
    "cause_wrong": "cause",
    "overconfidence": "confidence",
}

#: 回放臂标识（写进 variant_hash 便于日志区分；不影响回放内容）。
_ARM_OLD = "method_ab_old"
_ARM_NEW = "method_ab_new"

#: 候选卡在回放子进程里的注入开关（旧卡臂 = 生产卡注入）。
_ENV_INJECT = "REPLAY_METHOD_CARD_INJECT"
#: 候选卡路径（新卡臂 = 临时候选卡，落在数据目录，不写 prompts/methods/）。
_ENV_CARD_PATH = "REPLAY_METHOD_CARD_PATH"

#: 回放函数签名：(agent_id, case_id, variant_hash, extra_env) -> 回放输出。
ReplayFn = Callable[[str, str, str, Mapping[str, str]], Awaitable[dict[str, object]]]
#: 打分函数签名：(agent 输出文本, 标准答案) -> ScoreDetail。
ScoreFn = Callable[[str, dict[str, object]], Awaitable[ScoreDetail]]
#: 诊断函数签名：keyword-only (axes, agent_output, ground_truth) -> 诊断文本。
DiagnoseFn = Callable[..., Awaitable[str]]


# ---------------------------------------------------------------------------
# 聚合：方向轴 + 周窗口
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ErrorAxisCluster:
    """同一方法的同一方向轴在窗口内的高频错误聚簇（>= 阈值的才产出）。"""

    method_id: str
    axis: str
    count: int
    case_ids: tuple[str, ...]
    run_ids: tuple[str, ...] = ()
    diagnoses: tuple[str, ...] = ()


def _parse_created_date(record: Mapping[str, object]) -> date | None:
    raw = record.get("created_at")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def record_axes(record: Mapping[str, object]) -> tuple[str, ...]:
    """从一条实验记录取方向轴：优先 ``error_axes``，旧记录由固定标签兜底。"""
    detail = record.get("score_detail")
    if not isinstance(detail, Mapping):
        return ()
    axes = detail.get("error_axes")
    if isinstance(axes, list | tuple) and axes:
        return tuple(dict.fromkeys(str(a) for a in axes if str(a).strip()))
    tags = detail.get("error_tags")
    if not isinstance(tags, list | tuple):
        return ()
    mapped = (_TAG_TO_AXIS.get(str(t)) for t in tags)
    return tuple(dict.fromkeys(a for a in mapped if a))


def _record_run_id(record: Mapping[str, object], case_id: str) -> str:
    round_no = record.get("round", 1)
    return f"{case_id}#r{round_no}"


def aggregate_error_axes(
    records: Sequence[Mapping[str, object]],
    *,
    window_start: date,
    window_end: date,
    min_hits: int = 3,
    method_for_agent: Callable[[str], str] = select_method,
) -> list[ErrorAxisCluster]:
    """按「方向轴 + 周窗口」聚合错误，只产出达到阈值的聚簇。

    过滤链（每条都对应一个真实约束）：
    - 只算基线轮（round == 1）：变体轮反映实验补丁，不是生产方法；
    - 不回放失败轮（``is_failure``）：基建故障不是方法错误；
    - 只算窗口内（``window_start`` <= created_at 日期 <= ``window_end``）；
    - 无静态方法路由的 agent 跳过：不猜它该归到哪张方法卡；
    - 同一案例同一轴只算一次：重复回放不得灌水。

    结果按 ``(-count, method_id, axis)`` 排序，保证同输入同输出。
    """
    cases_by_key: dict[tuple[str, str], set[str]] = {}
    runs_by_key: dict[tuple[str, str], set[str]] = {}
    gaps_by_key: dict[tuple[str, str], list[str]] = {}

    for record in records:
        round_raw = record.get("round", 1)
        round_no = round_raw if isinstance(round_raw, int) else 1
        if round_no != 1:
            continue
        if record.get("is_failure") is True:
            continue
        created = _parse_created_date(record)
        if created is None or not (window_start <= created <= window_end):
            continue
        agent_id = str(record.get("agent_id", ""))
        method_id = method_for_agent(agent_id)
        if not method_id:
            continue
        case_id = str(record.get("case_id", "")).strip()
        if not case_id:
            continue
        for axis in record_axes(record):
            key = (method_id, axis)
            cases_by_key.setdefault(key, set()).add(case_id)
            runs_by_key.setdefault(key, set()).add(_record_run_id(record, case_id))
            gap = _record_gap_text(record)
            if gap:
                gaps_by_key.setdefault(key, []).append(gap)

    clusters: list[ErrorAxisCluster] = []
    for (method_id, axis), case_ids in cases_by_key.items():
        if len(case_ids) < max(1, min_hits):
            continue
        clusters.append(
            ErrorAxisCluster(
                method_id=method_id,
                axis=axis,
                count=len(case_ids),
                case_ids=tuple(sorted(case_ids)),
                run_ids=tuple(sorted(runs_by_key.get((method_id, axis), set()))),
                diagnoses=tuple(dict.fromkeys(gaps_by_key.get((method_id, axis), []))),
            )
        )
    clusters.sort(key=lambda c: (-c.count, c.method_id, c.axis))
    return clusters


def _record_gap_text(record: Mapping[str, object]) -> str:
    """取记录的确定性差距文本（``gap_analysis``）；顶层优先，其次 score_detail。"""
    raw = record.get("gap_analysis")
    if not isinstance(raw, str) or not raw.strip():
        detail = record.get("score_detail")
        raw = detail.get("gap_analysis") if isinstance(detail, Mapping) else ""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    # "无显著差距" 不是错误描述，进聚簇只会稀释人工复核的信号
    return "" if not text or text == "无显著差距" else text


def load_experiment_records(data_dir: Path | None = None) -> list[dict[str, object]]:
    """读 ``<data>/experiments/*.json`` 实验记录；坏文件跳过（不因一条坏数据炸闭环）。"""
    base = data_dir or get_data_dir()
    exp_dir = base / "experiments"
    if not exp_dir.exists():
        return []
    records: list[dict[str, object]] = []
    for path in sorted(exp_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("method_learning_bad_experiment", path=str(path))
            continue
        if isinstance(payload, dict):
            records.append(cast("dict[str, object]", payload))
    return records


# ---------------------------------------------------------------------------
# 聚簇 → draft 候选（复用 candidate_from_error_axes）
# ---------------------------------------------------------------------------


def candidate_from_cluster(
    cluster: ErrorAxisCluster,
    *,
    candidate_id: str,
    new_method_version: str,
    llm_diagnosis: str = "",
    retrieval_hits: Sequence[MethodCardHit] = (),
) -> MethodCandidate:
    """把一个错误聚簇变成 draft 方法候选（绝不写生产方法卡）。

    ``llm_diagnosis`` 是 AI 自由生成的诊断文本，**必须标注为猜测待核**：北极星
    §6.4 要求方法改动经结构化还原 + 冻结案例回放 + 版本化发布，主流也要求 rubric
    后置、LLM judge 与人工一致率达标前不得单独作数。无 AI 诊断时退到聚簇自带的
    确定性差距文本（``cluster.diagnoses``，可审计、不编造）。

    ``retrieval_hits`` 是双路召回的命中方法卡，只作为人工复核的**证据**写进
    change_summary；绝不据此改写 ``cluster.method_id``（切卡要改 agent 路由，
    属人工决策）。
    """
    if llm_diagnosis.strip():
        diagnosis_text = f"{llm_diagnosis.strip()[:120]}{_AI_GUESS_MARK}"
    else:
        diagnosis_text = "；".join(cluster.diagnoses)
    extra_summary = f"周窗口内该轴命中 {cluster.count} 例（{', '.join(cluster.case_ids)}）"
    if retrieval_hits:
        recalled = "、".join(f"{h.method_id}({h.score})" for h in retrieval_hits[:3])
        extra_summary = f"{extra_summary}；召回 {recalled}"
    return candidate_from_error_axes(
        candidate_id=candidate_id,
        feature_id=cluster.method_id,
        new_method_version=new_method_version,
        axes=[cluster.axis],
        diagnosis_text=diagnosis_text,
        source_run_ids=list(cluster.run_ids),
        extra_summary=extra_summary,
    )


#: AI 诊断的强制标注：模型写的"该怎么改"永远只是猜测，人工复核才作数。
_AI_GUESS_MARK = "（AI 猜测，待人工核实）"

#: 每次聚簇最多诊断几个案例（成本上限；诊断是参考信息，不需要覆盖全部案例）。
_DIAGNOSIS_MAX_CASES = 3


async def _default_diagnose(
    *,
    axes: Sequence[ErrorAxis],
    agent_output: str,
    ground_truth: dict[str, object] | None,
) -> str:
    """默认诊断：复用 ``error_retrieval.generate_diagnosis``（AI 自由诊断）。

    失败/空返回一律降级为空串——诊断是加分项，不是产出前提。
    """
    from aistock_agent.research.verification.error_retrieval import generate_diagnosis

    try:
        return await generate_diagnosis(
            axes=list(axes),
            agent_output=agent_output,
            ground_truth=ground_truth,
        )
    except Exception as e:  # noqa: BLE001 —— 诊断失败不阻断闭环
        logger.warning("method_learning_diagnosis_failed", error=str(e))
        return ""


async def diagnose_cluster(
    cluster: ErrorAxisCluster,
    *,
    records: Sequence[Mapping[str, object]],
    data_dir: Path | None = None,
    diagnose: DiagnoseFn | None = None,
    max_cases: int = _DIAGNOSIS_MAX_CASES,
) -> str:
    """对一个聚簇做 AI 诊断（取最多 ``max_cases`` 个案例），返回**带待核标注**的文本。

    为什么只取前 N 个案例：诊断是给人看的参考，不必覆盖全部；控制 LLM 成本。
    为什么必须标注：模型从"错在哪"推到"方法该怎么改"这一步，正是北极星禁止自动化的
    部分——它只能作为人工复核的输入，不能当结论。
    """
    fn = diagnose or _default_diagnose
    if diagnose is None and not settings.method_learning_diagnosis_enabled:
        return ""  # 纯确定性聚合（省成本 / 模型异常时的 kill switch）
    by_case = {
        str(r.get("case_id", "")): r for r in records if isinstance(r.get("case_id"), str)
    }
    texts: list[str] = []
    for case_id in cluster.case_ids[: max(1, max_cases)]:
        record = by_case.get(case_id, {})
        ground_truth: dict[str, object] | None = None
        if data_dir is not None:
            ground_truth = _try_load_ground_truth(case_id, data_dir)
        text = await fn(
            axes=[cast("ErrorAxis", cluster.axis)],
            agent_output=str(record.get("agent_output", "") or ""),
            ground_truth=ground_truth,
        )
        if text and text.strip():
            texts.append(text.strip())

    merged = "；".join(dict.fromkeys(texts))[:160]
    return f"{merged}{_AI_GUESS_MARK}" if merged else ""


def _try_load_ground_truth(case_id: str, data_dir: Path) -> dict[str, object] | None:
    """尽力取标准答案（缺案例/坏文件 → None，诊断侧自行降级）。"""
    from aistock_agent.iterate.case_builder import load_case
    from aistock_agent.iterate.ground_truth import load_ground_truth

    try:
        case = load_case(case_id, data_dir=data_dir)
        return load_ground_truth(str(case["ground_truth_ref"]), data_dir=data_dir)
    except Exception:  # noqa: BLE001
        return None


def synthesize_candidate_card(
    base_card: Mapping[str, Any],
    *,
    change_summary: str,
    version: str,
) -> dict[str, Any]:
    """由生产卡确定性派生「候选卡」（纯函数，不改入参、不写盘）。

    差异只落在 ``research_steps``（会被注入渲染的字段）——这样离线 A/B 的两臂
    输入真的不同，A/B 才有意义。新步骤**插在最前**：注入渲染有 ``_MAX_ITEMS`` 截断
    上限，追加到末尾会在长卡上被截掉，导致两臂又变回相同（假 A/B）。
    候选卡写到数据目录供人工复核；人工复核后才由人决定真实的方法卡改法（代码不写
    ``prompts/methods/*.yaml``）。
    """
    card = dict(base_card)
    steps = list(card.get("research_steps") or [])
    steps.insert(0, f"补充校验：{change_summary.strip()}")
    card["research_steps"] = steps
    card["version"] = version
    return card


def bump_version(version: str) -> str:
    """版本号 +1（"1" → "2"；"1.3" → "1.4"；非数字 → 追加 ".1"）。"""
    text = version.strip()
    if not text:
        return "1"
    head, _, tail = text.rpartition(".")
    target = tail if tail else text
    if target.isdigit():
        bumped = str(int(target) + 1)
        return f"{head}.{bumped}" if head else bumped
    return f"{text}.1"


# ---------------------------------------------------------------------------
# 离线 A/B（固定案例集，复用 replay_runner）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MethodAbRun:
    """一次离线 A/B 的结果与证据（``skipped_reason`` 非空 = 未真正跑成，候选停在原地）。"""

    candidate: MethodCandidate
    comparison: ABComparison | None = None
    old_scores: dict[str, float] = field(default_factory=dict)
    new_scores: dict[str, float] = field(default_factory=dict)
    skipped_reason: str = ""
    #: 双路召回命中（人工复核证据；不改变回放/晋级逻辑，也不切卡）。
    retrieval_hits: tuple[dict[str, object], ...] = ()


def _default_replay() -> ReplayFn:
    """默认回放：复用 ``variant_engine._run_replay_subprocess``（含超时/失败语义）。"""

    async def _replay(
        agent_id: str, case_id: str, variant_hash: str, extra_env: Mapping[str, str]
    ) -> dict[str, object]:
        from aistock_agent.iterate.variant_engine import _run_replay_subprocess

        return await _run_replay_subprocess(
            agent_id, case_id, variant_hash, extra_env=dict(extra_env)
        )

    return _replay


async def _default_score(final_response: str, ground_truth: dict[str, object]) -> ScoreDetail:
    """默认打分：复用 ``evaluate_attribution``（LLM judge，与 iterate 同口径）。"""
    from aistock_agent.iterate.evaluator import evaluate_attribution

    return await evaluate_attribution(final_response, ground_truth)


def _candidate_dir(data_dir: Path, candidate_id: str) -> Path:
    return data_dir / "method_candidates" / candidate_id


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """原子写 JSON（tmp + os.replace，防半写）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    os.replace(tmp, path)


async def _score_two_arms(
    *,
    agent_id: str,
    case_ids: Sequence[str],
    base: Path,
    old_env: Mapping[str, str],
    new_env: Mapping[str, str],
    replay_fn: ReplayFn,
    score_fn: ScoreFn,
) -> tuple[dict[str, float], dict[str, float], str]:
    """在固定案例集上跑两臂并打分；返回 (old, new, skipped_reason)。

    ``skipped_reason`` 非空 = 未跑成（案例读不到 / 回放超时或失败），调用方必须
    fail-closed——不许把缺失分数当 0 分或当"没退化"。
    """
    from aistock_agent.iterate.case_builder import load_case
    from aistock_agent.iterate.ground_truth import load_ground_truth

    old_scores: dict[str, float] = {}
    new_scores: dict[str, float] = {}
    for case_id in case_ids:
        try:
            case = load_case(case_id, data_dir=base)
            ground_truth = load_ground_truth(str(case["ground_truth_ref"]), data_dir=base)
        except Exception as e:  # noqa: BLE001
            logger.warning("method_ab_case_unavailable", case_id=case_id, error=str(e))
            return old_scores, new_scores, f"ab_case_unavailable:{case_id}"

        for arm, extra_env, bucket in (
            (_ARM_OLD, old_env, old_scores),
            (_ARM_NEW, new_env, new_scores),
        ):
            output = await replay_fn(agent_id, case_id, arm, extra_env)
            if output.get("timed_out") or output.get("subprocess_failed"):
                logger.warning("method_ab_replay_failed", case_id=case_id, arm=arm)
                return old_scores, new_scores, f"ab_replay_failed:{case_id}"
            detail = await score_fn(str(output.get("final_response", "")), ground_truth)
            bucket[case_id] = float(detail.total)
    return old_scores, new_scores, ""


async def run_method_ab(
    candidate: MethodCandidate,
    *,
    agent_id: str,
    method_id: str,
    case_ids: Sequence[str],
    data_dir: Path | None = None,
    replay: ReplayFn | None = None,
    score: ScoreFn | None = None,
    retrieval_hits: Sequence[Mapping[str, object]] = (),
) -> MethodAbRun:
    """在**固定案例集**上做配对 A/B：新卡不劣于旧卡才晋级（``ab_passed``）。

    两臂都在「注入态」下回放，唯一差异是卡片本身：
    - 旧卡臂：``REPLAY_METHOD_CARD_INJECT=1``（用生产方法卡）；
    - 新卡臂：``REPLAY_METHOD_CARD_PATH=<临时候选卡>``。

    前提：注入通道本身已通过 ``run_injection_selfcheck``（S2）——通道不劣化，
    "在注入态下比卡"才有生产意义。

    fail-closed（候选保持 draft，绝不产出 ab_passed）：案例集为空、方法卡缺失、
    方法卡结构不完整（缺必备字段）、案例/标准答案读不到、任一臂回放超时或子进程失败。
    """
    hits = tuple(dict(h) for h in retrieval_hits)
    base = data_dir or get_data_dir()
    if not case_ids:
        return MethodAbRun(
            candidate=candidate, skipped_reason="no_ab_cases", retrieval_hits=hits
        )

    base_card = load_method_card(method_id)
    if not base_card:
        return MethodAbRun(
            candidate=candidate,
            skipped_reason=f"method_card_missing:{method_id}",
            retrieval_hits=hits,
        )
    # 结构完整性门禁：卡缺必备字段（适用边界/证据要求/反证/停止条件/失败案例）→
    # 不跑 A/B。缺字段的卡回放出的分数不可解释，fail-closed 与 card_missing 同口径。
    if not evaluate_method_card(base_card).evaluable:
        return MethodAbRun(
            candidate=candidate, skipped_reason="card_not_evaluable", retrieval_hits=hits
        )

    candidate_card = synthesize_candidate_card(
        base_card,
        change_summary=candidate.change_summary,
        version=candidate.method_version,
    )
    card_path = _candidate_dir(base, candidate.candidate_id) / "candidate_card.json"
    _write_json(card_path, candidate_card)

    old_scores, new_scores, skipped = await _score_two_arms(
        agent_id=agent_id,
        case_ids=case_ids,
        base=base,
        old_env={_ENV_INJECT: "1"},
        new_env={_ENV_CARD_PATH: str(card_path)},
        replay_fn=replay or _default_replay(),
        score_fn=score or _default_score,
    )
    if skipped:
        return MethodAbRun(
            candidate=candidate, skipped_reason=skipped, retrieval_hits=hits
        )

    comparison = compare_method_ab(
        case_ids=list(case_ids), old_scores=old_scores, new_scores=new_scores
    )
    comparison_id = f"{candidate.candidate_id}_{method_id}_{date.today():%Y%m%d}"
    replayed = record_replay(candidate, replay_case_ids=list(case_ids))
    final = promote_after_ab(replayed, comparison=comparison, comparison_id=comparison_id)

    run = MethodAbRun(
        candidate=final,
        comparison=comparison,
        old_scores=old_scores,
        new_scores=new_scores,
        retrieval_hits=hits,
    )
    _persist_run(base, run, method_id=method_id, comparison_id=comparison_id)
    return run


# ---------------------------------------------------------------------------
# 注入通道自证（S2）：不注入 vs 生产卡注入
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InjectionCheck:
    """方法卡注入通道的自证结果（开生产注入前的门禁）。

    ``comparison.promote`` 为 True = 「注入后不劣于不注入」，才允许把
    ``method_card_injection_enabled`` 打开。``skipped_reason`` 非空 = 未跑成。
    """

    comparison: ABComparison | None = None
    old_scores: dict[str, float] = field(default_factory=dict)
    new_scores: dict[str, float] = field(default_factory=dict)
    skipped_reason: str = ""

    @property
    def safe_to_enable(self) -> bool:
        """是否可打开生产注入（未跑成 = 不可开，fail-closed）。"""
        return bool(self.comparison and self.comparison.promote)


async def run_injection_selfcheck(
    *,
    agent_id: str,
    method_id: str,
    case_ids: Sequence[str],
    data_dir: Path | None = None,
    replay: ReplayFn | None = None,
    score: ScoreFn | None = None,
) -> InjectionCheck:
    """注入通道自证：在固定案例集上比「不注入 vs 生产卡注入」，不劣化才可开注入。

    为什么必须先做这一步（业界主流 + 北极星 §3.5）：
    注入本身是行为变更。若注入让输出变差，则"在注入态下比卡"得到的 ab_passed
    只是把一次退化包装成一次晋级。所以 **通道先过门，卡片再比**。

    本函数不创建候选、不推进任何状态、不写生产方法卡；只落盘一份证据
    （``method_candidates/_injection_selfcheck/``）供人工决策与回溯。
    """
    base = data_dir or get_data_dir()
    if not case_ids:
        return InjectionCheck(skipped_reason="no_ab_cases")
    if not load_method_card(method_id):
        return InjectionCheck(skipped_reason=f"method_card_missing:{method_id}")

    old_scores, new_scores, skipped = await _score_two_arms(
        agent_id=agent_id,
        case_ids=case_ids,
        base=base,
        old_env={},  # 生产现状：不注入
        new_env={_ENV_INJECT: "1"},  # 候选：注入生产方法卡
        replay_fn=replay or _default_replay(),
        score_fn=score or _default_score,
    )
    if skipped:
        return InjectionCheck(skipped_reason=skipped)

    comparison = compare_method_ab(
        case_ids=list(case_ids), old_scores=old_scores, new_scores=new_scores
    )
    check = InjectionCheck(
        comparison=comparison, old_scores=old_scores, new_scores=new_scores
    )
    _write_json(
        base / "method_candidates" / "_injection_selfcheck" / f"{method_id}_{date.today():%Y%m%d}.json",
        {
            "method_id": method_id,
            "agent_id": agent_id,
            "case_ids": list(case_ids),
            "safe_to_enable_injection": check.safe_to_enable,
            "comparison": comparison.model_dump(mode="json"),
            "old_scores": old_scores,
            "new_scores": new_scores,
            "note": "注入自证：不注入(旧臂) vs 生产卡注入(新臂)；不劣化才可开生产注入",
        },
    )
    return check


def _persist_run(
    base: Path, run: MethodAbRun, *, method_id: str, comparison_id: str
) -> None:
    """落盘候选 + A/B 证据（人工复核用）；**不写** prompts/methods/。"""
    out_dir = _candidate_dir(base, run.candidate.candidate_id)
    _write_json(
        out_dir / "candidate.json",
        {
            "candidate": run.candidate.model_dump(mode="json"),
            "method_id": method_id,
            # 召回命中是人工复核证据：不改变候选归属方法，也不触发切卡。
            "retrieval_hits": [dict(h) for h in run.retrieval_hits],
            "note": "draft/ab_passed 仅表示可提交人工复核；生产方法卡由人工修改",
        },
    )
    if run.comparison is not None:
        _write_json(
            out_dir / "ab_comparison.json",
            {
                "comparison_id": comparison_id,
                "method_id": method_id,
                "comparison": run.comparison.model_dump(mode="json"),
                "old_scores": run.old_scores,
                "new_scores": run.new_scores,
            },
        )


# ---------------------------------------------------------------------------
# 编排入口：iterate 后置环节（flag 关闭 = 什么都不做）
# ---------------------------------------------------------------------------


async def run_method_learning(
    *,
    data_dir: Path | None = None,
    today: date | None = None,
    replay: ReplayFn | None = None,
    score: ScoreFn | None = None,
    diagnose: DiagnoseFn | None = None,
    agent_for_method: Mapping[str, str] | None = None,
) -> list[MethodAbRun]:
    """方法学习闭环入口：聚合 → draft 候选 → 离线 A/B → 晋级门禁。

    ``method_learning_enabled`` 关闭（默认）→ 直接返回空列表，不读实验记录、不回放，
    与改造前完全一致（零回归）。开启后每个「方法 × 轴」达阈值的聚簇生成一个 draft
    候选，并在 ``method_learning_ab_case_ids``（手工钉死的固定案例集）上做配对 A/B。

    ``agent_for_method`` 决定用哪个待迭代 agent 回放（缺省按静态路由反查）：
    没有可迭代 agent 的方法（如 macro_overview 无回放入口）**不回放**，只留 draft
    候选并记录原因——拿错的 agent 回放出来的分数没有意义。
    """
    if not settings.method_learning_enabled:
        return []

    base = data_dir or get_data_dir()
    window_end = today or date.today()
    window_days = max(1, settings.method_learning_window_days)
    window_start = window_end - timedelta(days=window_days - 1)

    records = load_experiment_records(base)
    clusters = aggregate_error_axes(
        records,
        window_start=window_start,
        window_end=window_end,
        min_hits=settings.method_learning_min_axis_hits,
    )
    if not clusters:
        logger.info("method_learning_no_cluster", window_start=str(window_start))
        return []

    agents = agent_for_method or _default_agent_for_method()
    results: list[MethodAbRun] = []
    for cluster in clusters:
        current_version = read_method_version(cluster.method_id)
        # AI 诊断只作参考（产物带「AI 猜测，待人工核实」标记）；失败/空 → 退到确定性差距文本。
        llm_diagnosis = await diagnose_cluster(
            cluster, records=records, data_dir=base, diagnose=diagnose
        )
        # 双路召回：轴精确匹配 + 诊断文本语义匹配。结果只作为人工复核证据落盘，
        # **绝不**改写 cluster.method_id（切卡要改 agent 路由，属人工决策）。
        hits = retrieve_method_candidates(
            axes=(cast("ErrorAxis", cluster.axis),), diagnosis_text=llm_diagnosis
        )
        retrieval_evidence = [
            {
                "method_id": h.method_id,
                "score": h.score,
                "axis_score": h.axis_score,
                "text_score": h.text_score,
            }
            for h in hits
        ]
        candidate = candidate_from_cluster(
            cluster,
            candidate_id=f"cand_{cluster.method_id}_{cluster.axis}_{window_end:%Y%m%d}",
            new_method_version=bump_version(current_version),
            llm_diagnosis=llm_diagnosis,
            retrieval_hits=hits,
        )
        logger.info(
            "method_learning_candidate_created",
            method_id=cluster.method_id,
            axis=cluster.axis,
            count=cluster.count,
            candidate_id=candidate.candidate_id,
            retrieval_hit_ids=[h.method_id for h in hits],
        )
        agent_id = agents.get(cluster.method_id, "")
        if not agent_id:
            run = MethodAbRun(
                candidate=candidate,
                skipped_reason=f"no_iterable_agent:{cluster.method_id}",
                retrieval_hits=tuple(retrieval_evidence),
            )
        else:
            run = await run_method_ab(
                candidate,
                agent_id=agent_id,
                method_id=cluster.method_id,
                case_ids=list(settings.method_learning_ab_case_ids),
                data_dir=base,
                replay=replay,
                score=score,
                retrieval_hits=retrieval_evidence,
            )
        if run.skipped_reason:
            logger.warning(
                "method_learning_ab_skipped",
                candidate_id=candidate.candidate_id,
                reason=run.skipped_reason,
            )
            # 未跑成的候选也要留痕（人工可查"为什么没晋级"）；跑成的由 run_method_ab 落盘。
            _persist_run(
                base,
                run,
                method_id=cluster.method_id,
                comparison_id=f"{candidate.candidate_id}_skipped",
            )
        results.append(run)
    return results


def _default_agent_for_method() -> dict[str, str]:
    """静态路由反查：method_id → 可回放的 agent_id（只取真有回放入口的 agent）。"""
    from aistock_agent.iterate.adapters import iterable_agent_ids

    mapping: dict[str, str] = {}
    for agent_id in iterable_agent_ids():
        method_id = select_method(agent_id)
        if method_id:
            mapping.setdefault(method_id, agent_id)
    return mapping


def load_persisted_candidates(data_dir: Path | None = None) -> list[MethodCandidate]:
    """读回已落盘的候选（人工复核入口）；读不出/形状不符的跳过。"""
    base = data_dir or get_data_dir()
    cands: list[MethodCandidate] = []
    for path in sorted((base / "method_candidates").glob("*/candidate.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            cands.append(MethodCandidate.model_validate(payload["candidate"]))
        except (OSError, json.JSONDecodeError, KeyError, ValueError):
            logger.warning("method_learning_bad_candidate", path=str(path))
    return cands


def pending_promotions(data_dir: Path | None = None) -> dict[str, str]:
    """人工复核待办：``method_id → 待发布版本号``（只读，来自 ab_passed 候选）。

    复用 ``next_promoted_version``：它只推算"下一版本号"，**绝不写**方法卡；
    真正的发布是人看这份待办后手改 ``prompts/methods/*.yaml``（人工步骤）。
    """
    from aistock_agent.research.methods.method_selector import next_promoted_version

    candidates = load_persisted_candidates(data_dir)
    method_ids = sorted({c.feature_id for c in candidates if c.status == "ab_passed"})
    pending: dict[str, str] = {}
    for method_id in method_ids:
        version = next_promoted_version(method_id, candidates)
        if version:
            pending[method_id] = version
    return pending


__all__ = [
    "ErrorAxisCluster",
    "MethodAbRun",
    "ReplayFn",
    "ScoreFn",
    "aggregate_error_axes",
    "bump_version",
    "candidate_from_cluster",
    "load_experiment_records",
    "load_persisted_candidates",
    "pending_promotions",
    "record_axes",
    "run_method_ab",
    "run_method_learning",
    "synthesize_candidate_card",
]
