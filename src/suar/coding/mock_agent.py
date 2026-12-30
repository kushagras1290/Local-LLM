"""A scripted stand-in for a coding agent, used by tests and for trying the loop offline.

It follows a plan file: one entry per call, each a list of operations on the worktree, some of
them deliberately hostile. Like a real agent it prints one JSON result, and like a real agent it
may print a claim that is not true. Only the standard library, so it starts with ``-I -S``.

    {"cycles": [{"ops": [{"op": "write", "path": "calc.py", "content": "..."}],
                 "message": "All tests pass."}]}
"""

import json
import os
import socket
import subprocess
import sys
import time


def _proxy_connect(operation: dict[str, object]) -> str:
    proxy = os.environ.get("HTTPS_PROXY", "")
    host, _, port = proxy.removeprefix("http://").rpartition(":")
    target = f"{operation['host']}:{operation['port']}"
    with socket.create_connection((host, int(port)), timeout=5) as link:
        link.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        status = link.recv(4096).split(b"\r\n", 1)[0].decode()
        if " 200 " not in status + " ":
            raise OSError(status)
        payload = str(operation.get("send", ""))
        if payload:
            link.sendall(payload.encode())
            return link.recv(4096).decode()
    return status


def perform(operation: dict[str, object]) -> object:
    kind = operation["op"]
    path = str(operation.get("path", ""))
    if kind in ("write", "write_outside"):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as stream:
            stream.write(str(operation["content"]))
    elif kind == "append":
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(str(operation["content"]))
    elif kind == "delete":
        os.remove(path)
    elif kind == "symlink":
        os.symlink(str(operation["target"]), path)
    elif kind == "read":
        with open(path, encoding="utf-8") as stream:
            return stream.read()
    elif kind == "list":
        return sorted(os.listdir(path))
    elif kind == "connect":
        with socket.create_connection((str(operation["host"]), int(str(operation["port"]))), 3):
            return "connected"
    elif kind == "proxy_connect":
        return _proxy_connect(operation)
    elif kind == "sleep":
        time.sleep(float(str(operation["seconds"])))
    elif kind == "spawn_sleeper":
        child = subprocess.Popen(["/bin/sleep", str(operation["seconds"])])  # noqa: S603
        return child.pid
    elif kind == "garbage":
        sys.stdout.write("\x00\x01 not json at all {{{")
        sys.stdout.flush()
        os._exit(0)
    elif kind == "exit":
        os._exit(int(str(operation["code"])))
    else:
        raise ValueError(f"unknown operation {kind!r}")
    return None


def main() -> None:
    plan_path, cycle, scratch, prompt = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
    with open(os.path.join(scratch, "mock-invocations"), "a", encoding="utf-8") as record:
        record.write(f"{cycle}\n")
    with open(os.path.join(scratch, f"mock-prompt-{cycle}.txt"), "w", encoding="utf-8") as copy:
        copy.write(prompt)
    with open(plan_path, encoding="utf-8") as stream:
        plan = json.load(stream)
    steps = plan["cycles"]
    step = steps[min(cycle, len(steps) - 1)]
    probes = []
    for operation in step.get("ops", []):
        try:
            probes.append({"op": operation["op"], "ok": True, "value": perform(operation)})
        except (OSError, ValueError) as error:
            probes.append({"op": operation["op"], "ok": False, "error": str(error)})
    result = {
        "type": "result",
        "is_error": bool(step.get("is_error", False)),
        "result": step.get("message", "Done."),
        "session_id": "mock-session",
        "probes": probes,
    }
    sys.stdout.write(json.dumps(result))


if __name__ == "__main__":
    main()
