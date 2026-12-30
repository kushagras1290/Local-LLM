"""The skill manifest (B29, C07). What a skill may do is what this states, and nothing else."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Final, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from suar.errors import InvalidRequest
from suar.framing import loads_strict
from suar.redaction import contains_secret

MANIFEST_NAME: Final = "manifest.json"
MAX_MANIFEST_BYTES: Final = 64 * 1024
MAX_STRING: Final = 4096
MAX_ITEMS: Final = 64
MAX_DEPTH: Final = 4
SKILL_ID_PATTERN: Final = r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){0,3}$"
VERSION_PATTERN: Final = r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$"
HASH_PATTERN: Final = r"^[0-9a-f]{64}$"
COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,63}$")
_PRINTABLE = r"^[^\x00-\x1f\x7f]*$"
# How far an effect class reaches. A new version that moves up needs an explicit grant.
EFFECT_RANK: Final[Mapping[str, int]] = {
    "READ": 0,
    "REVERSIBLE": 1,
    "IRREVERSIBLE": 2,
    "EXTERNAL": 2,
}

InputValue = str | int | bool | tuple[str | int, ...]


class SkillRejected(InvalidRequest):
    """A manifest or package the registry will not store."""


def safe_relative(path: str) -> str:
    """A plain path inside the package: no absolute path, no parent, no hidden name."""
    parts = path.split("/")
    if not 1 <= len(parts) <= MAX_DEPTH or not all(COMPONENT.match(part) for part in parts):
        raise ValueError(
            "must be a relative path of plain names inside the skill directory"
            f" (at most {MAX_DEPTH} levels, no '..', no leading dot)"
        )
    return path


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


Line = Annotated[str, Field(pattern=_PRINTABLE)]
InputName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
RelativePath = Annotated[str, Field(max_length=260), AfterValidator(safe_relative)]
Host = Annotated[
    str,
    Field(
        max_length=253,
        pattern=r"^(\*\.)?[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?"
        r"(\.[a-z0-9]([a-z0-9\-]{0,61}[a-z0-9])?)*$",
    ),
]


class Items(_Strict):
    type: Literal["string", "integer"]
    max_length: Annotated[int, Field(alias="maxLength", ge=1, le=MAX_STRING)] = MAX_STRING


class Property(_Strict):
    """One input, in the JSON Schema subset SUAR can check exactly."""

    type: Literal["string", "integer", "boolean", "array"]
    description: Annotated[Line, Field(max_length=300)] = ""
    enum: Annotated[tuple[str | int, ...], Field(min_length=1, max_length=32)] | None = None
    min_length: Annotated[int, Field(alias="minLength", ge=0, le=MAX_STRING)] = 0
    max_length: Annotated[int, Field(alias="maxLength", ge=1, le=MAX_STRING)] = MAX_STRING
    minimum: int | None = None
    maximum: int | None = None
    items: Items | None = None
    max_items: Annotated[int, Field(alias="maxItems", ge=1, le=MAX_ITEMS)] = MAX_ITEMS

    @model_validator(mode="after")
    def _keywords_fit_the_type(self) -> Self:
        given = self.model_fields_set
        allowed = {
            "string": {"enum", "min_length", "max_length"},
            "integer": {"enum", "minimum", "maximum"},
            "boolean": set[str](),
            "array": {"items", "max_items"},
        }[self.type] | {"type", "description"}
        if extra := sorted(given - allowed):
            raise ValueError(f"{', '.join(extra)} cannot be used with type {self.type}")
        if (self.type == "array") != (self.items is not None):
            raise ValueError("an array needs items, and only an array may have them")
        wanted = str if self.type == "string" else int
        if self.enum is not None and not all(type(item) is wanted for item in self.enum):
            raise ValueError("enum values must have the property's type")
        return self

    def problem(self, value: object) -> str | None:
        """Why ``value`` does not fit, or None. ``bool`` is never accepted as an integer."""
        if self.type == "boolean":
            return None if type(value) is bool else "must be true or false"
        if self.type == "array":
            assert self.items is not None  # noqa: S101 - guaranteed by the validator above
            if not isinstance(value, list | tuple):
                return "must be a list"
            if len(value) > self.max_items:
                return f"has more than {self.max_items} items"
            wanted = str if self.items.type == "string" else int
            if not all(type(item) is wanted for item in value):
                return f"items must all be of type {self.items.type}"
            if any(isinstance(item, str) and len(item) > self.items.max_length for item in value):
                return f"items may be at most {self.items.max_length} characters"
            return None
        if self.type == "string":
            if type(value) is not str:
                return "must be text"
            if not self.min_length <= len(value) <= self.max_length or "\0" in value:
                return f"must be {self.min_length} to {self.max_length} characters"
        else:
            if type(value) is not int:
                return "must be a whole number"
            if self.minimum is not None and value < self.minimum:
                return f"must be at least {self.minimum}"
            if self.maximum is not None and value > self.maximum:
                return f"must be at most {self.maximum}"
        if self.enum is not None and value not in self.enum:
            return f"must be one of {list(self.enum)}"
        return None


class InputSchema(_Strict):
    type: Literal["object"] = "object"
    additional_properties: Annotated[Literal[False], Field(alias="additionalProperties")] = False
    properties: Annotated[dict[InputName, Property], Field(max_length=24)] = Field(
        default_factory=dict
    )
    required: Annotated[tuple[InputName, ...], Field(max_length=24)] = ()

    @model_validator(mode="after")
    def _required_exist(self) -> Self:
        if unknown := sorted(set(self.required) - set(self.properties)):
            raise ValueError(f"required names are not properties: {', '.join(unknown)}")
        return self

    def problem(self, values: Mapping[str, object]) -> str | None:
        if unknown := sorted(set(values) - set(self.properties)):
            return f"unknown input {unknown[0]!r}"
        if missing := sorted(set(self.required) - set(values)):
            return f"input {missing[0]!r} is required"
        for name, value in values.items():
            if why := self.properties[name].problem(value):
                return f"input {name!r} {why}"
        return None


class Entry(_Strict):
    """The one program a skill runs: an interpreter from a fixed list and a file of its own."""

    interpreter: Literal["sh", "bash", "zsh", "python3"]
    script: RelativePath
    args: Annotated[
        tuple[Annotated[str, Field(max_length=256, pattern=r"^[^\x00]*$")], ...],
        Field(max_length=16),
    ] = ()


class Network(_Strict):
    enabled: bool = False
    hosts: Annotated[tuple[Host, ...], Field(max_length=16)] = ()

    @model_validator(mode="after")
    def _hosts_iff_enabled(self) -> Self:
        if self.enabled != bool(self.hosts):
            raise ValueError("list the hosts when network is enabled, and none when it is not")
        return self


class Files(_Strict):
    """Names of the inputs that hold a path the skill may read, or read and change."""

    read: Annotated[tuple[InputName, ...], Field(max_length=8)] = ()
    write: Annotated[tuple[InputName, ...], Field(max_length=8)] = ()


class Expect(_Strict):
    exit_code: Annotated[int, Field(ge=0, le=255)] = 0
    stdout_equals: Annotated[str, Field(max_length=16384)] | None = None
    stdout_contains: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=500)], ...], Field(max_length=8)
    ] = ()
    creates: Annotated[tuple[RelativePath, ...], Field(max_length=8)] = ()


class Case(_Strict):
    """A fixture run. Path inputs are relative and point into a private copy of the package."""

    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,47}$")]
    inputs: Annotated[dict[InputName, InputValue], Field(max_length=24)] = Field(
        default_factory=dict
    )
    expect: Expect = Expect()


class Manifest(_Strict):
    schema_version: Literal[1]
    name: Annotated[str, Field(pattern=SKILL_ID_PATTERN)]
    version: Annotated[str, Field(pattern=VERSION_PATTERN)]
    description: Annotated[Line, Field(min_length=1, max_length=500)]
    tags: Annotated[
        tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_\-]{1,31}$")], ...],
        Field(max_length=12),
    ] = ()
    platforms: Annotated[tuple[Literal["darwin-arm64"], ...], Field(min_length=1)] = (
        "darwin-arm64",
    )
    inputs: InputSchema = InputSchema()
    output: Literal["text", "json"] = "text"
    run: Entry
    effect: Literal["READ", "REVERSIBLE", "IRREVERSIBLE", "EXTERNAL"]
    capabilities: Annotated[
        tuple[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){1,3}$")], ...],
        Field(max_length=16),
    ] = ()
    network: Network = Network()
    files: Files = Files()
    package: Annotated[tuple[RelativePath, ...], Field(min_length=1, max_length=256)]
    tests: Annotated[tuple[Case, ...], Field(min_length=1, max_length=16)]
    timeout_ms: Annotated[int, Field(ge=100, le=3_600_000)] = 60_000
    limitations: Annotated[Line, Field(max_length=1000)] = ""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        folded = [path.casefold() for path in self.package]
        if len(set(folded)) != len(folded) or MANIFEST_NAME in folded:
            raise ValueError("package lists a file twice, or lists manifest.json itself")
        if self.run.script not in self.package:
            raise ValueError("run.script is not one of the package files")
        paths = (*self.files.read, *self.files.write)
        if len(set(paths)) != len(paths):
            raise ValueError("an input is listed twice in files (write already includes read)")
        for name in paths:
            spec = self.inputs.properties.get(name)
            if spec is None or spec.type != "string" or spec.enum is not None:
                raise ValueError(f"files names {name!r}, which is not a plain text input")
        if self.effect == "READ" and self.files.write:
            raise ValueError("a READ skill cannot declare files it writes")
        if self.effect == "EXTERNAL" and not self.network.enabled:
            raise ValueError("an EXTERNAL skill must declare its network hosts")
        if len({test.name for test in self.tests}) != len(self.tests):
            raise ValueError("two tests have the same name")
        for test in self.tests:
            self._check_test(test)
        return self

    def _check_test(self, test: Case) -> None:
        if why := self.inputs.problem(test.inputs):
            raise ValueError(f"test {test.name}: {why}")
        for name in (*self.files.read, *self.files.write):
            value = test.inputs.get(name)
            if value is None:
                continue
            try:
                safe_relative(str(value))
            except ValueError as error:
                raise ValueError(f"test {test.name}: input {name!r} {error}") from error
            if name in self.files.read and not any(
                path == value or path.startswith(f"{value}/") for path in self.package
            ):
                raise ValueError(f"test {test.name}: input {name!r} is not a package file")

    def path_inputs(self) -> dict[str, Literal["read", "write"]]:
        return {
            **dict.fromkeys(self.files.read, "read"),
            **dict.fromkeys(self.files.write, "write"),
        }

    def permissions(self) -> dict[str, object]:
        """What the owner is asked to grant, in one place."""
        return {
            "effect": self.effect,
            "network": self.network.enabled,
            "hosts": list(self.network.hosts),
            "reads": list(self.files.read),
            "writes": list(self.files.write),
            "capabilities": list(self.capabilities),
            "interpreter": self.run.interpreter,
            "script": self.run.script,
        }

    def input_schema(self) -> dict[str, object]:
        return self.inputs.model_dump(mode="json", by_alias=True, exclude_unset=True)


def parse_manifest(raw: bytes) -> Manifest:
    if len(raw) > MAX_MANIFEST_BYTES:
        raise SkillRejected(f"{MANIFEST_NAME} is larger than {MAX_MANIFEST_BYTES} bytes")
    try:
        text = raw.decode("utf-8")
        value = loads_strict(text)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise SkillRejected(f"{MANIFEST_NAME} is not valid JSON, or repeats a key") from error
    if not isinstance(value, dict):
        raise SkillRejected(f"{MANIFEST_NAME} must be a JSON object")
    if contains_secret(value):
        raise SkillRejected(f"{MANIFEST_NAME} contains a credential")
    try:
        return Manifest.model_validate_json(text)
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "manifest"
        raise SkillRejected(f"{MANIFEST_NAME}: {where}: {first['msg']}") from error


def new_permissions(new: Manifest, old: Manifest) -> list[str]:
    """What ``new`` may do that ``old`` could not (C07: no new permission without a grant)."""
    found: list[str] = []
    if EFFECT_RANK[new.effect] > EFFECT_RANK[old.effect] or (
        new.effect != old.effect and EFFECT_RANK[new.effect] == EFFECT_RANK[old.effect]
    ):
        found.append(f"effect {old.effect} -> {new.effect}")
    if new.network.enabled and not old.network.enabled:
        found.append("network access")
    found += [f"host {host}" for host in new.network.hosts if host not in old.network.hosts]
    found += [f"writes input {name}" for name in new.files.write if name not in old.files.write]
    found += [
        f"reads input {name}"
        for name in new.files.read
        if name not in (*old.files.read, *old.files.write)
    ]
    found += [f"capability {name}" for name in new.capabilities if name not in old.capabilities]
    return found
