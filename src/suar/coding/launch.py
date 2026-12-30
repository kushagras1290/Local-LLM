"""Write this process's id to a file, then become the given command.

Run outside the sandbox, by SUAR, in front of the sandboxed agent: the id survives the ``exec``
and names the agent's process group, so that a supervisor restarted after a crash can stop an
agent it no longer holds. The file lies where the agent cannot write.
"""

import os
import sys


def main() -> None:
    record, command = sys.argv[1], sys.argv[2:]
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    descriptor = os.open(record, flags, 0o600)
    try:
        os.write(descriptor, str(os.getpid()).encode())
    finally:
        os.close(descriptor)
    os.execv(command[0], command)  # noqa: S606 - a fixed argument list built by SUAR


if __name__ == "__main__":
    main()
