"""Per-user LaunchAgent management (RB15). Only ever touches SUAR's own label."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from suar.errors import NotFound, ServiceUnavailable
from suar.paths import HOME_ENV, AppPaths, write_private

LABEL = "com.suar.agent"
TIMEOUT_SECONDS = 20


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def build_plist(paths: AppPaths, executable: Path) -> bytes:
    environment = {HOME_ENV: str(paths.root)} if os.environ.get(HOME_ENV) else {}
    return plistlib.dumps(
        {
            "Label": LABEL,
            "ProgramArguments": [str(executable), "--serve"],
            "RunAtLoad": True,
            # Restart after a crash, but stay down after a deliberate stop.
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
            "ProcessType": "Background",
            "Umask": 0o077,
            # Children inherit this, and their sandboxes may not read SUAR's state.
            "WorkingDirectory": "/",
            "StandardOutPath": str(paths.logs / "supervisor.out"),
            "StandardErrorPath": str(paths.logs / "supervisor.err"),
            **({"EnvironmentVariables": environment} if environment else {}),
        }
    )


def _launchctl(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed binary, arguments built here
        ["/bin/launchctl", *arguments],
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def _domain() -> str:
    return f"gui/{os.getuid()}"


def supervisor_executable() -> Path:
    executable = Path(sys.executable).with_name("suar-supervisor")
    if not executable.is_file():
        raise NotFound(f"supervisor executable is missing: {executable}")
    return executable


def install(paths: AppPaths) -> Path:
    paths.ensure()
    target = plist_path()
    target.parent.mkdir(exist_ok=True)
    write_private(target, build_plist(paths, supervisor_executable()))
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    result = _launchctl("bootstrap", _domain(), str(target))
    if result.returncode != 0:
        raise ServiceUnavailable(f"launchctl bootstrap failed: {result.stderr.strip()}")
    return target


def uninstall() -> bool:
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    existed = plist_path().exists()
    plist_path().unlink(missing_ok=True)
    return existed


def status() -> str:
    result = _launchctl("print", f"{_domain()}/{LABEL}")
    if result.returncode != 0:
        return "not installed"
    for line in result.stdout.splitlines():
        if line.strip().startswith("state = "):
            return line.strip().removeprefix("state = ")
    return "installed"
