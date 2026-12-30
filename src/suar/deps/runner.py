"""Runs a plan: resolve, review the lockfile, install, then prove the result works.

Every step is a fixed argument list in SUAR's sandbox. A project install can write only the
project (and the owner's cache), reaches the network only through the allowlist proxy, and is
verified with the network off. Nothing is retried: the first failure ends the run, the prior
manifest and lockfile are put back, and the receipt says how far it got.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from suar.adapters.process import ProcessReceipt, run_process
from suar.adapters.sandbox import SANDBOX_EXEC, SandboxPlan, wrap
from suar.adapters.shell import minimal_environment
from suar.canonical import canonical_hash
from suar.config import Config
from suar.deps import lockfiles
from suar.deps.classify import Assessment
from suar.deps.model import (
    SCRATCH,
    STATE_DIRECTORY,
    DepsFailure,
    Download,
    Need,
    Package,
    Phase,
    Plan,
    Step,
)
from suar.deps.probe import VERSION_PROBES, Toolchains, file_sha256, read_regular
from suar.deps.proxy import AllowlistProxy
from suar.deps.settings import Settings
from suar.deps.store import DepStore
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.policy.commands import is_within
from suar.redaction import redact
from suar.research.net import Egress, FetchReceipt, cancellable, fetch
from suar.tools.base import ToolContext, ToolResult, scratch_directory

PHASES: Final[tuple[Phase, ...]] = ("resolve", "install", "verify")
DIGEST_BYTES: Final = 4096
DIGEST_SECONDS: Final = 30.0
OUTPUT_TAIL: Final = 1200
FIRST_LINE: Final = 200
MAX_LISTED_PACKAGES: Final = 100
VERSION_CHARS: Final = 120
_SHA256 = re.compile(r"\b[0-9a-f]{64}\b")
Status = Literal["SUCCEEDED", "FAILED", "UNKNOWN", "CANCELLED"]


def extend_profile(command: list[str], *, port: int | None, caches: tuple[str, ...]) -> list[str]:
    """Add this feature's two exceptions to a profile built by the core's sandbox adapter.

    ``port``: the allowlist proxy, the only network destination. ``caches``: SUAR's own package
    cache folders, where package managers must be able to create ``.git`` marker files that the
    core profile refuses everywhere else. Later rules win in Seatbelt, so both go last.
    """
    index = 1
    while index + 1 < len(command) and command[index] == "-D":
        index += 2
    if command[0] != SANDBOX_EXEC or index + 1 >= len(command) or command[index] != "-p":
        raise DepsFailure("the sandbox command has an unexpected shape", reason="SANDBOX")
    rules, parameters = [], []
    for number, cache in enumerate(caches):
        parameters += ["-D", f"SUAR_DEPS_CACHE{number}={cache}"]
        rules.append(f'(allow file-write* (subpath (param "SUAR_DEPS_CACHE{number}")))')
    if port is not None:
        rules.append(f'(allow network-outbound (remote ip "localhost:{port}"))')
    profile = "\n".join([command[index + 1], *rules])
    return [*command[:index], *parameters, "-p", profile, *command[index + 2 :]]


@dataclass(frozen=True, slots=True)
class Host:
    """What a run needs from the supervisor, with or without a task around it."""

    config: Config
    paths: AppPaths
    scratch: Path
    cancel: asyncio.Event


@dataclass(slots=True)
class _Outcome:
    step: Step
    ok: bool
    exit_code: int | None = None
    duration_ms: int = 0
    error: str | None = None
    output: str = ""
    detail: dict[str, object] = field(default_factory=dict)

    def summary(self) -> dict[str, object]:
        row: dict[str, object] = {
            "step": self.step.id,
            "phase": self.step.phase,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            **self.detail,
        }
        if self.step.argv:
            row["command"] = shlex.join(self.step.argv)[:400]
        if self.error:
            row["error"] = self.error
        if not self.ok:
            row["output"] = self.output[-OUTPUT_TAIL:]
        elif self.step.phase == "verify":
            row["output"] = (
                self.output.strip().splitlines()[-1][:FIRST_LINE] if self.output.strip() else ""
            )
        return row


@dataclass(slots=True)
class _Snapshot:
    """The manifests and lockfile as they were, kept until verification passes (B30)."""

    files: dict[Path, tuple[bytes, int] | None]

    @classmethod
    def take(cls, project: Path, names: tuple[str, ...]) -> _Snapshot:
        files: dict[Path, tuple[bytes, int] | None] = {}
        for name in names:
            path = project / name
            data = read_regular(path)
            files[path] = None if data is None else (data, stat.S_IMODE(path.lstat().st_mode))
        return cls(files)

    def restore(self) -> None:
        for path, saved in self.files.items():
            if saved is None:
                # rename and unlink act on the name itself, never on a link's target.
                with contextlib.suppress(FileNotFoundError):
                    path.unlink()
                continue
            data, mode = saved
            temporary = path.with_name(f".{path.name}.suar-restore")
            descriptor = os.open(
                temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode
            )
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
            os.replace(temporary, path)


def _state_key(project: Path, plan: Plan) -> str:
    return canonical_hash(
        {
            "manifests": {name: file_sha256(project / name) for name in plan.manifests},
            "lockfile": file_sha256(project / plan.lockfile) if plan.lockfile else None,
        }
    )


def current_state_key(plan: Plan) -> str:
    return _state_key(Path(plan.project), plan)


def _keep(download: Download, body: bytes, project: Path) -> None:
    """Write a verified download inside the project, never through a link."""
    destination = Path(download.destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not is_within(destination.parent.resolve(), (str(project.resolve()),)):
        raise DepsFailure("the download target left the project", reason="OUTSIDE_SCOPE")
    temporary = destination.with_name(f".{destination.name}.part")
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        0o755 if download.executable else 0o644,
    )
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(body)
    os.replace(temporary, destination)


class Runner:
    def __init__(self, settings: Settings, store: DepStore) -> None:
        self._settings = settings
        self._store = store

    # -- processes ---------------------------------------------------------------------------

    def _environment(self, plan: Plan, host: Host, proxy: AllowlistProxy | None) -> dict[str, str]:
        environment = minimal_environment(host.scratch)
        for name, value in plan.environment:
            environment[name] = value.replace(SCRATCH, str(host.scratch))
        if proxy is not None:
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
                environment[name] = proxy.url
        return environment

    async def _spawn(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environment: dict[str, str],
        host: Host,
        confined: bool,
        writable: tuple[str, ...],
        proxy: AllowlistProxy | None,
        timeout_s: float,
        caches: tuple[str, ...] = (),
        readable: tuple[str, ...] | None = None,
    ) -> ProcessReceipt:
        sandbox = SandboxPlan(
            state_root=host.paths.root.resolve(),
            socket=host.paths.socket.parent.resolve() / host.paths.socket.name,
            scratch=host.scratch,
            confined=confined,
            writable_roots=writable if confined else (),
            network=False,
            tool_caches=True,  # only an approved install has anything writable here
            readable=readable,
        )
        command = extend_profile(
            wrap(sandbox, list(argv)),
            port=proxy.port if proxy is not None else None,
            caches=caches if confined else (),
        )
        return await run_process(
            command,
            cwd=cwd,
            env=environment,
            timeout_s=timeout_s,
            grace_s=host.config.execution.cancel_grace_seconds,
            output_cap=host.config.execution.log_cap_bytes // 8,
            cancel=host.cancel,
        )

    def _caches(self, plan: Plan) -> tuple[str, ...]:
        if not plan.writes:
            return ()
        folders = [str(Path(plan.project) / STATE_DIRECTORY)]
        if self._settings.cache_dir is not None:
            folders.append(self._settings.cache_dir)
        return tuple(folders)

    async def probe_versions(self, tools: Toolchains, host: Host) -> dict[str, str]:
        """Each found tool's own version line. Read-only, no network, bounded."""

        async def one(name: str, path: Path) -> tuple[str, str]:
            try:
                receipt = await self._spawn(
                    (str(path), *VERSION_PROBES[name]),
                    cwd=host.scratch,
                    environment={**minimal_environment(host.scratch), "RUSTUP_AUTO_INSTALL": "0"},
                    host=host,
                    confined=True,
                    writable=(),
                    proxy=None,
                    timeout_s=self._settings.probe_timeout_seconds,
                )
            except OSError:
                return name, "unknown (could not start)"
            if receipt.timed_out or receipt.exit_code != 0:
                return name, "unknown (probe failed)"
            text = (receipt.stdout or receipt.stderr).decode("utf-8", "replace").strip()
            return name, redact(text.splitlines()[0][:VERSION_CHARS]) if text else "unknown"

        pairs = await asyncio.gather(*(one(n, p) for n, p in sorted(tools.found.items())))
        return dict(pairs)

    # -- steps -------------------------------------------------------------------------------

    async def _download(
        self, download: Download, plan: Plan, host: Host, timeout_s: float
    ) -> dict[str, object]:
        """Fetch through the guarded client and accept the file only if its digest is published."""
        egress = Egress(hosts=plan.hosts)
        listing: FetchReceipt = await cancellable(
            fetch(
                download.sha256_url,
                egress,
                max_bytes=DIGEST_BYTES,
                timeout_s=min(DIGEST_SECONDS, timeout_s),
                accept="*/*",
            ),
            host.cancel,
        )
        published = _SHA256.search(listing.body.decode("ascii", "replace"))
        if published is None:
            raise DepsFailure("the publisher's checksum file has no SHA-256", reason="NO_CHECKSUM")
        receipt: FetchReceipt = await cancellable(
            fetch(
                download.url,
                egress,
                max_bytes=download.max_bytes,
                timeout_s=timeout_s,
                accept="application/octet-stream,*/*",
            ),
            host.cancel,
        )
        pinned = self._settings.rustup_init_sha256
        if receipt.sha256 != published.group(0) or (pinned and receipt.sha256 != pinned):
            raise DepsFailure(
                "the download does not match its expected SHA-256; nothing was kept",
                reason="CHECKSUM_MISMATCH",
            )
        _keep(download, receipt.body, Path(plan.project))
        return {"url": receipt.final_url, "sha256": receipt.sha256, "bytes": len(receipt.body)}

    async def _step(
        self,
        step: Step,
        plan: Plan,
        assessment: Assessment,
        host: Host,
        proxy: AllowlistProxy | None,
        timeout_s: float,
    ) -> _Outcome:
        started = time.monotonic()
        outcome = _Outcome(step, ok=False)
        try:
            if step.download is not None:
                outcome.detail = {
                    "download": await self._download(step.download, plan, host, timeout_s)
                }
                outcome.ok = True
            else:
                online = proxy if step.network else None
                receipt = await self._spawn(
                    step.argv,
                    # An unconfined step must not pick up files the project left around.
                    cwd=Path(plan.project) if assessment.target == "project" else host.scratch,
                    environment=self._environment(plan, host, online),
                    host=host,
                    confined=assessment.target == "project",
                    writable=plan.writes,
                    proxy=online,
                    timeout_s=timeout_s,
                    caches=self._caches(plan),
                )
                text = b"\n".join(part for part in (receipt.stdout, receipt.stderr) if part)
                outcome.output = redact(text.decode("utf-8", "replace"))
                outcome.exit_code = receipt.exit_code
                outcome.ok = receipt.exit_code == 0 and not (receipt.timed_out or receipt.cancelled)
                if receipt.cancelled:
                    outcome.error = "CANCELLED"
                elif receipt.timed_out:
                    outcome.error = "TIMEOUT"
                elif not outcome.ok:
                    outcome.error = "NONZERO_EXIT"
        except ToolFailure as error:
            outcome.error = str(error.details.get("reason", "STEP_FAILED"))
            outcome.output = error.message
        except OSError as error:
            outcome.error = "CANNOT_START"
            outcome.output = error.strerror or type(error).__name__
        outcome.duration_ms = int((time.monotonic() - started) * 1000)
        return outcome

    # -- the run -----------------------------------------------------------------------------

    async def install(
        self, need: Need, plan: Plan, assessment: Assessment, context: ToolContext, timeout_ms: int
    ) -> ToolResult:
        host = Host(context.config, context.paths, scratch_directory(context), context.cancel)
        try:
            run = _Run(self, need, plan, assessment, context, host, timeout_ms)
            return await run.execute()
        finally:
            shutil.rmtree(host.scratch, ignore_errors=True)


class _Run:
    """One install from first step to receipt."""

    def __init__(
        self,
        runner: Runner,
        need: Need,
        plan: Plan,
        assessment: Assessment,
        context: ToolContext,
        host: Host,
        timeout_ms: int,
    ) -> None:
        self._runner = runner
        self._store = runner._store
        self._need = need
        self._plan = plan
        self._assessment = assessment
        self._context = context
        self._host = host
        self._deadline = time.monotonic() + timeout_ms / 1000
        self._project = Path(plan.project)
        self._outcomes: list[_Outcome] = []
        self._local = assessment.target == "project"
        self._changed = False

    def _lockfile(self) -> Path | None:
        return self._project / self._plan.lockfile if self._plan.lockfile else None

    async def execute(self) -> ToolResult:
        plan = self._plan
        if plan.action == "reuse":
            return await self._recheck()
        lock_before = file_sha256(lock) if (lock := self._lockfile()) else None
        tracked = (*plan.manifests, *((plan.lockfile,) if plan.lockfile else ()))
        snapshot = _Snapshot.take(self._project, tracked)
        before = lockfiles.read(lock) if lock else ()
        capability = self._store.begin(
            self._need, plan, self._context.task_id, self._context.action_id, lock_before
        )
        backups = self._backup(snapshot)
        if self._local:
            self._ignore_state_directory()
        failure: tuple[str, str] | None = None
        new: tuple[Package, ...] = ()
        async with contextlib.AsyncExitStack() as stack:
            proxy: AllowlistProxy | None = None
            if self._assessment.needs_network:
                proxy = await stack.enter_async_context(
                    AllowlistProxy(
                        plan.hosts, allow_private=self._context.scope.network.allow_private
                    )
                )
            for phase in PHASES:
                failure = await self._phase(phase, proxy)
                if failure is None and phase == "resolve" and lock:
                    new, failure = self._review(lock, before)
                if failure is not None:
                    break
            traffic = proxy.traffic.as_dict() if proxy else None
        observation: dict[str, object] = {
            "plan_id": plan.plan_id,
            "capability_id": capability,
            "ecosystem": plan.ecosystem,
            "target": self._assessment.target,
            "steps": [item.summary() for item in self._outcomes],
            "backup": backups,
        }
        if traffic is not None:
            observation["network"] = traffic
        log_id = self._log()
        if failure is not None:
            return self._failed(capability, snapshot, failure, observation, log_id)
        return self._succeeded(capability, lock_before, new, observation, log_id)

    async def _phase(self, phase: Phase, proxy: AllowlistProxy | None) -> tuple[str, str] | None:
        for step in (item for item in self._plan.steps if item.phase == phase):
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                return "TIMEOUT", f"no time left before {step.id}"
            if phase != "verify":
                self._changed = True
            outcome = await self._runner._step(
                step,
                self._plan,
                self._assessment,
                self._host,
                proxy,
                min(remaining, self._runner._settings.step_timeout_seconds),
            )
            self._outcomes.append(outcome)
            if not outcome.ok:
                if outcome.error in ("CANCELLED", "TIMEOUT"):
                    return outcome.error, f"{step.id} was interrupted"
                kind = "VERIFICATION_FAILED" if phase == "verify" else "STEP_FAILED"
                return kind, f"{step.id} failed ({outcome.error})"
        return None

    def _review(
        self, lock: Path, before: tuple[Package, ...]
    ) -> tuple[tuple[Package, ...], tuple[str, str] | None]:
        """Read what the solver pinned before anything from it is installed or built."""
        try:
            after = lockfiles.read(lock)
        except DepsFailure as error:
            return (), (str(error.details.get("reason", "LOCKFILE_UNREADABLE")), error.message)
        if not after and self._plan.required:
            return (), ("NO_LOCKFILE", f"the solver wrote no usable {lock.name}")
        new = lockfiles.added(before, after)
        rejected = lockfiles.untrusted(new, self._plan.trusted_sources)
        if rejected:
            listed = ", ".join(f"{item.name} from {item.source}" for item in rejected[:5])
            return new, ("UNTRUSTED_SOURCE", f"not from the declared registry: {listed}")
        return new, None

    def _backup(self, snapshot: _Snapshot) -> dict[str, str]:
        """The originals as artifacts, so the owner can restore them whatever happens next."""
        saved: dict[str, str] = {}
        for path, content in snapshot.files.items():
            if content is not None:
                saved[path.name] = self._context.artifacts.put(
                    content[0],
                    mime="text/plain",
                    task_id=self._context.task_id,
                    action_id=self._context.action_id,
                    purpose=f"deps-backup:{self._context.action_id}:{path.name}",
                )
        return saved

    def _ignore_state_directory(self) -> None:
        folder = self._project / STATE_DIRECTORY
        ignore = folder / ".gitignore"
        if folder.is_symlink() or ignore.is_symlink():
            raise DepsFailure(f"{STATE_DIRECTORY} is a link", reason="UNSAFE_MANIFEST")
        folder.mkdir(exist_ok=True)
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")

    def _log(self) -> str:
        parts = []
        for item in self._outcomes:
            title = shlex.join(item.step.argv) if item.step.argv else item.step.summary
            parts.append(f"== {item.step.id}: {title} (exit {item.exit_code}) ==\n{item.output}\n")
        return self._context.artifacts.put(
            "".join(parts).encode(),
            mime="text/plain",
            task_id=self._context.task_id,
            action_id=self._context.action_id,
            purpose=f"log:{self._context.action_id}",
        )

    def _failed(
        self,
        capability: str,
        snapshot: _Snapshot,
        failure: tuple[str, str],
        observation: dict[str, object],
        log_id: str,
    ) -> ToolResult:
        error_class, message = failure
        observation |= {"error": message, "log_id": log_id, "retried": False}
        status: Status = "CANCELLED" if error_class == "CANCELLED" else "FAILED"
        if not self._local:
            if self._changed:
                # Part of a change outside the project may be in place and cannot be put back.
                status = "UNKNOWN"
                observation["warning"] = (
                    "the install stopped part-way; check what was installed before trying again"
                )
        else:
            try:
                snapshot.restore()
                observation["rolled_back"] = sorted(path.name for path in snapshot.files)
                observation["note"] = (
                    "manifest and lockfile are as before; the environment may hold packages they"
                    " do not list until the next install re-syncs it"
                )
            except OSError as error:
                status = "UNKNOWN"
                observation["warning"] = (
                    f"could not restore the manifest ({error.strerror}); the originals are in"
                    " the backup artifacts"
                )
        self._store.finish(
            capability, "UNKNOWN" if status == "UNKNOWN" else "FAILED", provenance=observation
        )
        return ToolResult(status, observation, (log_id,), error_class)

    def _succeeded(
        self,
        capability: str,
        lock_before: str | None,
        new: tuple[Package, ...],
        observation: dict[str, object],
        log_id: str,
    ) -> ToolResult:
        plan, lock = self._plan, self._lockfile()
        lock_after = file_sha256(lock) if lock else None
        inventory = lockfiles.read(lock) if lock else ()
        artifacts = [log_id]
        provenance: dict[str, object] = {
            "registry": plan.registry,
            "lockfile": plan.lockfile,
            "lock_sha256_before": lock_before,
            "lock_sha256_after": lock_after,
            "packages_total": len(inventory),
            "packages_added": [item.as_dict() for item in new[:MAX_LISTED_PACKAGES]],
            "packages_added_total": len(new),
            "build_scripts": plan.build_scripts,
            "verified": [item.summary() for item in self._outcomes if item.step.phase == "verify"],
            "downloads": [
                item.detail["download"] for item in self._outcomes if "download" in item.detail
            ],
            "executables": plan.preconditions.get("executables", {}),
        }
        if inventory:
            listing = json.dumps([item.as_dict() for item in inventory], ensure_ascii=False)
            inventory_id = self._context.artifacts.put(
                listing.encode(),
                mime="application/json",
                task_id=self._context.task_id,
                action_id=self._context.action_id,
                purpose=f"deps-inventory:{self._context.action_id}",
            )
            provenance["inventory_artifact"] = inventory_id
            provenance["inventory_sha256"] = hashlib.sha256(listing.encode()).hexdigest()
            artifacts.append(inventory_id)
        self._store.finish(
            capability,
            "VERIFIED",
            state_key=current_state_key(plan),
            lock_after=lock_after,
            provenance=provenance,
        )
        observation |= {"reused": False, "provenance": provenance, "log_id": log_id}
        return ToolResult("SUCCEEDED", observation, tuple(artifacts))

    async def _recheck(self) -> ToolResult:
        """A recorded capability: nothing is installed, the proof is simply run again."""
        plan = self._plan
        failure = await self._phase("verify", None)
        log_id = self._log()
        observation: dict[str, object] = {
            "plan_id": plan.plan_id,
            "capability_id": plan.reuse_of,
            "reused": True,
            "steps": [item.summary() for item in self._outcomes],
            "log_id": log_id,
        }
        if failure is None:
            return ToolResult("SUCCEEDED", observation, (log_id,))
        error_class, message = failure
        if error_class not in ("CANCELLED", "TIMEOUT") and plan.reuse_of:
            # The record no longer describes reality; the next plan installs afresh.
            self._store.mark(plan.reuse_of, "FAILED")
            observation["note"] = "the recorded install no longer works; plan again to reinstall"
        observation["error"] = message
        status: Status = "CANCELLED" if error_class == "CANCELLED" else "FAILED"
        return ToolResult(status, observation, (log_id,), error_class)
