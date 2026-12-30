"""Installed Mac applications: finding them and opening them in the instance already running."""

from __future__ import annotations

import asyncio
from pathlib import Path

from suar.errors import ToolFailure

OPEN = "/usr/bin/open"
OSASCRIPT = "/usr/bin/osascript"
PMSET = "/usr/bin/pmset"
COMMAND_SECONDS = 20.0
ROOTS = (
    Path("/Applications"),
    Path("/System/Applications"),
    Path.home() / "Applications",
)
# Browsers whose open tabs can be reused, by the name AppleScript knows them by.
BROWSERS = ("Brave Browser", "Google Chrome")
_REUSE = """on run argv
if application "{browser}" is not running then return "none"
tell application "{browser}"
repeat with w in windows
set i to 0
repeat with t in tabs of w
set i to i + 1
if (URL of t) starts with (item 1 of argv) then
set URL of t to (item 2 of argv)
set active tab index of w to i
set index of w to 1
activate
return "reused"
end if
end repeat
end repeat
end tell
return "none"
end run"""


def installed(roots: tuple[Path, ...] = ROOTS) -> dict[str, Path]:
    """Name to bundle, looking two folders deep. Earlier roots win."""
    found: dict[str, Path] = {}
    for root in roots:
        for pattern in ("*.app", "*/*.app"):
            for bundle in sorted(root.glob(pattern)):
                found.setdefault(bundle.stem, bundle)
    return found


def match(name: str, apps: dict[str, Path]) -> str:
    """The one app this name means, or a failure that says what there is."""
    wanted = name.casefold().removesuffix(".app")
    exact = [item for item in apps if item.casefold() == wanted]
    partial = exact or [item for item in apps if wanted in item.casefold()]
    if len(partial) == 1:
        return partial[0]
    if partial:
        raise ToolFailure(
            f"several apps match: {', '.join(sorted(partial)[:8])}", reason="AMBIGUOUS"
        )
    raise ToolFailure(f"no installed app is called {name}", reason="NOT_FOUND")


async def _run(*argv: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), COMMAND_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        return 1, ""
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


async def run_script(script: str, *arguments: str) -> tuple[int, str]:
    """AppleScript with its inputs as arguments, so none of them is ever read as code."""
    return await _run(OSASCRIPT, "-e", script, *arguments)


async def open_app(bundle: Path | None, url: str | None = None) -> None:
    """``open`` without -n, so a running app is brought forward instead of started twice."""
    argv = [OPEN]
    if bundle is not None:
        argv += ["-a", str(bundle)]
    if url is not None:
        argv.append(url)
    code, _ = await _run(*argv)
    if code != 0:
        raise ToolFailure("the app could not be opened", reason="NONZERO_EXIT")


async def reuse_tab(prefix: str, url: str, apps: dict[str, Path]) -> str | None:
    """Point a browser tab already on ``prefix`` at ``url``. Returns that browser's name."""
    for browser in BROWSERS:
        if browser not in apps:
            continue
        code, out = await _run(OSASCRIPT, "-e", _REUSE.format(browser=browser), prefix, url)
        if code == 0 and out == "reused":
            return browser
    return None


async def playing_audio() -> bool:
    """Whether some app holds the power assertion macOS takes while audio plays."""
    _, out = await _run(PMSET, "-g", "assertions")
    return "playing audio" in out.casefold()
