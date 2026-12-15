"""M4 归档 manifest 扫描、统计与公开产物泄漏检查（文件系统只读）。

供内部评测台 ``shadow_console`` 与评测生成脚本共用；不 import 业务包。
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

M4_ARCHIVE_ROOT_ENV = "AISTOCK_M4_ARCHIVE_ROOT"
M4_FORMAL_ROOT_ENV = "AISTOCK_M4_FORMAL_ROOT"

#: 公开 HTML / 公开 RunArchive / 工作台里不得出现的私有映射与答案标识
PUBLIC_LEAK_TOKENS: tuple[str, ...] = (
    "v1_shadow",
    "ab_mapping",
    "answers.json",
    "source_by_side",
    "mapping_fingerprint",
    "private_marker",
)


def env_flag_enabled(name: str, env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return source.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def resolve_m4_archive_root(explicit: Path | None = None) -> Path | None:
    if explicit is not None:
        return explicit
    raw = os.environ.get(M4_ARCHIVE_ROOT_ENV)
    if raw and raw.strip():
        return Path(raw.strip())
    return None


def resolve_m4_formal_roots(explicit: Sequence[Path] | None = None) -> list[Path]:
    if explicit:
        return [Path(p) for p in explicit]
    raw = os.environ.get(M4_FORMAL_ROOT_ENV)
    if raw and raw.strip():
        return [Path(part) for part in raw.split(os.pathsep) if part.strip()]
    return []


def _sample_key(record: Mapping[str, Any]) -> tuple[str, str, str]:
    return (
        str(record.get("trade_date") or ""),
        str(
            record.get("state_row_version")
            or record.get("baseline_referenced_row_version")
            or ""
        ),
        str(
            record.get("payload_computed_at")
            or record.get("computed_at")
            or record.get("read_at")
            or ""
        ),
    )


def _load_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, "manifest_not_object"
    return raw, None


def scan_m4_manifests(root: Path | None) -> list[dict[str, Any]]:
    """递归扫描 M4 manifest；坏文件不抛异常，返回带 parse_error 的记录。"""
    if root is None or not Path(root).is_dir():
        return []
    root = Path(root)
    records: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    for path in sorted(root.rglob("manifest.json")):
        rel_parts = path.relative_to(root).parts
        if any(part.startswith(".tmp-") for part in rel_parts):
            continue
        if path in seen_paths:
            continue
        seen_paths.add(path)
        raw, error = _load_json(path)
        if raw is None:
            records.append(
                {
                    "manifest_path": str(path),
                    "trade_date": "",
                    "capture_status": "unknown",
                    "admission_status": "unknown",
                    "state_row_version": None,
                    "payload_row_version": None,
                    "state_computed_at": "",
                    "payload_computed_at": "",
                    "read_at": "",
                    "write_succeeded_at": "",
                    "sha256": {},
                    "failure_reason": error,
                    "reasons": [],
                    "version_match": False,
                    "parse_error": error or "unparsable",
                }
            )
            continue
        # 只收 M4 归档 manifest（避免混入同根下其它 manifest）
        if "capture_status" not in raw and "admission_status" not in raw:
            if raw.get("schema_version") != "m4.archive.manifest.v1":
                continue
        state_rv = raw.get("state_row_version")
        payload_rv = raw.get("payload_row_version")
        records.append(
            {
                "manifest_path": str(path),
                "schema_version": raw.get("schema_version"),
                "trade_date": str(raw.get("trade_date") or ""),
                "capture_status": str(raw.get("capture_status") or "unknown"),
                "admission_status": str(raw.get("admission_status") or "unknown"),
                "state_row_version": state_rv,
                "payload_row_version": payload_rv,
                "state_computed_at": str(raw.get("state_computed_at") or ""),
                "payload_computed_at": str(raw.get("payload_computed_at") or ""),
                "read_at": str(raw.get("read_at") or ""),
                "write_succeeded_at": str(raw.get("write_succeeded_at") or ""),
                "sha256": raw.get("sha256") if isinstance(raw.get("sha256"), dict) else {},
                "failure_reason": raw.get("failure_reason"),
                "reasons": list(raw.get("reasons") or [])
                if isinstance(raw.get("reasons"), list)
                else [],
                "fixture_kind": str(raw.get("fixture_kind") or "real"),
                "version_match": bool(state_rv) and state_rv == payload_rv,
                "parse_error": None,
            }
        )
    records.sort(
        key=lambda r: (
            str(r.get("trade_date") or ""),
            str(r.get("state_row_version") or ""),
            str(r.get("payload_computed_at") or ""),
            str(r.get("manifest_path") or ""),
        )
    )
    return records


def scan_formal_packages(dirs: Sequence[Path] | None) -> list[dict[str, Any]]:
    """扫描 formal 打包成功结果：只有 packaging.mode=formal 且 status=succeeded 才计入。"""
    roots = [Path(p) for p in (dirs or []) if p is not None]
    records: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("manifest.json")):
            if path in seen:
                continue
            seen.add(path)
            raw, error = _load_json(path)
            if raw is None:
                continue
            packaging = raw.get("packaging")
            if not isinstance(packaging, dict):
                continue
            if packaging.get("mode") != "formal" or packaging.get("status") != "succeeded":
                continue
            records.append(
                {
                    "manifest_path": str(path),
                    "trade_date": str(raw.get("trade_date") or ""),
                    "state_row_version": raw.get("state_row_version")
                    or raw.get("baseline_referenced_row_version"),
                    "payload_computed_at": raw.get("payload_computed_at")
                    or raw.get("computed_at"),
                    "label": str(raw.get("label") or ""),
                    "packaging": packaging,
                }
            )
    records.sort(
        key=lambda r: (
            str(r.get("trade_date") or ""),
            str(r.get("state_row_version") or ""),
            str(r.get("payload_computed_at") or ""),
        )
    )
    return records


def select_formal_packages_per_day(
    formal_packages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """每日只冻结首对合格样本：同一交易日多条 formal 成功时只取排序后的第一条。"""
    selected: dict[str, dict[str, Any]] = {}
    for pkg in formal_packages:
        date = str(pkg.get("trade_date") or "")
        if not date or date in selected:
            continue
        selected[date] = dict(pkg)
    return [selected[date] for date in sorted(selected)]


SCORING_MIN_DAYS = 6


def scoring_state(
    formal_packages: Sequence[Mapping[str, Any]],
    *,
    scoring_locked: bool,
    unblind_confirmed: bool,
) -> dict[str, object]:
    """评分阶段可见性状态机。

    - 满 6 个独立合格交易日（formal 成功独立交易日）后才可发匿名包；
    - 评分锁定（scoring_locked）并由组长确认揭盲（unblind_confirmed）后，
      共享 8899 才允许发布具名对照；
    - 满 6 日但未锁分（或未揭盲确认）时仍无具名对照。
    """
    days = len(select_formal_packages_per_day(formal_packages))
    anonymous_ready = days >= SCORING_MIN_DAYS
    named_visible = bool(anonymous_ready and scoring_locked and unblind_confirmed)
    return {
        "formal_day_count": days,
        "anonymous_package_ready": anonymous_ready,
        "scoring_locked": bool(scoring_locked),
        "unblind_confirmed": bool(unblind_confirmed),
        "named_comparison_visible": named_visible,
    }


def compute_m4_stats(
    manifests: Sequence[Mapping[str, Any]],
    formal_packages: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    admissible = {
        _sample_key(m)
        for m in manifests
        if m.get("capture_status") == "captured" and m.get("admission_status") == "qualified"
    }
    formal_selected = select_formal_packages_per_day(formal_packages)
    formal_days = {str(p.get("trade_date") or "") for p in formal_selected}
    return {
        "manifest_count": len(manifests),
        "admissible_count": len(admissible),
        # 正式进度按独立交易日计数；同一天多份 formal 成功只算 1 天
        "formal_count": len(formal_days),
        "formal_package_count": len(formal_packages),
        "captured_count": sum(1 for m in manifests if m.get("capture_status") == "captured"),
        "failed_count": sum(1 for m in manifests if m.get("capture_status") == "failed"),
        "qualified_count": sum(
            1 for m in manifests if m.get("admission_status") == "qualified"
        ),
        "rejected_count": sum(1 for m in manifests if m.get("admission_status") == "rejected"),
        "parse_error_count": sum(1 for m in manifests if m.get("parse_error")),
    }


def _private_marker_tokens(private_dirs: Iterable[Path]) -> list[str]:
    tokens: list[str] = []
    for private_dir in private_dirs:
        root = Path(private_dir)
        if not root.is_dir():
            continue
        for f in sorted(root.rglob("*.json")):
            try:
                raw = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict):
                for key in ("private_marker", "sentinel"):
                    val = raw.get(key)
                    if isinstance(val, str) and val:
                        tokens.append(val)
    return tokens


def check_public_leaks(
    *,
    html_path: Path | None = None,
    runs_dir: Path | None = None,
    workbench_path: Path | None = None,
    private_dirs: Sequence[Path] | None = None,
    forbidden_tokens: Sequence[str] | None = None,
) -> list[str]:
    """检查公开 HTML / 公开 RunArchive / 工作台是否泄漏私有映射或答案标识。"""
    tokens: list[str] = list(forbidden_tokens or PUBLIC_LEAK_TOKENS)
    private_list = [Path(p) for p in (private_dirs or [])]
    tokens.extend(_private_marker_tokens(private_list))
    for p in private_list:
        tokens.append(str(p))
    # 去重保序
    unique_tokens: list[str] = []
    for tok in tokens:
        if tok and tok not in unique_tokens:
            unique_tokens.append(tok)

    hits: list[str] = []

    def _scan_text(label: str, text: str) -> None:
        for tok in unique_tokens:
            if tok in text:
                hits.append(f"{label}: {tok}")

    public_files: list[Path] = []
    if html_path is not None and Path(html_path).is_file():
        public_files.append(Path(html_path))
    if runs_dir is not None and Path(runs_dir).is_dir():
        public_files.extend(sorted(Path(runs_dir).rglob("*.json")))
    if workbench_path is not None and Path(workbench_path).is_file():
        public_files.append(Path(workbench_path))

    for path in public_files:
        if path.name in ("ab_mapping.json", "answers.json"):
            hits.append(f"{path}: private_filename")
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        _scan_text(str(path), text)

    # 公开 RunArchive 目录不得出现私有文件
    if runs_dir is not None and Path(runs_dir).is_dir():
        for forbidden_name in ("ab_mapping.json", "answers.json"):
            for found in Path(runs_dir).rglob(forbidden_name):
                hits.append(f"{found}: private_filename")
    return hits
