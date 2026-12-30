"""Runs a skill's script as a confined child process, for a task or for the owner's tests (B14).

The stored package is never executed in place: a private copy of the verified bytes is written
to scratch space, and the sandbox lets the process touch that copy, the paths it was handed, and
nothing else of the owner's.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.adapters.process import ProcessReceipt, run_process
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.adapters.shell import INTERPRETERS, minimal_environment, resolve_executable
from suar.config import Config
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.redaction import redact
from suar.skills.manifest import Case
from suar.skills.package import Package, materialize
from suar.storage.tasks import new_id

ENTRY_DIRECTORY: Final = "skill"
INPUT_FILE: Final = "input.json"
TEST_PREVIEW_CHARS: Final = 2000


@dataclass(frozen=True, slots=True)
class Access:
    """What one run may reach beyond its own copy. Empty means nothing."""

    readable: tuple[str, ...] = ()
    writable: tuple[str, ...] = ()
    network: bool = False


@dataclass(frozen=True, slots=True)
class Outcome:
    receipt: ProcessReceipt
    # Stopped because the owner revoked the skill, not because the task was cancelled.
    revoked: bool


class Runner:
    def __init__(self, config: Config, paths: AppPaths) -> None:
        self._config = config
        self._paths = paths
        self._live: dict[str, tuple[str, str, asyncio.Event]] = {}

    def interpreter(self, package: Package) -> Path:
        return resolve_executable(INTERPRETERS[package.manifest.run.interpreter], Path("/"))

    def stop(self, skill: str, version: str) -> int:
        """End every running process of a revoked version (RB08)."""
        stopped = 0
        for name, running, revoked in self._live.values():
            if (name, running) == (skill, version):
                revoked.set()
                stopped += 1
        return stopped

    async def run(
        self,
        package: Package,
        inputs: Mapping[str, object],
        access: Access,
        *,
        scratch: Path,
        timeout_s: float,
        cancel: asyncio.Event,
    ) -> Outcome:
        """``scratch`` is a resolved, private, empty directory that the caller removes."""
        entry = package.manifest.run
        home = scratch / ENTRY_DIRECTORY
        request = scratch / INPUT_FILE
        try:
            materialize(package, home)
            request.write_text(json.dumps(inputs, ensure_ascii=False), encoding="utf-8")
        except OSError as error:
            # Nothing has been started yet, so this is a plain failure and not an unknown effect.
            raise ToolFailure(
                f"could not lay out the skill's private copy ({error.strerror})",
                reason="SKILL_START_FAILED",
            ) from error
        plan = SandboxPlan(
            state_root=self._paths.root.resolve(),
            socket=self._paths.socket.parent.resolve() / self._paths.socket.name,
            scratch=scratch,
            confined=True,
            writable_roots=access.writable,
            network=access.network,
            tool_caches=False,
            readable=access.readable,
        )
        environment = minimal_environment(scratch) | {
            "SUAR_SKILL_INPUT": str(request),
            "SUAR_SKILL_DIR": str(home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        argv = [str(self.interpreter(package)), str(home / entry.script), *entry.args]
        revoked, stop = asyncio.Event(), asyncio.Event()

        async def relay(source: asyncio.Event) -> None:
            await source.wait()
            stop.set()

        relays = [asyncio.create_task(relay(cancel)), asyncio.create_task(relay(revoked))]
        key = new_id("run")
        self._live[key] = (package.manifest.name, package.manifest.version, revoked)
        try:
            receipt = await run_process(
                wrap(plan, argv),
                cwd=home,
                env=environment,
                timeout_s=timeout_s,
                grace_s=self._config.execution.cancel_grace_seconds,
                output_cap=self._config.execution.log_cap_bytes // 2,
                cancel=stop,
            )
        finally:
            self._live.pop(key, None)
            for task in relays:
                task.cancel()
            await asyncio.gather(*relays, return_exceptions=True)
        return Outcome(receipt, revoked.is_set())

    # -- the owner's validation run ----------------------------------------------------------

    async def test(
        self, package: Package, *, network: bool, per_test_s: float, budget_s: float
    ) -> dict[str, object]:
        """Run the skill's own fixtures. Each gets a fresh copy and can reach nothing else."""
        deadline = time.monotonic() + budget_s
        results = [
            await self._case(package, case, network, per_test_s, deadline)
            for case in package.manifest.tests
        ]
        return {
            "skill": package.manifest.name,
            "version": package.manifest.version,
            "hash": package.hash,
            "passed": all(result["passed"] for result in results),
            "network": network,
            "confinement": "seatbelt: private copy only, no owner files, no writes outside it",
            "interpreter": str(self.interpreter(package)),
            "platform": f"macOS {platform.mac_ver()[0]} {platform.machine()}",
            "tests": results,
        }

    async def _case(
        self, package: Package, case: Case, network: bool, per_test_s: float, deadline: float
    ) -> dict[str, object]:
        manifest = package.manifest
        left = deadline - time.monotonic()
        if left <= 0:
            return {"name": case.name, "passed": False, "failures": ["not run: out of test time"]}
        scratch = (self._paths.staging / new_id("skill-test")).resolve()
        scratch.mkdir(mode=0o700)
        home = scratch / ENTRY_DIRECTORY
        inputs = {
            name: str(home / str(value)) if name in manifest.path_inputs() else value
            for name, value in case.inputs.items()
        }
        try:
            outcome = await self.run(
                package,
                inputs,
                Access(network=network),
                scratch=scratch,
                timeout_s=min(per_test_s, manifest.timeout_ms / 1000, left),
                cancel=asyncio.Event(),
            )
            receipt = outcome.receipt
            failures = _failures(case, receipt, home)
            if outcome.revoked:
                failures.append("stopped: the skill was revoked")
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return {
            "name": case.name,
            "passed": not failures,
            "failures": failures,
            "exit_code": receipt.exit_code,
            "duration_ms": receipt.duration_ms,
            "stdout": _shown(receipt.stdout),
            "stderr": _shown(receipt.stderr),
        }


def _shown(data: bytes) -> str:
    return redact(data.decode("utf-8", "replace"))[:TEST_PREVIEW_CHARS]


def _failures(case: Case, receipt: ProcessReceipt, home: Path) -> list[str]:
    expect = case.expect
    stdout = receipt.stdout.decode("utf-8", "replace")
    found: list[str] = []
    if receipt.timed_out:
        found.append("timed out")
    elif receipt.exit_code != expect.exit_code:
        found.append(f"exit code {receipt.exit_code}, expected {expect.exit_code}")
    if receipt.unresolved_pids:
        found.append("left a process running")
    if expect.stdout_equals is not None and stdout != expect.stdout_equals:
        found.append("stdout differs from stdout_equals")
    found += [f"stdout lacks {text!r}" for text in expect.stdout_contains if text not in stdout]
    found += [
        f"did not create {path}" for path in expect.creates if not os.path.lexists(home / path)
    ]
    return found
