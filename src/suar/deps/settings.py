"""``[features.deps]``: owner-set limits for dependency acquisition."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

AbsolutePath = Annotated[str, Field(pattern=r"^/[^\x00]*$", max_length=4096)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Directories searched for toolchains. Unset: the same ones shell.exec trusts.
    search_path: list[AbsolutePath] | None = None
    # A shared package cache. Unset: each project keeps its own under .suar-deps/cache.
    cache_dir: AbsolutePath | None = None
    # Registries the owner trusts beyond each ecosystem's official one: an https URL, or for
    # Python an absolute directory of wheels.
    registries: dict[str, list[Annotated[str, Field(max_length=2048)]]] = Field(
        default_factory=dict
    )
    step_timeout_seconds: Annotated[int, Field(ge=5, le=3600)] = 900
    install_timeout_seconds: Annotated[int, Field(ge=10, le=3600)] = 1800
    probe_timeout_seconds: Annotated[int, Field(ge=1, le=60)] = 10
    # When set, a downloaded rustup-init must have exactly this digest.
    rustup_init_sha256: Annotated[str | None, Field(pattern=r"^[0-9a-f]{64}$")] = None
