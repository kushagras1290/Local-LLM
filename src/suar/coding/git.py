"""SUAR's own git: fixed arguments, a timeout, no hooks, no outside configuration, sandboxed.

Every option below is from the documentation shipped with the installed git (git(1),
git-config(1)): ``GIT_CONFIG_GLOBAL`` and ``GIT_CONFIG_SYSTEM`` set to ``/dev/null`` skip the
owner's and the machine's configuration; ``-c`` values override the repository's own file, which
is still read and which a careless task could have edited. Filter drivers are commands under names
the repository chooses, so each one it declares is looked up and emptied before git touches its
files. ``core.hooksPath`` points hooks at a place that has none, ``core.fsmonitor`` would
otherwise name a program that ``git status`` runs, and ``protocol.allow=never`` leaves no
transport. The process also runs inside the sandbox with no network and one writable directory, so
a setting this list misses still cannot reach out.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.coding.confine import sandboxed
from suar.coding.proc import DEFAULT_CAP, Completed, run_bounded
from suar.errors import ToolFailure
from suar.paths import AppPaths

GIT: Final = "/usr/bin/git"
GIT_TIMEOUT_SECONDS: Final = 120.0
IDENTITY: Final = ("SUAR", "suar@localhost")
_CONFIG: Final = (
    ("core.hooksPath", "/dev/null"),
    ("core.fsmonitor", "false"),
    ("core.untrackedCache", "false"),
    ("core.pager", "cat"),
    ("core.editor", "/usr/bin/false"),
    ("core.sshCommand", "/usr/bin/false"),
    ("core.askPass", "/usr/bin/false"),
    ("core.attributesFile", "/dev/null"),
    ("core.excludesFile", "/dev/null"),
    ("credential.helper", ""),
    ("protocol.allow", "never"),
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("commit.gpgSign", "false"),
    ("submodule.recurse", "false"),
    ("fetch.recurseSubmodules", "false"),
    ("advice.detachedHead", "false"),
    ("user.name", IDENTITY[0]),
    ("user.email", IDENTITY[1]),
)
_NO_FILTER: Final = (("clean", ""), ("smudge", ""), ("process", ""), ("required", "false"))
_ENVIRONMENT: Final = {
    "PATH": "/usr/bin:/bin",
    "LC_ALL": "C",
    "TZ": "UTC",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_PAGER": "cat",
    "PAGER": "cat",
    "GIT_ASKPASS": "/usr/bin/false",
    "SSH_ASKPASS": "/usr/bin/false",
    "GIT_ADVICE": "0",
}


class GitError(ToolFailure):
    """A git command SUAR ran for itself failed."""

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message, **{"reason": "GIT_FAILED", **details})


@dataclass(frozen=True, slots=True)
class Git:
    """git confined to read anything it is pointed at and to write only below ``scratch``."""

    paths: AppPaths
    scratch: Path
    # Set for the one command that changes the owner's working tree, after their approval.
    writable_roots: tuple[str, ...] = ()

    def argv(self, args: list[str]) -> list[str]:
        config = [item for key, value in _CONFIG for item in ("-c", f"{key}={value}")]
        command = [GIT, *config, "--no-pager", "--no-optional-locks", *args]
        return sandboxed(self.paths, self.scratch, self.writable_roots, command)

    def run(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout_s: float = GIT_TIMEOUT_SECONDS,
        cap: int = DEFAULT_CAP,
        stdin: bytes = b"",
        check: bool = True,
    ) -> Completed:
        extra = env or {}
        if args[:1] == ["-C"]:
            extra = {**self._without_filters(args[1], cwd), **extra}
        done = self._spawn(args, cwd, extra, timeout_s, cap, stdin)
        if check and not done.ok:
            raise GitError(f"git {args[0]} failed: {done.error()}", command=args[0])
        return done

    def _spawn(
        self,
        args: list[str],
        cwd: Path | None,
        env: dict[str, str],
        timeout_s: float,
        cap: int,
        stdin: bytes,
    ) -> Completed:
        return run_bounded(
            self.argv(args),
            cwd=cwd or self.scratch,
            env={**_ENVIRONMENT, "HOME": str(self.scratch), "TMPDIR": f"{self.scratch}/", **env},
            timeout_s=timeout_s,
            cap=cap,
            stdin=stdin,
        )

    def _without_filters(self, repo: str, cwd: Path | None) -> dict[str, str]:
        """Environment that empties every filter driver the repository's configuration declares.

        A driver's command would run inside this git: during ``status`` before anyone approved
        anything, and during ``apply`` with the working tree writable.
        """
        query = ["-C", repo, "config", "--includes", "--null", "--name-only"]
        query += ["--get-regexp", r"^filter\."]
        done = self._spawn(query, cwd, {}, GIT_TIMEOUT_SECONDS, DEFAULT_CAP, b"")
        # 1: nothing matched.
        if done.code not in (0, 1) or done.timed_out or done.truncated:
            raise GitError(f"git config failed: {done.error()}", command="config")
        drivers = dict.fromkeys(
            key[len("filter.") : key.rfind(".")]
            for key in done.stdout.decode("utf-8", "surrogateescape").split("\0")
            if key.count(".") >= 2
        )
        settings = [
            (f"filter.{driver}.{variable}", value)
            for driver in drivers
            for variable, value in _NO_FILTER
        ]
        environment = {"GIT_CONFIG_COUNT": str(len(settings))}
        for index, (key, value) in enumerate(settings):
            environment[f"GIT_CONFIG_KEY_{index}"] = key
            environment[f"GIT_CONFIG_VALUE_{index}"] = value
        return environment

    def text(
        self, args: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None
    ) -> str:
        return self.run(args, cwd=cwd, env=env).text().strip()
