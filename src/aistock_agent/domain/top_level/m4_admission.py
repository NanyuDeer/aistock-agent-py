"""V1-M4 自动归档准入复核（app-api 归档格式的唯一 Python 准入逻辑）。

复核内容：
1. 四份文件哈希：`state_daily.json` / `market_insight_daily.json`（manifest.sha256）
   与 `case.json` / `slot.json`（manifest.aux_sha256）；
2. 行版本：state_daily 现场计算 row_version == payload.provenance.state.row_version_id
   == manifest 声明的两份 row_version；
3. 时点凭证：状态行/基线 computed_at <= read_at <= 交易日北京时间 19:00，
   且 case/slot 与交易日/19:00 名义截面一致。

正式打包、评测读取共用本模块，禁止各自实现一套判定。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from aistock_agent.domain.top_level.market_insight_shadow import StateFacts, row_version
from aistock_agent.schemas.top_level_contract import CaseEnvelope, SlotEnvelope

SHANGHAI = timezone(timedelta(hours=8))
NOMINAL_CUTOFF = "19:00"


@dataclass(frozen=True)
class M4ArchiveAdmission:
    ok: bool
    reasons: tuple[str, ...]
    archive_dir: Path
    manifest_path: Path
    manifest: dict[str, Any]
    state: dict[str, Any] | None
    payload: dict[str, Any] | None
    case: CaseEnvelope | None
    slot: SlotEnvelope | None
    state_row_version: str
    payload_row_version: str
    read_at: datetime | None
    state_computed_at: datetime | None
    payload_computed_at: datetime | None
    sha256: dict[str, str]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _load_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, "json_not_object"
    return raw, None


def _dt(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(SHANGHAI)


def unwrap_market_insight(raw: dict[str, Any]) -> dict[str, Any]:
    payload = raw.get("payload")
    if isinstance(payload, dict):
        return payload
    return raw


def payload_row_version_id(payload: dict[str, Any]) -> str:
    provenance = payload.get("provenance")
    if not isinstance(provenance, dict):
        return ""
    state = provenance.get("state")
    if not isinstance(state, dict):
        return ""
    return str(state.get("row_version_id") or state.get("row_version") or "")


def _failed(
    archive_dir: Path,
    manifest_path: Path,
    reasons: list[str],
    *,
    manifest: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    case: CaseEnvelope | None = None,
    slot: SlotEnvelope | None = None,
    state_rv: str = "",
    payload_rv: str = "",
    read_at: datetime | None = None,
    state_at: datetime | None = None,
    payload_at: datetime | None = None,
    sha256: dict[str, str] | None = None,
) -> M4ArchiveAdmission:
    return M4ArchiveAdmission(
        ok=False,
        reasons=tuple(reasons),
        archive_dir=archive_dir,
        manifest_path=manifest_path,
        manifest=manifest or {},
        state=state,
        payload=payload,
        case=case,
        slot=slot,
        state_row_version=state_rv,
        payload_row_version=payload_rv,
        read_at=read_at,
        state_computed_at=state_at,
        payload_computed_at=payload_at,
        sha256=sha256 or {},
    )


def verify_archive_dir(archive_dir: Path) -> M4ArchiveAdmission:
    """复核一个 app-api 自动归档版本目录；任何一项不满足即 ok=False 并列出原因。"""
    archive_dir = Path(archive_dir)
    manifest_path = archive_dir / "manifest.json"
    manifest, manifest_err = _load_json(manifest_path)
    if manifest is None:
        return _failed(
            archive_dir,
            manifest_path,
            [f"manifest_unparsable:{manifest_err}"],
        )

    reasons: list[str] = []
    if manifest.get("capture_status") != "captured":
        reasons.append("capture_status_not_captured")

    sha256_actual: dict[str, str] = {}
    file_bytes: dict[str, bytes] = {}
    aux = manifest.get("aux_sha256")
    aux_map = aux if isinstance(aux, dict) else {}
    main_sha = manifest.get("sha256")
    main_sha_map = main_sha if isinstance(main_sha, dict) else {}
    specs = (
        ("state_daily.json", "state", "sha256"),
        ("market_insight_daily.json", "insight", "sha256"),
        ("case.json", "case", "aux_sha256"),
        ("slot.json", "slot", "aux_sha256"),
    )
    for filename, stem, group in specs:
        path = archive_dir / filename
        if not path.is_file():
            reasons.append(f"{stem}_file_missing")
            continue
        try:
            data = path.read_bytes()
        except OSError:
            reasons.append(f"{stem}_file_missing")
            continue
        file_bytes[filename] = data
        actual = _sha256_bytes(data)
        sha256_actual[filename] = actual
        expected_raw: object = (
            main_sha_map.get(filename) if group == "sha256" else aux_map.get(filename)
        )
        expected = expected_raw if isinstance(expected_raw, str) and expected_raw else ""
        if not expected:
            reasons.append(f"{stem}_file_hash_missing")
        elif actual != expected:
            reasons.append(f"{stem}_file_hash_mismatch")

    state: dict[str, Any] | None = None
    insight_row: dict[str, Any] | None = None
    if "state_daily.json" in file_bytes:
        try:
            raw_state = json.loads(file_bytes["state_daily.json"].decode("utf-8"))
            if isinstance(raw_state, dict):
                state = raw_state
            else:
                reasons.append("state_json_invalid")
        except (UnicodeDecodeError, json.JSONDecodeError):
            reasons.append("state_json_invalid")
    if "market_insight_daily.json" in file_bytes:
        try:
            raw_insight = json.loads(file_bytes["market_insight_daily.json"].decode("utf-8"))
            if isinstance(raw_insight, dict):
                insight_row = raw_insight
            else:
                reasons.append("baseline_json_invalid")
        except (UnicodeDecodeError, json.JSONDecodeError):
            reasons.append("baseline_json_invalid")

    payload = unwrap_market_insight(insight_row) if insight_row is not None else None
    facts = StateFacts.from_payload(state) if state is not None else None
    if state is not None and facts is None:
        reasons.append("state_row_unparsable")
    actual_rv = row_version(facts) if facts is not None else ""
    payload_rv = payload_row_version_id(payload) if payload is not None else ""

    manifest_state_rv = str(manifest.get("state_row_version") or "")
    manifest_payload_rv = str(manifest.get("payload_row_version") or "")
    if not payload_rv:
        reasons.append("baseline_row_version_missing")
    elif actual_rv and payload_rv != actual_rv:
        reasons.append("baseline_row_version_mismatch")
    if not manifest_state_rv:
        reasons.append("manifest_state_row_version_missing")
    elif actual_rv and manifest_state_rv != actual_rv:
        reasons.append("manifest_state_row_version_mismatch")
    if not manifest_payload_rv:
        reasons.append("manifest_payload_row_version_missing")
    elif payload_rv and manifest_payload_rv != payload_rv:
        reasons.append("manifest_payload_row_version_mismatch")

    trade_date = str(manifest.get("trade_date") or "")
    cutoff: datetime | None = None
    if len(trade_date) == 10:
        try:
            cutoff = datetime.fromisoformat(f"{trade_date}T{NOMINAL_CUTOFF}:00+08:00")
        except ValueError:
            cutoff = None
    if cutoff is None:
        reasons.append("trade_date_invalid")

    read_raw = manifest.get("read_at")
    read_at = _dt(read_raw)
    state_at_raw = manifest.get("state_computed_at")
    if not state_at_raw and state is not None:
        state_at_raw = state.get("computed_at")
    state_at = _dt(state_at_raw)
    payload_at_raw = manifest.get("payload_computed_at")
    if not payload_at_raw and insight_row is not None:
        payload_at_raw = insight_row.get("computed_at")
    if not payload_at_raw and payload is not None:
        payload_at_raw = payload.get("computed_at")
    payload_at = _dt(payload_at_raw)

    if read_at is None:
        reasons.append("missing_read_at" if not read_raw else "read_at_unparsable")
    if state_at is None:
        reasons.append("state_computed_at_missing")
    if payload_at is None:
        reasons.append("payload_computed_at_missing")
    if read_at is not None and cutoff is not None and read_at > cutoff:
        reasons.append("read_after_cutoff")
    if read_at is not None and state_at is not None and state_at > read_at:
        reasons.append("state_computed_after_read")
    if read_at is not None and payload_at is not None and payload_at > read_at:
        reasons.append("payload_computed_after_read")

    case: CaseEnvelope | None = None
    slot: SlotEnvelope | None = None
    if "case.json" in file_bytes:
        try:
            raw_case = json.loads(file_bytes["case.json"].decode("utf-8"))
            case = CaseEnvelope.model_validate(raw_case)
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError):
            reasons.append("case_json_invalid")
    if "slot.json" in file_bytes:
        try:
            raw_slot = json.loads(file_bytes["slot.json"].decode("utf-8"))
            slot = SlotEnvelope.model_validate(raw_slot)
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError):
            reasons.append("slot_json_invalid")
    if case is not None and trade_date:
        anchor = case.anchor_date.isoformat()
        if anchor != trade_date:
            reasons.append("case_trade_date_mismatch")
    if slot is not None and trade_date:
        run_date = slot.run_date.isoformat()
        if run_date != trade_date:
            reasons.append("slot_trade_date_mismatch")
    if slot is not None and cutoff is not None:
        slot_cutoff = slot.data_cutoff.astimezone(SHANGHAI)
        if slot_cutoff != cutoff:
            reasons.append("slot_cutoff_not_1900")

    ok = not reasons
    return M4ArchiveAdmission(
        ok=ok,
        reasons=tuple(reasons),
        archive_dir=archive_dir,
        manifest_path=manifest_path,
        manifest=manifest,
        state=state,
        payload=payload,
        case=case,
        slot=slot,
        state_row_version=actual_rv,
        payload_row_version=payload_rv,
        read_at=read_at,
        state_computed_at=state_at,
        payload_computed_at=payload_at,
        sha256=sha256_actual,
    )
