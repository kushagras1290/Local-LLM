"""Owner-granted authorization scopes (C05)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from suar.canonical import canonical_hash
from suar.clock import from_iso

POLICY_VERSION: Final = 1
Effect = Literal["READ", "REVERSIBLE", "IRREVERSIBLE", "EXTERNAL", "UNKNOWN"]


class NetworkScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False
    hosts: tuple[str, ...] = ()
    allow_private: bool = False


class ExternalAgentScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = False


class Scope(BaseModel):
    """What a task may do without asking. Anything outside it needs an exact approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scope_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")]
    policy_version: Literal[1] = POLICY_VERSION
    roots: tuple[str, ...] = ()
    effects: tuple[Effect, ...] = ("READ",)
    capabilities: tuple[str, ...] = ()
    # Lets the model make reversible changes unasked even after it has read content that could
    # have been written to manipulate it (SEC01). Off unless the owner accepts that risk.
    act_after_reading: bool = False
    network: NetworkScope = NetworkScope()
    external_agent: ExternalAgentScope = ExternalAgentScope()
    cost_limit_minor: Literal[0] = 0
    expires_utc: str | None = None

    @field_validator("effects")
    @classmethod
    def _standing_effects(cls, value: tuple[Effect, ...]) -> tuple[Effect, ...]:
        # These always need an approval bound to one exact action.
        forbidden = {"IRREVERSIBLE", "EXTERNAL", "UNKNOWN"} & set(value)
        if forbidden:
            raise ValueError(f"cannot be granted in advance: {', '.join(sorted(forbidden))}")
        return tuple(sorted(set(value)))

    @field_validator("capabilities")
    @classmethod
    def _sorted_capabilities(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted(set(value)))

    @field_validator("roots")
    @classmethod
    def _canonical_roots(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        home = Path.home().resolve()
        roots: list[str] = []
        for raw in value:
            path = Path(raw)
            if not path.is_absolute():
                raise ValueError("roots must be absolute paths")
            resolved = path.resolve()
            if not resolved.is_dir():
                raise ValueError(f"root is not a directory: {raw}")
            if any(resolved.samefile(item) for item in (home, *home.parents)):
                raise ValueError("a root may not be the home directory or one of its parents")
            roots.append(str(resolved))
        return tuple(sorted(set(roots)))

    @model_validator(mode="after")
    def _expiry_is_utc(self) -> Self:
        if self.expires_utc is not None:
            from_iso(self.expires_utc)
        return self

    def hash(self) -> str:
        return canonical_hash(self.model_dump(mode="json"))
