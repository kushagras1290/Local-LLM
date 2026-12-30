"""scripts/uninstall.sh (RB14, RB15), run only against a throwaway home.

Every run here sets SUAR_HOME to a temporary directory, HOME to a temporary directory, a
substitute LaunchAgents directory and a recording stand-in for launchctl. Nothing in this file
may touch the real account, and ``script`` refuses to run without those overrides.
"""

from __future__ import annotations

import json
import os
import plistlib
import pty
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from suar.client import Client
from suar.errors import ServiceUnavailable
from suar.paths import AppPaths

BIN = Path(sys.executable).parent
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "uninstall.sh"
LABEL = "com.suar.agent"
HOLD_OPEN = "import sys, time; handle = open(sys.argv[1]); time.sleep(60)"


@dataclass
class Install:
    paths: AppPaths
    base: Path
    env: dict[str, str]

    @property
    def plist(self) -> Path:
        return Path(self.env["SUAR_LAUNCH_AGENTS_DIR"]) / f"{LABEL}.plist"

    @property
    def launchctl_calls(self) -> list[str]:
        log = self.base / "launchctl.log"
        return log.read_text().splitlines() if log.exists() else []

    def add_login_item(self, home: Path | None = None) -> None:
        body = {
            "Label": LABEL,
            "ProgramArguments": ["/nonexistent/suar-supervisor", "--serve"],
            "EnvironmentVariables": {"SUAR_HOME": str(home or self.paths.root)},
        }
        self.plist.write_bytes(plistlib.dumps(body))

    def script(
        self,
        *arguments: str,
        home: str | None = None,
        user_home: str | None = None,
        launchctl: bool = True,
        stdin: int = subprocess.DEVNULL,
    ) -> subprocess.CompletedProcess[str]:
        chosen = {**self.env, "SUAR_HOME": home or self.env["SUAR_HOME"]}
        chosen["HOME"] = user_home or self.env["HOME"]
        if not launchctl:
            del chosen["SUAR_LAUNCHCTL"]
        # The guard that keeps every run away from the real account.
        assert chosen["SUAR_HOME"], "SUAR_HOME must be set"
        for name in ("HOME", "SUAR_LAUNCH_AGENTS_DIR"):
            assert chosen[name].startswith(f"{self.base}/"), f"{name} must be a test path"
        return subprocess.run(
            ["/bin/sh", str(SCRIPT), *arguments],
            env=chosen,
            capture_output=True,
            text=True,
            timeout=120,
            stdin=stdin,
        )

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BIN / "suar", *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
            stdin=subprocess.DEVNULL,
        )

    def running(self) -> bool:
        try:
            Client(self.paths).__exit__()
        except ServiceUnavailable:
            return False
        return True

    def start(self) -> None:
        started = self.cli("service", "start")
        assert started.returncode == 0, started.stderr
        assert self.running()


@pytest.fixture
def install(paths: AppPaths, base: Path) -> Iterator[Install]:
    home, agents = base / "home", base / "LaunchAgents"
    home.mkdir()
    agents.mkdir()
    recorder = base / "launchctl"
    recorder.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{base}/launchctl.log"\n')
    recorder.chmod(0o700)
    paths.config_file.write_text("schema_version = 1\n[resources]\ndisk_reserve_gb = 0\n")
    env = {
        **os.environ,
        "SUAR_HOME": str(paths.root),
        "HOME": str(home),
        "SUAR_LAUNCH_AGENTS_DIR": str(agents),
        "SUAR_LAUNCHCTL": str(recorder),
    }
    instance = Install(paths, base, env)
    yield instance
    if paths.socket.exists():
        instance.cli("system", "stop")
        deadline = time.monotonic() + 20
        while instance.running() and time.monotonic() < deadline:
            time.sleep(0.1)


def fake_cli(base: Path, body: str) -> Path:
    """A stand-in for the suar command that records how it was called."""
    path = base / "fake-suar"
    path.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "$*" >> "{base}/suar.log"\n{body}\n')
    path.chmod(0o700)
    return path


def bind_socket(paths: AppPaths) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(paths.socket))
    return listener


def test_usage_and_unknown_options(install: Install) -> None:
    assert install.script("--help").returncode == 0
    wrong = install.script("--delete-everything")
    assert wrong.returncode == 2 and "usage:" in wrong.stderr
    assert install.script("--export").returncode == 1
    relative = install.script(home="relative/home")
    assert relative.returncode == 1 and "absolute path" in relative.stderr


def test_dry_run_changes_nothing(install: Install) -> None:
    install.start()
    install.add_login_item()
    before = {str(item) for item in install.paths.root.rglob("*")}
    result = install.script("--dry-run", "--purge-data", "--suar", str(BIN / "suar"))
    assert result.returncode == 0, result.stderr
    for expected in (
        "system stop",
        f"would run: {install.env['SUAR_LAUNCHCTL']} bootout gui/{os.getuid()}/{LABEL}",
        f"would remove: {install.plist}",
        f"would delete: {install.paths.root}",
        "Dry run: nothing was changed.",
    ):
        assert expected in result.stdout
    assert install.running() and install.plist.exists() and install.launchctl_calls == []
    assert before <= {str(item) for item in install.paths.root.rglob("*")}


def test_stops_a_real_supervisor_and_keeps_the_data(install: Install, work: Path) -> None:
    install.start()
    install.add_login_item()
    job = work / "job.sh"
    job.write_text("echo hi\n")
    assert install.cli("scope", "grant", "s", "--root", str(work), "--write").returncode == 0
    queued = install.cli("script", "--scope", "s", "--detach", "--cwd", str(work), str(job))
    task = json.loads(queued.stdout)["task_id"]
    result = install.script("--suar", str(BIN / "suar"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Emergency stop reported:" in result.stdout and task in result.stdout
    assert "NOTE: the actions under unknown_effects" not in result.stdout
    assert "Sending SIGTERM" not in result.stdout
    for line in (
        "ok       no SUAR supervisor holds the lock",
        "ok       control socket is absent",
        "ok       login item is absent",
        f"ok       data is kept in {install.paths.root}",
    ):
        assert line in result.stdout
    assert not install.running() and not install.paths.run.exists()
    assert install.launchctl_calls == [f"bootout gui/{os.getuid()}/{LABEL}"]
    assert not install.plist.exists()
    assert install.paths.database.is_file() and install.paths.config_file.is_file()
    # Run again on the stopped installation: idempotent.
    again = install.script("--suar", str(BIN / "suar"))
    assert again.returncode == 0 and "No login item is installed." in again.stdout
    assert install.launchctl_calls == [f"bootout gui/{os.getuid()}/{LABEL}"]
    # The kept data is usable: the cancelled task is there after a restart.
    install.start()
    assert f"{task}  CANCELLED" in install.cli("list").stdout


def test_falls_back_to_sigterm_for_a_proven_supervisor_only(install: Install) -> None:
    install.start()
    decoy = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)", "suar-supervisor", "--serve"]
    )
    try:
        result = install.script("--suar", str(install.base / "missing-suar"))
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Sending SIGTERM to suar-supervisor (pid " in result.stdout
        assert "Emergency stop reported" not in result.stdout
        assert not install.running() and not install.paths.socket.exists()
        assert decoy.poll() is None, "a process that merely looks like a supervisor is left alone"
    finally:
        decoy.kill()
        decoy.wait(10)


def test_a_lock_held_by_another_program_is_not_signalled(install: Install) -> None:
    install.paths.lock.write_text("")
    holder = subprocess.Popen([sys.executable, "-c", HOLD_OPEN, str(install.paths.lock)])
    try:
        time.sleep(0.5)
        result = install.script()
        assert f"pid {holder.pid} has the lock file open but is not a SUAR supervisor" in (
            result.stdout
        )
        assert "Sending SIGTERM" not in result.stdout
        assert "ok       no SUAR supervisor holds the lock" in result.stdout
        assert result.returncode == 0
        assert holder.poll() is None
    finally:
        holder.kill()
        holder.wait(10)


def test_login_item_rules(install: Install) -> None:
    other = install.base / "another-home"
    install.add_login_item(other)
    result = install.script()
    assert result.returncode == 0
    assert "starts a different SUAR home" in result.stdout and install.plist.exists()
    assert install.launchctl_calls == []
    # With a substitute LaunchAgents directory and no substitute launchctl, none is called.
    install.add_login_item()
    quiet = install.script(launchctl=False)
    assert quiet.returncode == 0
    assert "launchctl was not called" in quiet.stdout and not install.plist.exists()
    assert install.launchctl_calls == []
    # A link under the plist's name is removed; the file it points to is not.
    install.add_login_item()
    target = install.base / "elsewhere.plist"
    install.plist.rename(target)
    install.plist.symlink_to(target)
    assert install.script().returncode == 0
    assert not install.plist.is_symlink() and target.is_file()


def test_purge_refuses_anything_that_is_not_a_suar_home(install: Install) -> None:
    base, home = install.base, Path(install.env["HOME"])
    (home / "Documents").mkdir()
    (home / "Documents" / "thesis.txt").write_text("irreplaceable")
    plain = base / "plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("mine")
    link = base / "link"
    link.symlink_to(install.paths.root)
    inside = home / "sub"
    for target, reason in (
        (plain, "does not look like a SUAR home"),
        (home, "your home directory or contains it"),
        (base, "your home directory or contains it"),
        (link, "symbolic link"),
    ):
        result = install.script("--purge-data", "--yes", home=str(target))
        assert result.returncode == 1 and reason in result.stderr, result.stderr
    assert (plain / "notes.txt").read_text() == "mine"
    assert (home / "Documents" / "thesis.txt").read_text() == "irreplaceable"
    assert install.paths.config_file.is_file() and not inside.exists()
    # Every target stays inside the test's own folder, so a broken check cannot reach further.
    above = install.script("--purge-data", "--yes", home=f"{base}/h/..")
    assert above.returncode == 1 and "contains it" in above.stderr
    # A real SUAR home that holds the user's home: only the containment rule protects it.
    nested = install.paths.root / "user"
    nested.mkdir()
    holds = install.script("--purge-data", "--yes", user_home=str(nested))
    assert holds.returncode == 1 and "contains it" in holds.stderr
    assert install.paths.config_file.is_file() and nested.is_dir()


def test_purge_needs_confirmation_and_then_removes_only_the_home(install: Install) -> None:
    install.start()
    install.add_login_item()
    keep = install.base / "keep"
    keep.mkdir()
    (keep / "file").write_text("stay")
    others = {item.name for item in install.base.iterdir()} - {"h"}
    refused = install.script("--purge-data", "--suar", str(BIN / "suar"))
    assert refused.returncode == 1 and "needs --yes" in refused.stderr
    assert "nothing was changed" in refused.stderr
    assert install.running() and install.plist.exists(), "refused before any change"
    result = install.script("--purge-data", "--yes", "--suar", str(BIN / "suar"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "ok       data and logs are deleted" in result.stdout
    assert not install.paths.root.exists() and not install.plist.exists()
    assert (keep / "file").read_text() == "stay" and Path(install.env["HOME"]).is_dir()
    assert {item.name for item in install.base.iterdir()} == others | {"launchctl.log"}


def typed(install: Install, answer: str) -> subprocess.CompletedProcess[str]:
    controller, terminal = pty.openpty()
    try:
        os.write(controller, f"{answer}\n".encode())
        return install.script("--purge-data", stdin=terminal)
    finally:
        os.close(controller)
        os.close(terminal)


def test_interactive_purge_needs_the_directory_typed(install: Install, work: Path) -> None:
    wrong = typed(install, "yes")
    assert wrong.returncode == 1 and "not confirmed" in wrong.stderr
    assert install.paths.config_file.is_file()
    right = typed(install, str(install.paths.root))
    assert right.returncode == 0, right.stdout + right.stderr
    assert not install.paths.root.exists() and work.is_dir()


def test_export_runs_first_and_a_failure_stops_everything(install: Install) -> None:
    install.add_login_item()
    listener = bind_socket(install.paths)
    out = install.base / "export"
    try:
        absent = fake_cli(install.base, 'case "$1" in privacy) exit 2;; esac')
        result = install.script(
            "--export", str(out), "--purge-data", "--yes", "--suar", str(absent)
        )
        assert result.returncode == 1 and "no 'suar privacy export'" in result.stderr
        failing = fake_cli(
            install.base,
            'case "$*" in *--help*) exit 0;; "privacy export"*) echo "disk full"; exit 1;; esac',
        )
        result = install.script(
            "--export", str(out), "--purge-data", "--yes", "--suar", str(failing)
        )
        assert result.returncode == 1 and "the export failed" in result.stderr
        assert "disk full" in result.stdout
        calls = (install.base / "suar.log").read_text().splitlines()
        assert "system stop" not in calls, "nothing is stopped or deleted after a failed export"
        assert install.plist.exists() and install.paths.config_file.is_file()
        assert install.launchctl_calls == []
        (install.base / "suar.log").unlink()
        report = install.base / "stop.json"
        report.write_text(
            json.dumps({"cancelled_tasks": [], "unknown_effects": ["a-123"]}, indent=2)
        )
        working = fake_cli(
            install.base,
            f'case "$*" in "system stop") cat "{report}";; esac',
        )
        result = install.script("--export", str(out), "--suar", str(working))
        calls = (install.base / "suar.log").read_text().splitlines()
        assert calls == ["privacy export --help", f"privacy export {out}", "system stop"]
        assert "a-123" in result.stdout
        assert "NOTE: the actions under unknown_effects may or may not have taken effect" in (
            result.stdout
        )
        assert result.returncode == 0 and install.paths.config_file.is_file()
    finally:
        listener.close()
