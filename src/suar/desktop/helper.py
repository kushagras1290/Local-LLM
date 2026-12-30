"""Runs ``suar-desktop``: fixed arguments, a private request file, a deadline, bounded output.

The helper runs under the same Seatbelt profile as any confined child: no network, no writes
outside its scratch directory, SUAR's own state unreadable. It still reaches other applications,
which is the point; what it may do there is decided before it starts and checked again inside it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Final

from pydantic import ValidationError

from suar import features
from suar.adapters.process import run_process
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.desktop.errors import DesktopFailure, Interrupted, OutcomeUnknown
from suar.desktop.wire import Wire
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.storage.tasks import new_id

HELPER: Final = "desktop"
CONTRACT: Final = 1
FIXTURE_ENV: Final = "SUAR_DESKTOP_FIXTURE"
OUTPUT_CAP: Final = 4 * 1024 * 1024
PROBE_SECONDS: Final = 10.0
GRACE_SECONDS: Final = 1.0
READ_ONLY: Final = frozenset({"status", "apps", "locate", "tree", "ocr"})
EXIT_UNKNOWN: Final = 4


class Helper:
    def __init__(self, paths: AppPaths, *, fixture: Path | None = None) -> None:
        """``fixture`` replaces the real desktop with a recorded one. Tests only."""
        self._paths = paths
        self._fixture = fixture

    def path(self) -> Path:
        return features.helper(HELPER)

    def built(self) -> bool:
        try:
            self.path()
        except ToolFailure:
            return False
        return True

    # -- running -----------------------------------------------------------------------------

    def _environment(self, scratch: Path) -> dict[str, str]:
        """Nothing is inherited, so no variable of the supervisor's can redirect the helper."""
        environment = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path.home()),
            "TMPDIR": f"{scratch}/",
            "LANG": "en_US.UTF-8",
        }
        if self._fixture is not None:
            environment[FIXTURE_ENV] = str(self._fixture)
        return environment

    def _command(
        self,
        command: str,
        scratch: Path,
        request: dict[str, object] | None,
        argument: str | None = None,
    ) -> list[str]:
        argv = [str(self.path()), command]
        if argument is not None:
            argv.append(argument)
        if request is not None:
            file = scratch / f"request-{new_id('q')}.json"
            descriptor = os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(request, stream, ensure_ascii=False)
            argv += ["--request", str(file)]
        plan = SandboxPlan(
            state_root=self._paths.root.resolve(),
            socket=self._paths.socket.parent.resolve() / self._paths.socket.name,
            scratch=scratch,
            confined=True,
            # A fixture journals what the helper did; it sits beside the fixture file.
            writable_roots=(str(self._fixture.parent),) if self._fixture is not None else (),
        )
        return wrap(plan, argv)

    @contextlib.contextmanager
    def workspace(self, name: str) -> Iterator[Path]:
        """A private directory for one helper run, removed afterwards."""
        scratch = self._paths.staging / f"desktop-{name}"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            yield scratch.resolve()
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    async def call[W: Wire](
        self,
        command: str,
        request: dict[str, object] | None,
        reply: type[W],
        *,
        scratch: Path,
        cancel: asyncio.Event,
        timeout_s: float,
    ) -> W:
        receipt = await run_process(
            self._command(command, scratch, request),
            cwd=scratch,
            env=self._environment(scratch),
            timeout_s=timeout_s,
            grace_s=GRACE_SECONDS,
            output_cap=OUTPUT_CAP,
            cancel=cancel,
        )
        if receipt.cancelled or receipt.timed_out:
            raise Interrupted(
                "the desktop helper was stopped before it answered", cancelled=receipt.cancelled
            )
        complete = receipt.stdout_bytes == len(receipt.stdout)
        return self._parse(
            command, receipt.exit_code, receipt.stdout, receipt.stderr, reply, complete
        )

    def probe[W: Wire](
        self,
        command: str,
        reply: type[W],
        request: dict[str, object] | None = None,
        *,
        argument: str | None = None,
    ) -> W:
        """Blocking form for commands that only look: status, locate, and the owner's prompt."""
        with self.workspace(new_id("p")) as scratch:
            try:
                done = subprocess.run(  # noqa: S603 - fixed argument list, no shell
                    self._command(command, scratch, request, argument),
                    cwd=scratch,
                    env=self._environment(scratch),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=PROBE_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                raise DesktopFailure(
                    "the desktop helper did not answer in time", reason="TIMEOUT"
                ) from error
        return self._parse(command, done.returncode, done.stdout, done.stderr, reply, True)

    # -- reading the answer ------------------------------------------------------------------

    def _parse[W: Wire](
        self,
        command: str,
        exit_code: int | None,
        stdout: bytes,
        stderr: bytes,
        reply: type[W],
        complete: bool,
    ) -> W:
        if exit_code == 0 and complete:
            try:
                return reply.model_validate_json(stdout)
            except ValidationError as error:
                first = error.errors(include_input=False, include_url=False)[0]
                where = ".".join(str(part) for part in first["loc"])
                raise self._broken(command, f"unexpected answer at {where}") from error
        refusal = _refusal(stderr) if exit_code in (2, 3, EXIT_UNKNOWN) else None
        if refusal is None:
            raise self._broken(command, f"the desktop helper failed (exit {exit_code})")
        # "reason" is the error code's place in a failure; the helper's own goes beside it.
        details = {
            "detail" if key == "reason" else str(key): str(value)
            for key, value in refusal["details"].items()
        }
        message = str(refusal.get("message", "the desktop helper refused"))
        if refusal.get("performed") != "no" or exit_code == EXIT_UNKNOWN:
            raise OutcomeUnknown(message, reason=str(refusal.get("error")), **details)
        raise DesktopFailure(message, reason=str(refusal.get("error")), **details)

    @staticmethod
    def _broken(command: str, message: str) -> DesktopFailure | OutcomeUnknown:
        """A helper that died or babbled. Only a command that just looks is known to be harmless."""
        if command in READ_ONLY:
            return DesktopFailure(message, reason="HELPER_FAILED")
        return OutcomeUnknown(message, reason="HELPER_FAILED")


def _refusal(stderr: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(stderr)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("error"), str):
        return None
    if not isinstance(parsed.setdefault("details", {}), dict):
        return None
    return parsed
