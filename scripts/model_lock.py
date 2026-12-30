"""Run a command while holding the machine-wide model lock.

The local model needs about 4 GB and the whole GPU. Two copies at once make both slow and
their measurements meaningless, so anything that loads it takes this lock first:

    .venv/bin/python scripts/model_lock.py -- .venv/bin/pytest -m hardware tests/hardware
"""

from __future__ import annotations

import fcntl
import subprocess
import sys
from pathlib import Path

LOCK = Path(__file__).resolve().parents[1] / ".models" / ".lock"


def main() -> int:
    command = sys.argv[2:] if sys.argv[1:2] == ["--"] else sys.argv[1:]
    if not command:
        print(__doc__, file=sys.stderr)
        return 2
    LOCK.parent.mkdir(exist_ok=True)
    with LOCK.open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
