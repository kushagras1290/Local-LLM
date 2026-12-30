"""shell.exec and shell.script: argv execution under policy, budget and sandbox (B14)."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import Field

from suar.adapters.process import ProcessReceipt, preview, run_process
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.errors import ToolFailure
from suar.policy.commands import (
    LAUNCHERS,
    LEAVES_SANDBOX,
    classify,
    is_sensitive,
    is_within,
    launch_refusals,
)
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult, scratch_directory

SYSTEM_DIRECTORIES = ("/bin", "/usr/bin", "/usr/sbin", "/sbin")
MAX_SCRIPT_BYTES = 256 * 1024
CACHE_VARIABLES = ("UV_CACHE_DIR", "PIP_CACHE_DIR", "npm_config_cache", "GOCACHE")
INTERPRETERS = {
    "sh": "/bin/sh",
    "bash": "/bin/bash",
    "zsh": "/bin/zsh",
    "python3": "python3",
}


def trusted_directories() -> tuple[str, ...]:
    home = Path.home()
    return (
        *SYSTEM_DIRECTORIES,
        "/opt/homebrew/bin",
        "/usr/local/bin",
        str(home / ".cargo/bin"),
        str(home / ".local/bin"),
    )


def minimal_environment(scratch: Path) -> dict[str, str]:
    """Nothing is inherited, so credentials in the supervisor's environment cannot leak."""
    return {
        "PATH": ":".join(trusted_directories()),
        "HOME": str(Path.home()),
        "TMPDIR": f"{scratch}/",
        "LANG": "en_US.UTF-8",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_PAGER": "cat",
        "PAGER": "cat",
    }


def resolve_cwd(raw: str, context: ToolContext) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        raise ToolFailure("cwd must be an absolute path")
    resolved = path.resolve()
    if not is_within(resolved, context.scope.roots):
        raise ToolFailure("cwd is outside the authorized roots", reason="OUTSIDE_SCOPE")
    if not resolved.is_dir():
        raise ToolFailure("cwd is not a directory")
    return resolved


def resolve_executable(name: str, cwd: Path) -> Path:
    if "/" in name:
        candidate = (cwd / name).resolve()
        if not (candidate.is_file() and os.access(candidate, os.X_OK)):
            raise ToolFailure(f"executable not found: {name}")
        return cwd / name
    found = shutil.which(name, path=":".join(trusted_directories()))
    if found is None:
        raise ToolFailure(f"executable not found: {name}", reason="MISSING_CAPABILITY")
    return Path(found)


def is_launcher(executable: Path) -> bool:
    return str(executable.resolve()) in LAUNCHERS


def names_a_file(cwd: Path, argument: str) -> bool:
    try:
        return bool(argument) and (cwd / argument).exists()
    except OSError, ValueError:
        return False


def file_identity(path: Path) -> dict[str, object]:
    info = path.resolve().stat()
    return {
        "path": str(path),
        "target": str(path.resolve()),
        "inode": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
    }


async def execute(
    argv: list[str],
    cwd: Path,
    prepared: Prepared,
    context: ToolContext,
    *,
    writable: bool,
    network: bool,
    launch: bool = False,
) -> ToolResult:
    scratch = scratch_directory(context)
    environment = minimal_environment(scratch)
    if not context.approved:
        # A build nobody approved gets caches of its own, gone when the step ends.
        environment |= {name: f"{scratch}/cache/{name.lower()}" for name in CACHE_VARIABLES}
    plan = SandboxPlan(
        state_root=context.paths.root.resolve(),
        socket=context.paths.socket.parent.resolve() / context.paths.socket.name,
        scratch=scratch,
        confined=not context.approved,
        writable_roots=context.scope.roots if writable else (),
        network=network,
        loopback=context.scope.network.allow_private,
        launch=launch,
        hidden_secrets=context.scope.roots if prepared.facts.effect == "READ" else (),
    )
    try:
        receipt = await run_process(
            wrap(plan, argv),
            cwd=cwd,
            env=environment,
            timeout_s=prepared.timeout_ms / 1000,
            grace_s=context.config.execution.cancel_grace_seconds,
            output_cap=context.config.execution.log_cap_bytes // 2,
            cancel=context.cancel,
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return _result(argv, receipt, context)


def _result(argv: list[str], receipt: ProcessReceipt, context: ToolContext) -> ToolResult:
    # Redact the whole captured stream before slicing, so a secret cannot straddle the cut.
    streams = {
        name: redact(data.decode("utf-8", "replace")).encode()
        for name, data in (("stdout", receipt.stdout), ("stderr", receipt.stderr))
    }
    log = b"".join(
        f"== {name} ({total} bytes{', truncated' if total > len(raw) else ''}) ==\n".encode()
        + streams[name]
        + b"\n"
        for name, raw, total in (
            ("stdout", receipt.stdout, receipt.stdout_bytes),
            ("stderr", receipt.stderr, receipt.stderr_bytes),
        )
    )
    log_id = context.artifacts.put(
        log,
        mime="text/plain",
        task_id=context.task_id,
        action_id=context.action_id,
        purpose=f"log:{context.action_id}",
    )
    observation: dict[str, object] = {
        "exit_code": receipt.exit_code,
        "stdout": preview(
            streams["stdout"],
            len(streams["stdout"]) + receipt.stdout_bytes - len(receipt.stdout),
        ),
        "stderr": preview(
            streams["stderr"],
            len(streams["stderr"]) + receipt.stderr_bytes - len(receipt.stderr),
        ),
        "log_id": log_id,
        "duration_ms": receipt.duration_ms,
    }
    if receipt.signal is not None:
        observation["signal"] = receipt.signal
    if receipt.unresolved_pids:
        observation["unresolved_descendants"] = [p for p in receipt.unresolved_pids if p > 0]
        observation["warning"] = "a descendant left the owned process group and may still run"
    if receipt.cancelled:
        return ToolResult("CANCELLED", observation, (log_id,), "CANCELLED", receipt.exit_code)
    if receipt.timed_out:
        return ToolResult("FAILED", observation, (log_id,), "TIMEOUT", receipt.exit_code)
    succeeded = receipt.exit_code == 0
    return ToolResult(
        "SUCCEEDED" if succeeded else "FAILED",
        observation,
        (log_id,),
        None if succeeded else "NONZERO_EXIT",
        receipt.exit_code,
    )


Argument = Annotated[str, Field(max_length=8192, pattern=r"^[^\x00]*$")]


class ShellExecArguments(Arguments):
    argv: Annotated[tuple[Argument, ...], Field(min_length=1, max_length=128)]
    cwd: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")]
    timeout_ms: Annotated[int, Field(ge=100, le=3_600_000)] = 300_000


class ShellExec(Tool[ShellExecArguments]):
    name = "shell.exec"
    description = (
        "Run one program with an argument list. No shell: pipes, redirects, globs and && do not"
        " work. cwd must be inside an authorized root."
    )
    tags = ("developer", "terminal")
    effect_class: ClassVar[Effect] = "UNKNOWN"
    timeout_ms = 300_000
    example: ClassVar[dict[str, object]] = {"argv": ["git", "status"], "cwd": "/authorized/root"}
    arguments = ShellExecArguments

    def prepare(self, args: ShellExecArguments, context: ToolContext) -> Prepared:
        cwd = resolve_cwd(args.cwd, context)
        executable = resolve_executable(args.argv[0], cwd)
        trusted = "/" not in args.argv[0] or str(executable.parent) in SYSTEM_DIRECTORIES
        facts = classify(
            list(args.argv), executable.resolve(), cwd, context.scope.roots, trusted=trusted
        )
        forbidden, confirm = list(facts.forbidden), list(facts.confirm)
        identity: dict[str, object] = {"executable": file_identity(executable), "cwd": str(cwd)}
        warning: dict[str, object] = {}
        if is_launcher(executable):
            forbidden += launch_refusals(list(args.argv[1:]))
            confirm.append(LEAVES_SANDBOX)  # always asked, whatever the scope grants
            # What it is told to start must not change between the approval and the launch.
            identity["targets"] = [
                file_identity(cwd / item) for item in args.argv[1:] if names_a_file(cwd, item)
            ]
            warning["warning"] = (
                "What this starts runs outside SUAR's sandbox, with your full rights. SUAR cannot"
                " limit, watch or stop it."
            )
        return Prepared(
            facts=Facts(
                capability=self.name,
                effect=facts.effect,
                forbidden=tuple(dict.fromkeys(forbidden)),
                confirm=tuple(confirm),
                needs_network=facts.needs_network,
                outside_roots=tuple(facts.outside_roots),
                identity=identity,
            ),
            preview={
                "summary": "Run a program",
                **warning,
                "argv": list(args.argv),
                "executable": str(executable),
                "cwd": str(cwd),
                "effect": facts.effect,
                "outside_roots": facts.outside_roots,
                "destinations": facts.destinations,
                "network": facts.needs_network,
                "reversible": facts.effect in ("READ", "REVERSIBLE"),
                "rollback": "none; SUAR cannot undo what an arbitrary program does",
                "cost_minor": 0,
            },
            timeout_ms=args.timeout_ms,
        )

    async def run(
        self, args: ShellExecArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        cwd = resolve_cwd(args.cwd, context)
        executable = resolve_executable(args.argv[0], cwd)
        network = context.config.network.enabled and context.scope.network.enabled
        return await execute(
            [str(executable), *args.argv[1:]],
            cwd,
            prepared,
            context,
            writable=prepared.facts.effect != "READ",
            network=network and (prepared.facts.needs_network or context.approved),
            launch=context.approved and is_launcher(executable),
        )


class ShellScriptArguments(Arguments):
    path: Annotated[str, Field(min_length=1, max_length=4096)]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    interpreter: Annotated[str, Field(pattern=r"^(sh|bash|zsh|python3)$")]
    cwd: Annotated[str, Field(min_length=1, max_length=4096)]
    timeout_ms: Annotated[int, Field(ge=100, le=3_600_000)] = 300_000


class ShellScript(Tool[ShellScriptArguments]):
    name = "shell.script"
    description = (
        "Run a reviewed script file, identified by path and sha256. Use only when a pipeline is"
        " unavoidable. Always needs owner approval."
    )
    tags = ("developer", "terminal", "script")
    effect_class: ClassVar[Effect] = "UNKNOWN"
    timeout_ms = 300_000
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/job.sh",
        "sha256": "0" * 64,
        "interpreter": "sh",
        "cwd": "/authorized/root",
    }
    arguments = ShellScriptArguments

    def _content(self, args: ShellScriptArguments, context: ToolContext) -> bytes:
        path = Path(args.path).resolve()
        if not is_within(path, context.scope.roots) or is_sensitive(path):
            raise ToolFailure("script is outside the authorized roots", reason="OUTSIDE_SCOPE")
        with path.open("rb") as stream:
            data = stream.read(MAX_SCRIPT_BYTES + 1)
        if len(data) > MAX_SCRIPT_BYTES:
            raise ToolFailure("script is too large to review")
        if hashlib.sha256(data).hexdigest() != args.sha256:
            raise ToolFailure("script content does not match sha256", reason="STALE_REVISION")
        return data

    def prepare(self, args: ShellScriptArguments, context: ToolContext) -> Prepared:
        cwd = resolve_cwd(args.cwd, context)
        interpreter = resolve_executable(INTERPRETERS[args.interpreter], cwd)
        content = self._content(args, context)
        return Prepared(
            facts=Facts(
                capability=self.name,
                effect="UNKNOWN",
                identity={"interpreter": file_identity(interpreter), "cwd": str(cwd)},
            ),
            preview={
                "summary": "Run a script",
                "path": args.path,
                "sha256": args.sha256,
                "content": redact(content.decode("utf-8", "replace")),
                "interpreter": str(interpreter),
                "cwd": str(cwd),
                "effect": "UNKNOWN",
                "network": context.scope.network.enabled,
                "reversible": False,
                "rollback": "none; SUAR cannot undo what an arbitrary script does",
                "cost_minor": 0,
            },
            timeout_ms=args.timeout_ms,
        )

    async def run(
        self, args: ShellScriptArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        cwd = resolve_cwd(args.cwd, context)
        # Execute a private copy of the verified bytes; the original could change under us.
        copy = scratch_directory(context) / "script"
        copy.write_bytes(self._content(args, context))
        interpreter = resolve_executable(INTERPRETERS[args.interpreter], cwd)
        return await execute(
            [str(interpreter), str(copy)],
            cwd,
            prepared,
            context,
            writable=True,
            network=context.config.network.enabled and context.scope.network.enabled,
        )
