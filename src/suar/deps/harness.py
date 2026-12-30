"""Entry point of a generated wrapper. SUAR copies this file, unchanged, beside the wrapper.

    python -I run.py REQUEST.json

reads one JSON request, checks it against the input contract, calls ``wrapper.run(request)``,
checks the result against the output contract and writes one JSON document to stdout. Any
failure exits non-zero with one JSON object on stderr. Standard library only: it runs inside the
project's own environment, not inside SUAR, and that may be the Python 3.9 that macOS ships.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import sys
from pathlib import Path
from types import TracebackType
from typing import NoReturn

EXIT_FAILED = 1
EXIT_BAD_INPUT = 2
EXIT_BAD_OUTPUT = 3
MAX_MESSAGE = 500
KEYWORDS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "description",
    }
)
TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def schema_problem(schema: object, where: str = "$") -> str | None:
    """Why a schema is outside the supported subset, so no keyword is silently ignored."""
    if not isinstance(schema, dict):
        return f"{where}: a schema must be an object"
    unknown = sorted(set(schema) - KEYWORDS)
    if unknown:
        return f"{where}: unsupported keyword {unknown[0]!r}"
    declared = schema.get("type")
    names = declared if isinstance(declared, list) else [declared]
    if declared is None or any(name not in TYPES for name in names):
        return f"{where}: type must be one of {', '.join(TYPES)}"
    for key, child in (schema.get("properties") or {}).items():
        if problem := schema_problem(child, f"{where}.{key}"):
            return problem
    if "items" in schema:
        return schema_problem(schema["items"], f"{where}[]")
    return None


def _has_type(value: object, name: str) -> bool:
    if isinstance(value, bool) and name in ("integer", "number"):
        return False
    return isinstance(value, TYPES[name])


def _bounds(value: object, schema: dict[str, object], where: str) -> str | None:
    size = len(value) if isinstance(value, (str, list)) else None
    low = schema.get("minLength" if isinstance(value, str) else "minItems")
    high = schema.get("maxLength" if isinstance(value, str) else "maxItems")
    if size is not None and isinstance(low, int) and size < low:
        return f"{where}: shorter than {low}"
    if size is not None and isinstance(high, int) and size > high:
        return f"{where}: longer than {high}"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum, maximum = schema.get("minimum"), schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            return f"{where}: below {minimum}"
        if isinstance(maximum, (int, float)) and value > maximum:
            return f"{where}: above {maximum}"
    return None


def check(value: object, schema: dict[str, object], where: str = "$") -> str | None:
    """The first way ``value`` breaks ``schema``, or None."""
    declared = schema["type"]
    names = declared if isinstance(declared, list) else [declared]
    if not any(_has_type(value, str(name)) for name in names):
        return f"{where}: expected {' or '.join(map(str, names))}"
    options = schema.get("enum")
    if isinstance(options, list) and value not in options:
        return f"{where}: not one of the allowed values"
    if problem := _bounds(value, schema, where):
        return problem
    if isinstance(value, dict):
        properties = schema.get("properties")
        known: dict[str, dict[str, object]] = properties if isinstance(properties, dict) else {}
        required = schema.get("required")
        for key in required if isinstance(required, list) else []:
            if key not in value:
                return f"{where}: missing {key!r}"
        for key, item in value.items():
            if key in known:
                if problem := check(item, known[key], f"{where}.{key}"):
                    return problem
            elif schema.get("additionalProperties") is False:
                return f"{where}: unexpected {key!r}"
    items = schema.get("items")
    if isinstance(value, list) and isinstance(items, dict):
        for index, item in enumerate(value):
            if problem := check(item, items, f"{where}[{index}]"):
                return problem
    return None


def fail(kind: str, message: object, code: int) -> NoReturn:
    sys.stderr.write(json.dumps({"error": kind, "message": str(message)[:MAX_MESSAGE]}) + "\n")
    raise SystemExit(code)


def _crashed(kind: type[BaseException], error: BaseException, _: TracebackType | None) -> None:
    """Whatever the wrapper raises becomes the same one-line JSON error as every other failure."""
    report = {"error": "WRAPPER_FAILED", "message": f"{kind.__name__}: {error}"[:MAX_MESSAGE]}
    sys.stderr.write(json.dumps(report) + "\n")


def main(arguments: list[str]) -> None:
    here = Path(__file__).resolve().parent
    if len(arguments) != 1:
        fail("USAGE", "usage: run.py REQUEST.json", EXIT_BAD_INPUT)
    contract = json.loads((here / "contract.json").read_text(encoding="utf-8"))
    try:
        request = json.loads(Path(arguments[0]).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        fail("BAD_REQUEST", f"the request is not readable JSON: {error}", EXIT_BAD_INPUT)
    if problem := check(request, contract["input"]):
        fail("INVALID_INPUT", problem, EXIT_BAD_INPUT)
    sys.path.insert(0, str(here))
    sys.excepthook = _crashed
    # Anything the wrapper prints must not corrupt the single JSON document on stdout.
    with contextlib.redirect_stdout(sys.stderr):
        result = importlib.import_module("wrapper").run(request)
    if problem := check(result, contract["output"]):
        fail("INVALID_OUTPUT", problem, EXIT_BAD_OUTPUT)
    try:
        document = json.dumps(result, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as error:
        fail("INVALID_OUTPUT", f"the result is not JSON: {error}", EXIT_BAD_OUTPUT)
    sys.stdout.write(document + "\n")


if __name__ == "__main__":
    main(sys.argv[1:])
