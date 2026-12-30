"""Where Chromium is, how it is confined, and how its processes are found again (B20).

The browser runs untrusted pages, so it gets its own Seatbelt profile rather than Chromium's
(one process cannot hold both): no socket except the session's proxy port, no DNS, nothing
readable in the owner's home or in SUAR's state, nothing writable outside the session directory,
and nothing executable except the browser itself. Paths are passed as parameters, never
interpolated into the profile text.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
from importlib import util
from pathlib import Path
from typing import Final

from suar.adapters.sandbox import SANDBOX_EXEC
from suar.errors import ToolFailure

PS_SECONDS: Final = 5.0
ENGINE: Final = "chromium-headless-shell"
# Fixed switches. The proxy and the profile enforce egress; these only stop the browser from
# trying things that would be refused anyway, or from asking the owner's Keychain for a key.
SWITCHES: Final = (
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--dns-prefetch-disable",
    "--disable-quic",
    "--no-pings",
    "--use-mock-keychain",
    "--password-store=basic",
    "--disable-sync",
    "--no-first-run",
)
_PROFILE: Final = """(version 1)
(allow default)
(deny network*)
(allow network-outbound (remote ip "localhost:{port}"))
(deny appleevent-send)
(deny process-exec)
(allow process-exec (subpath (param "BROWSERS")))
(deny file-write*)
(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/dtracehelper"))
(deny file-read* (subpath (param "HOME")))
(allow file-read-metadata (subpath (param "HOME")))
(deny file-read* (subpath "/Users") (subpath "/Volumes") (subpath "/private/var/folders")
  (subpath "/private/tmp") (subpath "/private/var/tmp"))
(allow file-read-metadata (subpath "/Users") (subpath "/private/var/folders")
  (subpath "/private/tmp"))
(allow file-read* (subpath (param "BROWSERS")))
(deny file-read* file-write* (subpath (param "STATE")))
(allow file-read-metadata (subpath (param "STATE")))
(allow file-read* file-write* (subpath (param "SESSION")))
"""


def expected_revision() -> str:
    """The build this Playwright release drives; any other one may not speak its protocol."""
    spec = util.find_spec("playwright")
    if spec is None or spec.origin is None:
        raise ToolFailure(
            "playwright is not installed; install the 'browser' extra", reason="BROWSER_MISSING"
        )
    listing = Path(spec.origin).parent / "driver" / "package" / "browsers.json"
    try:
        entries = json.loads(listing.read_text("utf-8"))["browsers"]
        return str(next(item["revision"] for item in entries if item["name"] == ENGINE))
    except (OSError, ValueError, KeyError, StopIteration) as error:
        raise ToolFailure(
            "cannot read Playwright's browser list", reason="BROWSER_MISSING"
        ) from error


def find_chromium(browsers: Path) -> Path:
    folder = browsers / f"chromium_headless_shell-{expected_revision()}"
    found = sorted(folder.glob("chrome-headless-shell-*/chrome-headless-shell"))
    if not found or not os.access(found[0], os.X_OK):
        raise ToolFailure(
            f"Chromium is not installed in {browsers}; run scripts/setup_browser.sh",
            reason="BROWSER_MISSING",
        )
    return found[0].resolve()


def write_launcher(folder: Path, chromium: Path, browsers: Path, state: Path, port: int) -> Path:
    """A launcher Playwright can start in place of the browser: the same browser, confined."""
    profile = folder / "profile.sb"
    profile.write_text(_PROFILE.format(port=int(port)), "utf-8")
    parameters = {
        "BROWSERS": browsers.resolve(),
        "HOME": Path.home().resolve(),
        "STATE": state.resolve(),
        "SESSION": folder.resolve(),
    }
    command = [SANDBOX_EXEC]
    for name, value in parameters.items():
        command += ["-D", f"{name}={value}"]
    command += ["-f", str(profile), str(chromium)]
    launcher = folder / "launch"
    launcher.write_text(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n', "utf-8")
    launcher.chmod(0o700)
    return launcher


async def processes(marker: str) -> list[int]:
    """Processes whose command line names ``marker``, and everything they started.

    ``marker`` is a session directory no one else uses. Chromium's helpers do not all carry it
    on their command line, so they are found as descendants of the process that does.
    """
    process = await asyncio.create_subprocess_exec(
        "/bin/ps",
        "-axww",
        "-o",
        "pid=,ppid=,command=",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"LC_ALL": "C"},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), PS_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        return []
    children: dict[int, list[int]] = {}
    queue: list[int] = []
    for line in output.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        pid, parent = int(parts[0]), int(parts[1])
        children.setdefault(parent, []).append(pid)
        if marker in parts[2] and pid not in (os.getpid(), process.pid):
            queue.append(pid)
    found: list[int] = []
    while queue:
        pid = queue.pop()
        if pid not in found:
            found.append(pid)
            queue += children.get(pid, [])
    return found


async def kill_all(marker: str) -> int:
    """Kill whatever still runs from ``marker``. Returns how many processes had been left."""
    left = await processes(marker)
    for pid in left:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return len(left)
