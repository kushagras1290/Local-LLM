"""SUAR's own test runs (B33). What an agent says about its work is never an input here.

Each run exports one recorded commit to a throwaway directory and executes the check commands
there: no network, no writes outside that directory, and the same narrow view of the disk the
agent had, because the output of these runs is what gets sent back to it.

A check passes only on evidence. For pytest that is the runner's own report: every test known
from the baseline must still be there and none may have turned into a skip. For any other command
only the exit status is available, and the result says so.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final
from xml.parsers import expat

from suar.adapters.process import run_process
from suar.adapters.shell import minimal_environment, trusted_directories
from suar.coding.confine import Confinement, confine, toolchain_of
from suar.coding.worktree import Worktree
from suar.config import Config
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.redaction import redact
from suar.storage.artifacts import ArtifactStore

MAX_REPORT_BYTES: Final = 16 * 1024 * 1024
MAX_TESTS: Final = 50_000
EXCERPT_CHARS: Final = 3000
LISTED: Final = 25
BROKEN: Final = frozenset({"failed", "error"})


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    argv: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CheckRun:
    name: str
    command: tuple[str, ...]
    # PASS, FAIL, TIMEOUT, ERROR (could not be run or reported nothing), CANCELLED, NOT_RUN.
    result: str
    exit_code: int | None = None
    duration_ms: int = 0
    log: str | None = None
    # Per-test outcomes when the runner reports them; None when only the exit status is known.
    tests: dict[str, str] | None = None
    excerpt: str = ""
    note: str = ""
    flaky: bool = False

    def counts(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for outcome in (self.tests or {}).values():
            totals[outcome] = totals.get(outcome, 0) + 1
        return totals

    def public(self, *, excerpt: bool = True) -> dict[str, object]:
        """The durable record (C08). Test ids are kept; they are needed to compare runs."""
        entry: dict[str, object] = {
            "name": self.name,
            "command": list(self.command),
            "result": self.result,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "log_artifact": self.log,
            "evidence": "per-test report" if self.tests is not None else "exit status only",
        }
        if self.tests is not None:
            entry["tests"] = self.counts()
        if self.note:
            entry["note"] = self.note
        if self.flaky:
            entry["flaky"] = True
        if excerpt and self.excerpt and self.result != "PASS":
            entry["excerpt"] = self.excerpt
        return entry

    def stored(self) -> dict[str, object]:
        return {**self.public(), "test_outcomes": self.tests, "excerpt": self.excerpt}

    @classmethod
    def load(cls, raw: dict[str, object]) -> CheckRun:
        command = raw["command"]
        outcomes = raw.get("test_outcomes")
        code = raw.get("exit_code")
        assert isinstance(command, list)  # noqa: S101 - written by ``stored``
        return cls(
            name=str(raw["name"]),
            command=tuple(str(item) for item in command),
            result=str(raw["result"]),
            exit_code=code if isinstance(code, int) else None,
            duration_ms=int(str(raw.get("duration_ms", 0))),
            log=str(raw["log_artifact"]) if raw.get("log_artifact") else None,
            tests={str(k): str(v) for k, v in outcomes.items()}
            if isinstance(outcomes, dict)
            else None,
            excerpt=str(raw.get("excerpt", "")),
            note=str(raw.get("note", "")),
            flaky=bool(raw.get("flaky", False)),
        )


def is_pytest(argv: tuple[str, ...]) -> bool:
    name = Path(argv[0]).name
    if name in ("pytest", "py.test"):
        return True
    return name.startswith("python") and "-m" in argv[1:3] and "pytest" in argv[2:4]


class _ReportTooStrange(ToolFailure):
    """The runner's report declares entities or is larger than any real report."""


def parse_junit(data: bytes) -> dict[str, str]:
    """Outcome per test id from a JUnit XML report. The file comes from inside the sandbox."""
    outcomes: dict[str, str] = {}
    current: list[str] = []

    def start(tag: str, attributes: dict[str, str]) -> None:
        if tag == "testcase":
            if len(outcomes) >= MAX_TESTS:
                raise _ReportTooStrange("the test report lists too many tests")
            owner, name = attributes.get("classname", ""), attributes.get("name", "")
            current[:] = [f"{owner}::{name}" if owner else name]
            outcomes.setdefault(current[0], "passed")
        elif current and tag in ("failure", "error", "skipped"):
            worse = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
            if outcomes[current[0]] in ("passed", "skipped"):
                outcomes[current[0]] = worse

    def end(tag: str) -> None:
        if tag == "testcase":
            current.clear()

    def refuse(*_: object) -> None:
        # Entity declarations are how a small document expands into a huge one.
        raise _ReportTooStrange("the test report declares entities")

    parser = expat.ParserCreate()
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.EntityDeclHandler = refuse
    parser.StartDoctypeDeclHandler = refuse
    parser.Parse(data, True)
    return outcomes


@dataclass(frozen=True, slots=True)
class Comparison:
    """Baseline against candidate, per check: what the change did and did not do."""

    accepted: bool
    checks: list[dict[str, object]] = field(default_factory=list)

    def failing(self) -> list[dict[str, object]]:
        return [check for check in self.checks if not check["accepted"]]


def _short(items: list[str]) -> list[str]:
    return (
        items if len(items) <= LISTED else [*items[:LISTED], f"... and {len(items) - LISTED} more"]
    )


def compare(baseline: list[CheckRun], after: list[CheckRun]) -> Comparison:
    before = {run.name: run for run in baseline}
    rows: list[dict[str, object]] = []
    for now in after:
        was = before.get(now.name)
        row: dict[str, object] = {
            "name": now.name,
            "baseline": was.result if was else "NOT_RUN",
            "result": now.result,
        }
        fixed: list[str] = []
        regressed: list[str] = []
        lingering: list[str] = []
        missing: list[str] = []
        skipped: list[str] = []
        if was is not None and was.tests is not None and now.tests is not None:
            for test, outcome in now.tests.items():
                earlier = was.tests.get(test)
                if outcome in BROKEN:
                    (lingering if earlier in BROKEN else regressed).append(test)
                elif outcome == "passed" and earlier in BROKEN:
                    fixed.append(test)
                elif outcome == "skipped" and earlier in ("passed", "failed"):
                    skipped.append(test)
            # A module that could not even be imported shows up as one "error" entry; when it is
            # repaired that entry is replaced by the real tests, so its absence is not a removal.
            missing = [t for t, o in was.tests.items() if o != "error" and t not in now.tests]
        elif was is not None:
            if now.result == "PASS" and was.result != "PASS":
                fixed.append(now.name)
            elif now.result != "PASS":
                (regressed if was.result == "PASS" else lingering).append(now.name)
        problems: list[str] = []
        if now.result != "PASS":
            problems.append(f"the check ended {now.result}")
        if missing:
            problems.append("tests that existed before the change no longer run")
        if skipped:
            problems.append("tests that ran before the change are now skipped")
        row |= {
            "fixed": _short(fixed),
            "regressed": _short(regressed),
            "pre_existing_failures": _short(lingering),
            "missing_tests": _short(missing),
            "newly_skipped": _short(skipped),
            "accepted": not problems,
            "problems": problems,
        }
        rows.append(row)
    return Comparison(bool(rows) and all(bool(row["accepted"]) for row in rows), rows)


def has_regression(comparison: Comparison, name: str) -> bool:
    row = next((item for item in comparison.checks if item["name"] == name), None)
    return bool(row and row["regressed"])


def _excerpt(stdout: bytes, stderr: bytes, home: Path) -> str:
    """The end of the output, where runners print their failures. Redacted before it is cut.

    This text is sent to the provider with a repair request, so local directory names, which
    carry the account name, are replaced.
    """
    text = redact(stdout.decode("utf-8", "replace"))
    errors = redact(stderr.decode("utf-8", "replace")).strip()
    if errors:
        text = f"{text}\n[stderr]\n{errors}"
    for path, name in ((home / "tree", "<repo>"), (home, "<qa>"), (Path.home().resolve(), "~")):
        text = text.replace(str(path), name)
    return text[-EXCERPT_CHARS:]


class Qa:
    def __init__(
        self,
        paths: AppPaths,
        config: Config,
        artifacts: ArtifactStore,
        *,
        timeout_s: int,
        read_paths: tuple[str, ...],
    ) -> None:
        self._paths = paths
        self._config = config
        self._artifacts = artifacts
        self._timeout = timeout_s
        self._read_paths = tuple(Path(item) for item in read_paths)

    @staticmethod
    def executable(name: str, tree: Path) -> Path | None:
        if "/" in name:
            candidate = tree / name
            return candidate if candidate.is_file() else None
        found = shutil.which(name, path=":".join(trusted_directories()))
        return Path(found) if found else None

    async def run(
        self,
        worktree: Worktree,
        commit: str,
        checks: list[Check],
        *,
        label: str,
        private: tuple[str, ...],
        task_id: str,
        action_id: str | None,
        cancel: asyncio.Event,
        deadline: float,
    ) -> list[CheckRun]:
        """Run every check against a fresh export of ``commit``. The export is then deleted."""
        home = worktree.home / "qa" / label
        shutil.rmtree(home, ignore_errors=True)
        tree = home / "tree"
        try:
            skipped = await asyncio.to_thread(worktree.export, commit, tree)
            for name in ("tmp", "out"):
                (home / name).mkdir(mode=0o700)
            results: list[CheckRun] = []
            for index, check in enumerate(checks):
                run = await self._one(
                    check, index, home, private, task_id, action_id, cancel, deadline
                )
                if skipped and run.result != "PASS":
                    note = f"{len(skipped)} links out of the repository were not exported"
                    run = replace(run, note=f"{run.note} {note}".strip())
                results.append(run)
            return results
        finally:
            shutil.rmtree(home, ignore_errors=True)

    async def _one(
        self,
        check: Check,
        index: int,
        home: Path,
        private: tuple[str, ...],
        task_id: str,
        action_id: str | None,
        cancel: asyncio.Event,
        deadline: float,
    ) -> CheckRun:
        tree = home / "tree"
        remaining = deadline - time.monotonic()
        if cancel.is_set() or remaining <= 0:
            reason = "CANCELLED" if cancel.is_set() else "NOT_RUN"
            return CheckRun(check.name, check.argv, reason, note="no time was left for this check")
        executable = self.executable(check.argv[0], tree)
        if executable is None:
            return CheckRun(
                check.name, check.argv, "ERROR", note=f"executable not found: {check.argv[0]}"
            )
        argv = [str(executable), *check.argv[1:]]
        report = home / "out" / f"report-{index}.xml"
        if is_pytest(check.argv):
            argv += [f"--junitxml={report}", "-o", "junit_family=xunit2", "-p", "no:cacheprovider"]
        spec = Confinement(
            paths=self._paths,
            scratch=home,
            readable=(*toolchain_of(executable, private), *self._read_paths),
            private=private,
            protect_git=False,
        )
        environment = minimal_environment(home / "tmp") | {
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
        }
        receipt = await run_process(
            confine(spec, argv),
            cwd=tree,
            env=environment,
            timeout_s=min(self._timeout, remaining),
            grace_s=self._config.execution.cancel_grace_seconds,
            output_cap=self._config.execution.log_cap_bytes // 2,
            cancel=cancel,
        )
        log = self._artifacts.put(
            redact(
                f"$ {' '.join(check.argv)}\n== exit {receipt.exit_code} ==\n== stdout ==\n"
                + receipt.stdout.decode("utf-8", "replace")
                + "\n== stderr ==\n"
                + receipt.stderr.decode("utf-8", "replace")
            ).encode(),
            mime="text/plain",
            task_id=task_id,
            action_id=action_id,
            purpose=f"qa:{home.name}:{check.name}:{time.time_ns()}",
        )
        result = (
            "CANCELLED"
            if receipt.cancelled
            else "TIMEOUT"
            if receipt.timed_out
            else "PASS"
            if receipt.exit_code == 0
            else "FAIL"
        )
        tests: dict[str, str] | None = None
        note = ""
        if is_pytest(check.argv):
            tests, note = self._report(report)
            if result == "PASS" and not tests:
                # Exit status 0 without a report of what ran proves nothing.
                result, note = "ERROR", note or "the runner exited 0 but reported no test"
        return CheckRun(
            check.name,
            check.argv,
            result,
            receipt.exit_code,
            receipt.duration_ms,
            log,
            tests,
            _excerpt(receipt.stdout, receipt.stderr, home),
            note,
        )

    @staticmethod
    def _report(path: Path) -> tuple[dict[str, str] | None, str]:
        try:
            if path.is_symlink() or not path.is_file():
                return None, "the runner wrote no report"
            if path.stat().st_size > MAX_REPORT_BYTES:
                return None, "the runner's report is too large to read"
            return parse_junit(path.read_bytes()), ""
        except expat.ExpatError, ToolFailure, OSError:
            return None, "the runner's report could not be read"
