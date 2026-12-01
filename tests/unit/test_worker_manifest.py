"""P0：worker manifest 模型与 loader 的失败测试。"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from aistock_agent.agents.manifest import (
    WorkerManifest,
    load_all_manifests,
    load_manifest,
)

VALID = """
id: morning
owner: morning-team
entry: aistock_agent.agents.workers.morning:run
status: legacy
triggers:
  - type: cron
    job: run_morning_job
contracts:
  output: BriefingEnvelope.v1
  profile: briefing_morning
  judgment_profile: morning
capabilities:
  briefing_contract: BRIEFING_CONTRACT_MODE
  research_kernel: RESEARCH_KERNEL_MODE
rollout:
  mode_flag: BRIEFING_CONTRACT_MODE
  override_key: morning
flags: {}
research_kernel: t1
depends_on:
  - research.contracts
"""


def _write(tmp_path: Path, name: str, text: str) -> Path:
    p = tmp_path / f"{name}.manifest.yaml"
    p.write_text(text, encoding="utf-8")
    return p


def test_load_valid_manifest(tmp_path: Path) -> None:
    _write(tmp_path, "morning", VALID)
    m = load_manifest("morning", directory=tmp_path)
    assert isinstance(m, WorkerManifest)
    assert m.id == "morning"
    assert m.status == "legacy"
    assert m.research_kernel == "t1"
    assert m.capabilities["briefing_contract"] == "BRIEFING_CONTRACT_MODE"
    assert m.contracts.judgment_profile == "morning"
    assert m.flags == {}


def test_flags_are_optional() -> None:
    text = VALID.replace("flags: {}\n", "")
    m = WorkerManifest.model_validate(
        __import__("yaml").safe_load(text)
    )
    assert m.flags == {}


def test_invalid_research_kernel_rejected() -> None:
    text = VALID.replace("research_kernel: t1", "research_kernel: unknown")
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(__import__("yaml").safe_load(text))


def test_missing_capabilities_rejected() -> None:
    text = VALID.replace(
        "capabilities:\n  briefing_contract: BRIEFING_CONTRACT_MODE\n  research_kernel: RESEARCH_KERNEL_MODE\n",
        "",
    )
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(__import__("yaml").safe_load(text))


def test_unknown_field_rejected() -> None:
    text = VALID + "\nunknown_field: true\n"
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(__import__("yaml").safe_load(text))


def test_entry_must_be_module_callable() -> None:
    text = VALID.replace(
        "entry: aistock_agent.agents.workers.morning:run",
        "entry: not-a-callable",
    )
    with pytest.raises(ValidationError):
        WorkerManifest.model_validate(__import__("yaml").safe_load(text))


def test_load_all_manifests(tmp_path: Path) -> None:
    _write(tmp_path, "morning", VALID)
    _write(tmp_path, "midday", VALID.replace("id: morning", "id: midday"))
    loaded = load_all_manifests(directory=tmp_path)
    assert set(loaded) == {"morning", "midday"}


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_manifest("missing", directory=tmp_path)
