"""Generated capability builder (B31): a small typed wrapper, written as files and tested.

The draft is a folder in the project: the wrapper source, a fixed entry point, the input and
output contract, the test cases, a manifest in the C07 skill format and a scorecard. Its tests run
in the sandbox, read-only and offline, never inside the supervisor. Passing tests move the draft
to QUARANTINED and no further: SUAR does not activate generated code. The folder is what the
skill registry stages.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, ClassVar, Final, Literal

from pydantic import Field

from suar.canonical import canonical_hash
from suar.deps import harness
from suar.deps.model import DepsFailure
from suar.deps.probe import executable_identity, file_sha256, read_regular, resolve_project
from suar.deps.runner import Host
from suar.deps.service import Deps
from suar.policy.commands import is_sensitive, is_within
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult, scratch_directory

TOOLS_DIRECTORY: Final = "tools"
VERSION: Final = "1.0.0"
MAX_SOURCE_BYTES: Final = 64 * 1024
MAX_JSON_BYTES: Final = 16 * 1024
TEST_SECONDS: Final = 20.0
ERROR_TAIL: Final = 300
INPUT_FILES: Final = ("wrapper.py", "run.py", "contract.json", "tests.json")
LOCKFILES: Final = ("uv.lock", "pylock.toml")
INTERFACE: Final = (
    "python -I run.py REQUEST.json; one JSON document on stdout; a non-zero exit with one JSON"
    " error object on stderr"
)
NOT_ACTIVE: Final = (
    "This wrapper is not active and no task can call it as a tool. The owner reviews the folder"
    " and stages it with the skill registry, or runs it by hand."
)


class TestCase(Arguments):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_\-]{0,39}$")]
    request: dict[str, object]
    expect: Literal["ok", "error"]
    # When given for an "ok" case, the output must equal it exactly.
    output: dict[str, object] | None = None


class WrapperArguments(Arguments):
    project: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^/[^\x00]*$")]
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{1,39}$")]
    description: Annotated[str, Field(min_length=1, max_length=300)]
    # Why no existing tool was enough (B31 asks for this to be recorded).
    reason: Annotated[str, Field(min_length=1, max_length=300)]
    source: Annotated[str, Field(min_length=1, max_length=MAX_SOURCE_BYTES)]
    input_schema: dict[str, object]
    output_schema: dict[str, object]
    tests: Annotated[tuple[TestCase, ...], Field(min_length=2, max_length=20)]


@dataclass(frozen=True, slots=True)
class Draft:
    folder: Path
    interpreter: Path
    files: dict[str, bytes]
    cases: tuple[TestCase, ...]

    def digests(self) -> dict[str, str]:
        return {name: hashlib.sha256(data).hexdigest() for name, data in self.files.items()}


def _encode(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def _interpreter(project: Path, deps: Deps) -> Path:
    """The project's own environment when it has one, so the wrapper sees what was installed."""
    local = project / ".venv/bin/python"
    if local.exists():
        return local
    found = deps.toolchains(project).get("python3")
    if found is None:
        raise DepsFailure("no Python to run the wrapper with", reason="MISSING_CAPABILITY")
    return found


def _validate(args: WrapperArguments) -> None:
    for label, schema in (
        ("input_schema", args.input_schema),
        ("output_schema", args.output_schema),
    ):
        if problem := harness.schema_problem(schema):
            raise DepsFailure(f"{label}: {problem}", reason="BAD_SCHEMA")
        if schema.get("type") != "object":
            raise DepsFailure(f"{label}: the top level must be an object", reason="BAD_SCHEMA")
        if len(json.dumps(schema)) > MAX_JSON_BYTES:
            raise DepsFailure(f"{label} is too large", reason="TOO_LARGE")
    names = [case.name for case in args.tests]
    if len(set(names)) != len(names):
        raise DepsFailure("test names must be unique", reason="BAD_TESTS")
    kinds = {case.expect for case in args.tests}
    if kinds != {"ok", "error"}:
        # A wrapper that was never shown bad input has not been tested (B31).
        raise DepsFailure(
            "give at least one test that must succeed and one that must fail", reason="BAD_TESTS"
        )
    if any(len(json.dumps(case.request)) > MAX_JSON_BYTES for case in args.tests):
        raise DepsFailure("a test request is too large", reason="TOO_LARGE")
    if "def run(" not in args.source:
        raise DepsFailure("source must define run(request)", reason="BAD_SOURCE")


def draft(args: WrapperArguments, deps: Deps) -> Draft:
    """Everything that would be written, computed without touching the disk."""
    _validate(args)
    project = resolve_project(args.project)
    parent = project / TOOLS_DIRECTORY
    folder = parent / args.name
    if parent.is_symlink() or folder.is_symlink() or is_sensitive(folder):
        raise DepsFailure("the tools folder is a link", reason="OUTSIDE_SCOPE")
    files = {
        "wrapper.py": args.source.encode(),
        "run.py": Path(harness.__file__).read_bytes(),
        "contract.json": _encode({"input": args.input_schema, "output": args.output_schema}),
        "tests.json": _encode([case.model_dump(mode="json") for case in args.tests]),
    }
    return Draft(folder, _interpreter(project, deps), files, args.tests)


def _write(path: Path, data: bytes) -> None:
    """Put a new file under this name. A link left there is replaced, never written through."""
    temporary = path.with_name(f".{path.name}.part")
    try:
        temporary.unlink(missing_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    except OSError as error:
        raise DepsFailure(f"cannot write {path.name}: {error.strerror}") from error


def _readable(made: Draft) -> tuple[str, ...]:
    """All that generated code may read of the owner's files: itself and what runs it."""
    home = Path.home().resolve()
    real = made.interpreter.resolve()
    paths = [made.folder, made.folder.parent.parent / ".venv", made.interpreter, real]
    prefix = real.parent.parent
    if prefix != home and prefix not in home.parents:
        paths.append(prefix)
    return tuple(str(item) for item in paths)


def _conflict(made: Draft) -> bool:
    """True when the folder already holds a different wrapper; SUAR never overwrites one."""
    if not made.folder.exists():
        return False
    return any(read_regular(made.folder / name) != data for name, data in made.files.items())


class DepsWrapper(Tool[WrapperArguments]):
    name = "deps.wrapper"
    description = (
        "Write a small Python wrapper around an installed library as files in the project's"
        " tools folder, with a typed JSON contract, and run its tests in the sandbox. source"
        " defines run(request) returning a dict. Give at least one test that must succeed and"
        " one that must fail. The result is a quarantined draft: it is never activated here."
    )
    tags = ("developer", "dependencies", "generate")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    timeout_ms = 300_000
    example: ClassVar[dict[str, object]] = {
        "project": "/authorized/root/app",
        "name": "word_count",
        "description": "Count the words in a text",
        "reason": "no built-in tool counts words",
        "source": "def run(request):\n    return {'words': len(request['text'].split())}\n",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"words": {"type": "integer"}},
            "required": ["words"],
        },
        "tests": [
            {"name": "two", "request": {"text": "a b"}, "expect": "ok", "output": {"words": 2}},
            {"name": "wrong-type", "request": {"text": 5}, "expect": "error"},
        ],
    }
    arguments = WrapperArguments

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    def prepare(self, args: WrapperArguments, context: ToolContext) -> Prepared:
        made = draft(args, self._deps)
        if _conflict(made):
            raise DepsFailure(
                f"tools/{args.name} already holds a different wrapper; choose another name",
                reason="ALREADY_EXISTS",
            )
        outside = () if is_within(made.folder, context.scope.roots) else (str(made.folder),)
        return Prepared(
            facts=Facts(
                self.name,
                "REVERSIBLE",
                outside_roots=outside,
                identity={
                    "folder": str(made.folder),
                    "files": made.digests(),
                    "interpreter": executable_identity(made.interpreter),
                },
            ),
            preview={
                "summary": "Write and test a generated wrapper (it stays quarantined)",
                "folder": str(made.folder),
                "description": args.description,
                "source": redact(args.source),
                "tests": [case.name for case in args.tests],
                "runs": "tests run in the sandbox: read-only, no network, and no view of your"
                " files beyond this folder and its Python environment",
                "effect": "REVERSIBLE",
                "reversible": True,
                "rollback": "delete the folder",
                "cost_minor": 0,
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: WrapperArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        made = draft(args, self._deps)
        if _conflict(made):
            raise DepsFailure("the folder changed while waiting to run", reason="ALREADY_EXISTS")
        made.folder.mkdir(parents=True, exist_ok=True)
        if not is_within(made.folder.resolve(), (str(resolve_project(args.project)),)):
            raise DepsFailure("the tools folder left the project", reason="OUTSIDE_SCOPE")
        for name, data in made.files.items():
            _write(made.folder / name, data)
        host = Host(context.config, context.paths, scratch_directory(context), context.cancel)
        try:
            cases = await self._evaluate(made, host)
        finally:
            shutil.rmtree(host.scratch, ignore_errors=True)
        passed = all(bool(case["passed"]) for case in cases)
        manifest = self._manifest(args, made, context, passed)
        manifest_bytes = _encode(manifest)
        _write(made.folder / "manifest.json", manifest_bytes)
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        scorecard: dict[str, object] = {
            "skill_id": manifest["skill_id"],
            "version": VERSION,
            "manifest_sha256": manifest_sha256,
            "passed": passed,
            "cases": cases,
            "sandbox": {"filesystem": "read-only", "network": False},
        }
        scorecard_bytes = _encode(scorecard)
        _write(made.folder / "scorecard.json", scorecard_bytes)
        artifact = context.artifacts.put(
            scorecard_bytes,
            mime="application/json",
            task_id=context.task_id,
            action_id=context.action_id,
            purpose=f"deps-scorecard:{context.action_id}",
        )
        observation: dict[str, object] = {
            "skill_id": manifest["skill_id"],
            "state": manifest["state"],
            "folder": str(made.folder),
            "manifest_sha256": manifest_sha256,
            "test_artifact": artifact,
            "passed": passed,
            "cases": cases,
            "activation": NOT_ACTIVE,
        }
        if passed:
            return ToolResult("SUCCEEDED", observation, (artifact,))
        observation["error"] = "tests failed; the draft is kept for repair and is not usable"
        return ToolResult("FAILED", observation, (artifact,), "TESTS_FAILED")

    def _manifest(
        self, args: WrapperArguments, made: Draft, context: ToolContext, passed: bool
    ) -> dict[str, object]:
        project = resolve_project(args.project)
        lock = next((name for name in LOCKFILES if (project / name).is_file()), None)
        digests = made.digests()
        return {
            "skill_id": f"local.{args.name}",
            "version": VERSION,
            # Tests are necessary for anything beyond a draft, and never sufficient for ACTIVE.
            "state": "QUARANTINED" if passed else "DRAFT",
            "description": args.description,
            "reason": args.reason,
            "entrypoint": [str(made.interpreter), "-I", str(made.folder / "run.py")],
            "interface": INTERFACE,
            "input_schema": args.input_schema,
            "output_schema": args.output_schema,
            "files": digests,
            "implementation_sha256": canonical_hash(digests),
            "dependency_lock": (
                {"file": lock, "sha256": file_sha256(project / lock)} if lock else None
            ),
            "permissions": {"filesystem": ["task_input"], "network": False},
            "effects": "READ",
            "platforms": ["darwin-arm64"],
            "tests": [case.name for case in args.tests],
            "provenance": {
                "task_id": context.task_id,
                "action_id": context.action_id,
                "source": "generated",
            },
        }

    async def _evaluate(self, made: Draft, host: Host) -> list[dict[str, object]]:
        """Each case is a separate process: the generated code never runs in the supervisor."""
        contract = json.loads(made.files["contract.json"])
        requests: list[tuple[str, str, bytes, dict[str, object] | None]] = [
            (case.name, case.expect, json.dumps(case.request).encode(), case.output)
            for case in made.cases
        ]
        # The contract itself: unreadable or mistyped input must be refused, not crash.
        requests.append(("builtin-not-json", "error", b"{not json", None))
        requests.append(("builtin-not-an-object", "error", b"[]", None))
        results: list[dict[str, object]] = []
        for index, (name, expect, body, wanted) in enumerate(requests):
            request = host.scratch / f"request-{index}.json"
            request.write_bytes(body)
            receipt = await self._deps.runner._spawn(
                (str(made.interpreter), "-I", str(made.folder / "run.py"), str(request)),
                cwd=made.folder,
                environment={
                    "PATH": "/usr/bin:/bin",
                    "HOME": str(Path.home()),
                    "TMPDIR": f"{host.scratch}/",
                    "LANG": "en_US.UTF-8",
                    "PYTHONDONTWRITEBYTECODE": "1",
                },
                host=host,
                confined=True,
                writable=(),
                proxy=None,
                timeout_s=TEST_SECONDS,
                readable=_readable(made),
            )
            problem = _judge(
                expect,
                receipt.exit_code,
                receipt.timed_out,
                receipt.stdout,
                receipt.stderr,
                contract,
                wanted,
            )
            row: dict[str, object] = {
                "name": name,
                "expect": expect,
                "passed": problem is None,
                "exit_code": receipt.exit_code,
                "duration_ms": receipt.duration_ms,
            }
            if problem is not None:
                row["problem"] = problem
                tail = receipt.stderr.decode("utf-8", "replace")[-ERROR_TAIL:]
                row["stderr"] = redact(tail)
            results.append(row)
        return results


def _judge(
    expect: str,
    exit_code: int | None,
    timed_out: bool,
    stdout: bytes,
    stderr: bytes,
    contract: dict[str, dict[str, object]],
    wanted: dict[str, object] | None,
) -> str | None:
    """Why a case did not behave as its contract says, or None."""
    if timed_out:
        return "timed out"
    if expect == "error":
        if exit_code in (0, None):
            return "accepted input that had to be refused"
        try:
            report = json.loads(stderr.decode("utf-8").strip().splitlines()[-1])
        except ValueError, IndexError:
            return "failed without a JSON error on stderr"
        return None if isinstance(report, dict) and "error" in report else "error has no kind"
    if exit_code != 0:
        return f"exited with {exit_code}"
    try:
        result = json.loads(stdout.decode("utf-8"))
    except ValueError:
        return "stdout is not one JSON document"
    if problem := harness.check(result, contract["output"]):
        return f"output breaks the contract: {problem}"
    if wanted is not None and result != wanted:
        return "output differs from the expected output"
    return None
