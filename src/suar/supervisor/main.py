"""suar-supervisor entry point: one instance per user, clean exit codes for launchd."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

from suar.config import Config, load_config
from suar.errors import Busy, SuarError
from suar.logs import configure, log
from suar.paths import AppPaths, write_private
from suar.supervisor.service import Supervisor

_logger = logging.getLogger("suar.main")
CRASH_WINDOW_SECONDS = 600
CRASH_LIMIT = 5
EXIT_ALREADY_RUNNING = 0
EXIT_CONFIG = 78


@contextmanager
def supervisor_lock(paths: AppPaths) -> Iterator[None]:
    """Exclusive flock held for the process lifetime; the kernel releases it on any exit."""
    descriptor = os.open(paths.lock, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Busy("a supervisor is already running") from error
        yield
    finally:
        os.close(descriptor)


def record_start(paths: AppPaths, now: float) -> int:
    """Count starts in the window that were not followed by a clean stop, including this one."""
    try:
        starts = [float(item) for item in json.loads(paths.crash_log.read_text("utf-8"))]
    except OSError, ValueError, TypeError:
        starts = []
    starts = [item for item in starts if 0 <= now - item < CRASH_WINDOW_SECONDS] + [now]
    write_private(paths.crash_log, json.dumps(starts).encode())
    return len(starts)


async def serve(config: Config, paths: AppPaths) -> None:
    starts = record_start(paths, time.time())
    reason = (
        f"{starts - 1} unclean exits in {CRASH_WINDOW_SECONDS // 60} minutes; dispatch is suspended"
        if starts > CRASH_LIMIT
        else None
    )
    supervisor = Supervisor(config, paths, diagnostic_reason=reason)
    loop = asyncio.get_running_loop()
    for number in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(number, supervisor.stopping.set)
    await supervisor.start()
    await supervisor.stopping.wait()
    await supervisor.stop()
    paths.crash_log.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(prog="suar-supervisor")
    parser.add_argument("--serve", action="store_true", required=True)
    parser.parse_args()
    try:
        paths = AppPaths.default()
        paths.ensure()
        configure(paths.logs)
        config = load_config(paths.config_file)
    except SuarError as error:
        sys.stderr.write(f"suar-supervisor: {error.message}\n")
        return EXIT_CONFIG
    try:
        with supervisor_lock(paths):
            asyncio.run(serve(config, paths))
    except Busy as error:
        log(_logger, logging.WARNING, "supervisor.duplicate", reason=error.message)
        sys.stderr.write(f"suar-supervisor: {error.message}\n")
        return EXIT_ALREADY_RUNNING
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
