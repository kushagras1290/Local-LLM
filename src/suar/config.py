"""Versioned, strictly validated configuration (C10, B02)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from suar.canonical import canonical_hash
from suar.errors import ConfigError
from suar.redaction import contains_secret

SCHEMA_VERSION = 1
Mode = Literal["instant", "thinking", "deep_research"]

PINNED_REPO = "mlx-community/Qwen3-4B-4bit"
PINNED_REVISION = "4dcb3d101c2a062e5c1d4bb173588c54ea6c4d25"

Positive = Annotated[int, Field(gt=0)]
NonNegative = Annotated[int, Field(ge=0)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ModelConfig(_Strict):
    repo: Annotated[str, Field(pattern=r"^[\w.\-]+/[\w.\-]+$")] = PINNED_REPO
    # A full commit hash is required: a branch or tag name is not a pin.
    revision: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")] = PINNED_REVISION
    directory: str | None = None
    quantization_bits: Literal[4] = 4
    runtime: Literal["mlx-lm"] = "mlx-lm"
    working_context_tokens: Annotated[int, Field(ge=2048, le=32768)] = 8192
    generation_reserve_tokens: Annotated[int, Field(ge=256, le=8192)] = 2600
    idle_unload_seconds: Positive = 60


class ModeBudget(_Strict):
    wall_seconds: Positive
    absolute_deadline_seconds: Positive
    tool_calls: Positive
    search_queries: Positive
    generated_tokens: Positive
    repair_cycles: NonNegative = 3


class ModesConfig(_Strict):
    instant: ModeBudget = ModeBudget(
        wall_seconds=30,
        absolute_deadline_seconds=3600,
        tool_calls=5,
        search_queries=2,
        generated_tokens=4000,
    )
    thinking: ModeBudget = ModeBudget(
        wall_seconds=600,
        absolute_deadline_seconds=14400,
        tool_calls=25,
        search_queries=10,
        generated_tokens=30000,
    )
    deep_research: ModeBudget = ModeBudget(
        wall_seconds=1800,
        absolute_deadline_seconds=86400,
        tool_calls=100,
        search_queries=30,
        generated_tokens=120000,
    )

    def get(self, mode: Mode) -> ModeBudget:
        budget = getattr(self, mode)
        assert isinstance(budget, ModeBudget)  # noqa: S101 - narrows getattr for the type checker
        return budget


class NetworkConfig(_Strict):
    enabled: bool = True
    # The owner's own SearXNG with its JSON format enabled. Loopback only.
    searxng_url: Annotated[str | None, Field(pattern=r"^http://127\.0\.0\.1:[1-9]\d{1,4}$")] = None
    # Hard constraints: the only accepted value is False.
    allow_cloud_inference: Literal[False] = False
    paid_fallback: Literal[False] = False


class VoiceConfig(_Strict):
    mic_on_at_login: Literal[False] = False
    tts_auto_play: bool = False
    active_session_timeout_seconds: Positive = 300


class ResourcesConfig(_Strict):
    inference_workers: Literal[1] = 1
    disk_reserve_gb: NonNegative = 50
    max_concurrent_tasks: Annotated[int, Field(ge=1, le=8)] = 2
    max_queued_tasks: Annotated[int, Field(ge=1, le=10000)] = 200
    artifact_quota_mb: Positive = 10240


class DelegationConfig(_Strict):
    enabled: bool = False
    additional_paid_usage: Literal[False] = False


class ExecutionConfig(_Strict):
    lease_seconds: Annotated[int, Field(ge=5, le=600)] = 30
    lease_renew_seconds: Annotated[int, Field(ge=1, le=300)] = 10
    approval_ttl_seconds: Annotated[int, Field(ge=10, le=86400)] = 900
    cancel_grace_seconds: Annotated[int, Field(ge=0, le=60)] = 3
    log_cap_bytes: Annotated[int, Field(ge=4096, le=268435456)] = 8 * 1024 * 1024
    trash_directory: str | None = None


def _floats_as_text(value: object) -> object:
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, dict):
        return {key: _floats_as_text(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_floats_as_text(item) for item in value]
    return value


class Config(_Strict):
    schema_version: Literal[1]
    model: ModelConfig = ModelConfig()
    mode: ModesConfig = ModesConfig()
    network: NetworkConfig = NetworkConfig()
    voice: VoiceConfig = VoiceConfig()
    resources: ResourcesConfig = ResourcesConfig()
    delegation: DelegationConfig = DelegationConfig()
    execution: ExecutionConfig = ExecutionConfig()
    # One table per feature, validated by the feature when the supervisor starts.
    features: dict[str, dict[str, object]] = Field(default_factory=dict)

    def digest(self) -> str:
        # Feature tables may hold decimals, which canonical form leaves out, so hash their text.
        return canonical_hash(_floats_as_text(self.model_dump(mode="json")))

    def model_directory(self) -> Path:
        if self.model.directory is not None:
            return Path(self.model.directory).expanduser()
        name = self.model.repo.rsplit("/", 1)[1]
        source_root = Path(__file__).resolve().parents[2]
        return source_root / ".models" / name / self.model.revision


def parse_config(text: str) -> Config:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"configuration is not valid TOML: {error}") from error
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ConfigError(f"unsupported configuration schema_version {version!r}")
    if contains_secret(raw):
        raise ConfigError("configuration contains a credential; store it in Keychain instead")
    try:
        config = Config.model_validate(raw)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in item['loc'])}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
        raise ConfigError(f"invalid configuration: {problems}") from error
    if config.execution.lease_renew_seconds * 2 > config.execution.lease_seconds:
        raise ConfigError("execution.lease_renew_seconds must be at most half of lease_seconds")
    if config.model.generation_reserve_tokens * 2 > config.model.working_context_tokens:
        raise ConfigError("model.generation_reserve_tokens must fit in half the working context")
    return config


def load_config(path: Path) -> Config:
    if not path.exists():
        return Config(schema_version=1)
    try:
        return parse_config(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as error:
        raise ConfigError(f"cannot read configuration {path}") from error


def render(config: Config) -> str:
    return json.dumps(config.model_dump(mode="json"), indent=2, sort_keys=True)
