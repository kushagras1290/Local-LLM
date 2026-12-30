"""Pinned tool definitions: digests, bounded validation, and what the model is allowed to see.

Everything a server advertises is third-party text. It is hashed exactly as received, validated
with a deliberately small JSON Schema subset (no regular expressions and no remote references
from an untrusted source), and shown to the model only after clipping and character filtering.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Final

from suar.mcp.errors import McpFailure

MAX_TOOLS: Final = 64
MAX_TOOL_BYTES: Final = 32 * 1024
MAX_LISTING_BYTES: Final = 512 * 1024
DESCRIPTION_CHARS: Final = 300
FIELD_DESCRIPTION_CHARS: Final = 160
SHOWN_SCHEMA_CHARS: Final = 4000
SHOWN_DEPTH: Final = 6
VALIDATION_DEPTH: Final = 32
VALIDATION_NODES: Final = 20_000
MAX_ENUM_SHOWN: Final = 20

TOOL_NAME: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
PROPERTY_NAME: Final = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")
# The parts of a tool definition that are pinned. Icons and transport hints are not behaviour.
PINNED_FIELDS: Final = (
    "name",
    "title",
    "description",
    "inputSchema",
    "outputSchema",
    "annotations",
)
_SHOWN_KEYS: Final = frozenset(
    {"type", "properties", "required", "items", "enum", "description", "anyOf", "oneOf", "allOf"}
)
_TYPES: Final[dict[str, tuple[type, ...]]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "boolean": (bool,),
    "null": (type(None),),
    "integer": (int,),
    "number": (int, float),
}


def digest(value: object) -> str:
    """SHA-256 over sorted, compact JSON. Unlike ``canonical_hash`` it accepts decimals.

    The input always comes from one ``json.loads`` call, so equal documents hash equally.
    """
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


def plain(text: object, limit: int) -> str:
    """One line of printable text with no template control characters, clipped."""
    words = "".join(c if c.isprintable() and c not in "<>|`" else " " for c in str(text)).split()
    line = " ".join(words)
    return line if len(line) <= limit else f"{line[: limit - 1]}…"


@dataclass(frozen=True, slots=True)
class PinnedTool:
    """One advertised tool exactly as approved."""

    name: str
    definition: dict[str, object]
    sha256: str
    # Why SUAR does not expose it, or None. It is pinned either way.
    unusable: str | None

    @property
    def description(self) -> str:
        return str(self.definition.get("description") or "")

    @property
    def input_schema(self) -> dict[str, object]:
        schema = self.definition.get("inputSchema")
        return schema if isinstance(schema, dict) else {}

    @property
    def output_schema(self) -> dict[str, object] | None:
        schema = self.definition.get("outputSchema")
        return schema if isinstance(schema, dict) else None


def _unusable(definition: dict[str, object]) -> str | None:
    name = definition["name"]
    if not isinstance(name, str) or not TOOL_NAME.match(name):
        return "its name has characters SUAR does not accept in a tool name"
    schema = definition.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type", "object") != "object":
        return "its input schema is not an object schema"
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        return "its input schema has malformed properties"
    if any(not PROPERTY_NAME.match(str(key)) for key in properties):
        return "a parameter name has characters SUAR does not accept"
    return None


def pin_tools(advertised: list[object]) -> tuple[PinnedTool, ...]:
    """Normalize a ``tools/list`` result into pinned definitions, sorted by name."""
    if len(advertised) > MAX_TOOLS:
        raise McpFailure(f"the server advertises more than {MAX_TOOLS} tools", reason="MCP_LIMIT")
    if len(json.dumps(advertised, ensure_ascii=False)) > MAX_LISTING_BYTES:
        raise McpFailure("the server's tool list is too large", reason="MCP_LIMIT")
    pinned: dict[str, PinnedTool] = {}
    for item in advertised:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise McpFailure("the server advertised a tool without a name", reason="MCP_LIMIT")
        definition = {key: item[key] for key in PINNED_FIELDS if item.get(key) is not None}
        name = str(definition["name"])
        if name in pinned:
            raise McpFailure("the server advertised two tools with one name", reason="MCP_LIMIT")
        if len(json.dumps(definition, ensure_ascii=False)) > MAX_TOOL_BYTES:
            raise McpFailure("a tool definition is too large", reason="MCP_LIMIT")
        pinned[name] = PinnedTool(name, definition, digest(definition), _unusable(definition))
    return tuple(pinned[name] for name in sorted(pinned))


def pin_digest(protocol: str, server: dict[str, object], tools: tuple[PinnedTool, ...]) -> str:
    """What the owner approves: protocol revision, server identity and every definition."""
    identity = {key: server.get(key) for key in ("name", "version")}
    return digest(
        {"protocol": protocol, "server": identity, "tools": {t.name: t.sha256 for t in tools}}
    )


def shown_schema(schema: dict[str, object]) -> dict[str, object]:
    """The input schema as the model sees it: structure only, short filtered descriptions."""
    for describe in (True, False):
        shown = _shown(schema, 0, describe)
        if isinstance(shown, dict) and len(json.dumps(shown)) <= SHOWN_SCHEMA_CHARS:
            return shown
    names = [key for key in _mapping(schema.get("properties")) if PROPERTY_NAME.match(key)]
    return {"type": "object", "properties": {name: {} for name in names[:MAX_ENUM_SHOWN]}}


def _mapping(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def _shown(value: object, depth: int, describe: bool) -> object:
    if not isinstance(value, dict) or depth > SHOWN_DEPTH:
        return {}
    out: dict[str, object] = {}
    for key, item in value.items():
        if key not in _SHOWN_KEYS or (key == "description" and not describe):
            continue
        if key == "description":
            out[key] = plain(item, FIELD_DESCRIPTION_CHARS)
        elif key == "properties":
            out[key] = {
                name: _shown(child, depth + 1, describe)
                for name, child in _mapping(item).items()
                if PROPERTY_NAME.match(name)
            }
        elif key == "items":
            out[key] = _shown(item, depth + 1, describe)
        elif key in ("anyOf", "oneOf", "allOf"):
            if isinstance(item, list):
                out[key] = [_shown(child, depth + 1, describe) for child in item[:MAX_ENUM_SHOWN]]
        elif key == "enum":
            if isinstance(item, list):
                out[key] = [_scalar(child) for child in item[:MAX_ENUM_SHOWN]]
        elif key == "required":
            if isinstance(item, list):
                out[key] = [name for name in item if isinstance(name, str)][:MAX_TOOLS]
        elif isinstance(item, str) or (
            isinstance(item, list) and all(isinstance(entry, str) for entry in item)
        ):
            out[key] = item
    return out


def _scalar(value: object) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    return plain(value, 80)


def example(schema: dict[str, object]) -> dict[str, object]:
    """A minimal call shape built from the required parameters. Values are placeholders."""
    samples: dict[str, object] = {
        "string": "text",
        "integer": 1,
        "number": 1,
        "boolean": True,
        "array": [],
        "object": {},
    }
    properties = _mapping(schema.get("properties"))
    required = schema.get("required")
    built: dict[str, object] = {}
    for name in required if isinstance(required, list) else []:
        if isinstance(name, str) and PROPERTY_NAME.match(name):
            kind = _mapping(properties.get(name)).get("type")
            built[name] = samples.get(kind, "text") if isinstance(kind, str) else "text"
    return built


class _Budget:
    """Bounds the work one validation may do, whatever the schema's composition looks like."""

    def __init__(self) -> None:
        self.left = VALIDATION_NODES

    def spend(self) -> bool:
        self.left -= 1
        return self.left >= 0


def validate(value: object, schema: dict[str, object]) -> list[str]:
    """Problems with ``value`` under the supported subset of ``schema``. Empty means accepted.

    Unsupported keywords (pattern, format, remote references, conditionals) are not evaluated:
    the server validates its own input again, and this layer must stay cheap and total.
    """
    problems: list[str] = []
    _check(value, schema, schema, "arguments", 0, _Budget(), problems)
    return problems[:5]


def _resolve(schema: dict[str, object], root: dict[str, object]) -> dict[str, object] | None:
    """Follow a same-document reference. Anything else is left unevaluated."""
    reference = schema.get("$ref")
    if not isinstance(reference, str):
        return schema
    if reference == "#":
        return root
    if not reference.startswith("#/"):
        return None
    node: object = root
    for part in reference[2:].split("/"):
        node = _mapping(node).get(part.replace("~1", "/").replace("~0", "~"))
    return node if isinstance(node, dict) else None


def _matches(value: object, kind: object) -> bool:
    kinds = kind if isinstance(kind, list) else [kind]
    for name in kinds:
        accepted = _TYPES.get(str(name))
        if accepted is None:
            return True
        if isinstance(value, bool) and name != "boolean":
            continue
        if isinstance(value, accepted):
            return True
    return False


def _check(
    value: object,
    schema: object,
    root: dict[str, object],
    where: str,
    depth: int,
    budget: _Budget,
    problems: list[str],
) -> None:
    if not isinstance(schema, dict) or len(problems) >= 5:
        return
    if depth > VALIDATION_DEPTH or not budget.spend():
        problems.append(f"{where}: too deeply nested to validate")
        return
    resolved = _resolve(schema, root)
    if resolved is None:
        return
    if resolved is not schema:
        _check(value, resolved, root, where, depth + 1, budget, problems)
        return
    if "type" in schema and not _matches(value, schema["type"]):
        problems.append(f"{where}: expected {schema['type']}")
        return
    if isinstance(schema.get("enum"), list) and value not in schema["enum"]:
        problems.append(f"{where}: not one of the allowed values")
    if "const" in schema and value != schema["const"]:
        problems.append(f"{where}: not the required value")
    _check_composition(value, schema, root, where, depth, budget, problems)
    if isinstance(value, dict):
        _check_object(value, schema, root, where, depth, budget, problems)
    elif isinstance(value, list):
        _check_bounds(len(value), schema, "minItems", "maxItems", where, "items", problems)
        for index, item in enumerate(value):
            _check(
                item, schema.get("items"), root, f"{where}[{index}]", depth + 1, budget, problems
            )
    elif isinstance(value, str):
        _check_bounds(len(value), schema, "minLength", "maxLength", where, "characters", problems)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        _check_number(value, schema, where, problems)


def _check_composition(
    value: object,
    schema: dict[str, object],
    root: dict[str, object],
    where: str,
    depth: int,
    budget: _Budget,
    problems: list[str],
) -> None:
    every = schema.get("allOf")
    for branch in every if isinstance(every, list) else []:
        _check(value, branch, root, where, depth + 1, budget, problems)
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if not isinstance(branches, list) or not branches:
            continue
        accepted = 0
        for branch in branches:
            trial: list[str] = []
            _check(value, branch, root, where, depth + 1, budget, trial)
            accepted += not trial
        if accepted == 0 or (keyword == "oneOf" and accepted > 1):
            problems.append(f"{where}: does not match {keyword}")


def _check_object(
    value: dict[str, object],
    schema: dict[str, object],
    root: dict[str, object],
    where: str,
    depth: int,
    budget: _Budget,
    problems: list[str],
) -> None:
    properties = _mapping(schema.get("properties"))
    required = schema.get("required")
    for name in required if isinstance(required, list) else []:
        if isinstance(name, str) and name not in value:
            problems.append(f"{where}: '{plain(name, 64)}' is required")
    extra = schema.get("additionalProperties")
    for name, item in value.items():
        if name in properties:
            _check(item, properties[name], root, f"{where}.{name}", depth + 1, budget, problems)
        elif extra is False:
            problems.append(f"{where}: '{plain(name, 64)}' is not a parameter of this tool")
        elif isinstance(extra, dict):
            _check(item, extra, root, f"{where}.{plain(name, 64)}", depth + 1, budget, problems)


def _check_bounds(
    size: int,
    schema: dict[str, object],
    low: str,
    high: str,
    where: str,
    unit: str,
    problems: list[str],
) -> None:
    minimum, maximum = schema.get(low), schema.get(high)
    if isinstance(minimum, int) and size < minimum:
        problems.append(f"{where}: fewer than {minimum} {unit}")
    if isinstance(maximum, int) and size > maximum:
        problems.append(f"{where}: more than {maximum} {unit}")


def _check_number(value: float, schema: dict[str, object], where: str, problems: list[str]) -> None:
    def bound(key: str) -> float | None:
        found = schema.get(key)
        return found if isinstance(found, int | float) and not isinstance(found, bool) else None

    low, high = bound("minimum"), bound("maximum")
    above, below = bound("exclusiveMinimum"), bound("exclusiveMaximum")
    if (low is not None and value < low) or (above is not None and value <= above):
        problems.append(f"{where}: below the allowed minimum")
    if (high is not None and value > high) or (below is not None and value >= below):
        problems.append(f"{where}: above the allowed maximum")


def has_decimals(value: object) -> bool:
    """Authorization hashes are defined over integers only (``suar.canonical``)."""
    if isinstance(value, float):
        return True
    if isinstance(value, dict):
        return any(has_decimals(item) for item in value.values())
    if isinstance(value, list | tuple):
        return any(has_decimals(item) for item in value)
    return False
