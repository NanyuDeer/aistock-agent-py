"""Worker manifest 模型与加载器（P0）。

manifest 是 worker 接入的唯一声明源：档位、能力枚举、触发方式、契约与降级。
本模块只做解析与结构校验，不导入 worker（避免 import 副作用）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml  # type: ignore[import-untyped]
from pydantic import BaseModel, ConfigDict, Field, field_validator

MANIFEST_DIR = Path(__file__).parent / "workers"

_ENTRY_RE = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")
_CAPABILITY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Trigger(_ManifestModel):
    type: Literal["cron", "interactive", "event", "manual"]
    job: str | None = None
    intent: str | None = None
    event: str | None = None

    @field_validator("job", "intent", "event")
    @classmethod
    def _non_empty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("trigger 字段不能为空字符串")
        return value


class Contracts(_ManifestModel):
    input: str | None = None
    output: str
    profile: str | None = None
    judgment_profile: str | None = None


class Rollout(_ManifestModel):
    mode_flag: str
    override_key: str


class Legacy(_ManifestModel):
    adapter: str | None = None
    callers: list[str] = Field(default_factory=list)
    delete_when: str = "D4"


class Degradation(_ManifestModel):
    research_failure: str = "legacy"
    contract_invalid: str = "insufficient"


class WorkerManifest(_ManifestModel):
    id: str
    owner: str
    entry: str
    status: Literal["legacy", "shadow", "active", "retired"]
    triggers: list[Trigger] = Field(min_length=1)
    contracts: Contracts
    capabilities: dict[str, str] = Field(min_length=1)
    rollout: Rollout | None = None
    flags: dict[str, bool | str] = Field(default_factory=dict)
    research_kernel: Literal["none", "t1", "a2", "full"] = "none"
    depends_on: list[str] = Field(default_factory=list)
    legacy: Legacy | None = None
    degradation: Degradation = Field(default_factory=Degradation)

    @field_validator("entry")
    @classmethod
    def _entry_format(cls, value: str) -> str:
        if not _ENTRY_RE.match(value):
            raise ValueError("entry 必须是 module:callable 格式")
        return value

    @field_validator("capabilities")
    @classmethod
    def _capability_names(cls, value: dict[str, str]) -> dict[str, str]:
        for key, env_name in value.items():
            if not _CAPABILITY_RE.match(key):
                raise ValueError(f"capability 名称非法: {key}")
            if not _CAPABILITY_RE.match(env_name):
                raise ValueError(f"capability 枚举名非法: {env_name}")
        return value


def load_manifest(name: str, *, directory: Path | None = None) -> WorkerManifest:
    """加载单个 manifest；文件不存在抛 FileNotFoundError。"""
    base = directory or MANIFEST_DIR
    path = base / f"{name}.manifest.yaml"
    if not path.is_file():
        raise FileNotFoundError(path)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return WorkerManifest.model_validate(data)


def load_all_manifests(*, directory: Path | None = None) -> dict[str, WorkerManifest]:
    """加载目录下全部 manifest，按 id 返回；目录不存在返回空字典。"""
    base = directory or MANIFEST_DIR
    if not base.is_dir():
        return {}
    loaded: dict[str, WorkerManifest] = {}
    for path in sorted(base.glob("*.manifest.yaml")):
        manifest = WorkerManifest.model_validate(
            yaml.safe_load(path.read_text(encoding="utf-8"))
        )
        loaded[manifest.id] = manifest
    return loaded
