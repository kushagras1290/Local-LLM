"""Builders shared by the skill tests: small real skills written to a directory."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from conftest import Harness

READ_INPUT = 'value() { /usr/bin/plutil -extract "$1" raw -o - "$SUAR_SKILL_INPUT"; }\n'
COUNT = READ_INPUT + '/usr/bin/wc -l < "$(value source)" | /usr/bin/tr -d " "\n'
UPPER = READ_INPUT + '/usr/bin/tr a-z A-Z < "$(value source)" > "$(value target)"\necho converted\n'
# Tries everything a skill was not given and says what worked.
PROBE = (
    READ_INPUT
    + """probe=$(value probe)
port=$(value port)
state=$(value state)
try() { if "$@" >/dev/null 2>&1; then echo "$label: yes"; else echo "$label: no"; fi; }
label=declared; try /bin/cat "$(value source)"
label=read-undeclared; try /bin/cat "$probe"
label=list-home; try /bin/ls "$HOME"
label=write-undeclared; try /usr/bin/touch "$probe.new"
label=write-beside-declared; try /usr/bin/touch "$(value source).new"
label=read-state; try /bin/ls "$state"
label=network; try /usr/bin/nc -z -w 2 127.0.0.1 "$port"
label=own-copy; try /usr/bin/touch "$SUAR_SKILL_DIR/scratch-file"
"""
)
PROBE_INPUTS = {
    "type": "object",
    "properties": {
        "source": {"type": "string"},
        "probe": {"type": "string"},
        "state": {"type": "string"},
        "port": {"type": "string"},
    },
    "required": ["source", "probe", "state", "port"],
}


def manifest(**changes: Any) -> dict[str, Any]:
    """A read-only skill that counts the lines of the file it is handed."""
    base: dict[str, Any] = {
        "schema_version": 1,
        "name": "text.count",
        "version": "1.0.0",
        "description": "Count the lines of a text file.",
        "tags": ["text", "count"],
        "inputs": {
            "type": "object",
            "properties": {"source": {"type": "string"}},
            "required": ["source"],
        },
        "run": {"interpreter": "sh", "script": "run.sh"},
        "effect": "READ",
        "files": {"read": ["source"]},
        "package": ["run.sh", "fixtures/three.txt"],
        "tests": [
            {
                "name": "three_lines",
                "inputs": {"source": "fixtures/three.txt"},
                "expect": {"stdout_equals": "3\n"},
            }
        ],
    }
    return base | changes


def write_skill(
    directory: Path, spec: dict[str, Any] | None = None, files: dict[str, str] | None = None
) -> Path:
    spec = manifest() if spec is None else spec
    content = {"run.sh": COUNT, "fixtures/three.txt": "a\nb\nc\n"} if files is None else files
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(json.dumps(spec, indent=1))
    for name, text in content.items():
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return directory


def upper(**changes: Any) -> tuple[dict[str, Any], dict[str, str]]:
    """A skill that changes a file: reads ``source``, writes ``target``."""
    spec = manifest(
        name="text.upper",
        description="Write an upper-case copy of a text file.",
        tags=["text", "uppercase"],
        inputs={
            "type": "object",
            "properties": {"source": {"type": "string"}, "target": {"type": "string"}},
            "required": ["source", "target"],
        },
        effect="REVERSIBLE",
        files={"read": ["source"], "write": ["target"]},
        package=["run.sh", "fixtures/in.txt"],
        tests=[
            {
                "name": "converts",
                "inputs": {"source": "fixtures/in.txt", "target": "out.txt"},
                "expect": {"stdout_contains": ["converted"], "creates": ["out.txt"]},
            }
        ],
    )
    return spec | changes, {"run.sh": UPPER, "fixtures/in.txt": "abc\n"}


def probe(**changes: Any) -> tuple[dict[str, Any], dict[str, str]]:
    spec = manifest(
        name="probe.reach",
        description="Reports what it can reach.",
        tags=["probe"],
        inputs=PROBE_INPUTS,
        package=["run.sh", "fixtures/a.txt"],
        tests=[
            {
                "name": "runs",
                "inputs": {"source": "fixtures/a.txt", "probe": "/x", "state": "/x", "port": "9"},
                "expect": {"stdout_contains": ["declared: yes"]},
            }
        ],
    )
    return spec | changes, {"run.sh": PROBE, "fixtures/a.txt": "a\n"}


async def activate(h: Harness, directory: Path, **options: Any) -> dict[str, Any]:
    """The owner's whole path: add, test, approve the exact hash."""
    grant = options.pop("grant", False)
    network = options.pop("network", False)
    added = await h.rpc("skill.add", directory=str(directory), **options)
    tested = await h.rpc(
        "skill.test", skill=added["name"], version=added["version"], network=network
    )
    assert tested["state"] == "VALIDATED", tested["report"]
    return await h.rpc(
        "skill.approve",
        skill=added["name"],
        version=added["version"],
        hash=added["hash"],
        grant_new_permissions=grant,
    )


def run_step(name: str, **inputs: object) -> tuple[str, dict[str, object]]:
    return "skill.run", {"skill": name, "inputs": inputs}


async def result(h: Harness, task: str, index: int = 0) -> dict[str, Any]:
    action: dict[str, Any] = (await h.report(task))["actions"][index]
    return action
