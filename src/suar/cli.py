"""The ``suar`` command. A thin client: every action goes through the supervisor's broker."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import shlex
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from suar import __version__, features
from suar.client import Client
from suar.config import load_config, render
from suar.errors import NotFound, ServiceUnavailable, StorageError, SuarError
from suar.paths import AppPaths
from suar.reporting.report import render_markdown
from suar.storage import backup
from suar.supervisor import launchd
from suar.supervisor.doctor import run_doctor
from suar.supervisor.main import supervisor_lock

EXIT_BY_STATE = {"SUCCEEDED": 0, "PARTIAL": 3, "FAILED": 1, "CANCELLED": 4}
EXIT_WAITING = 5
START_WAIT_SECONDS = 15
READ_ONLY = [
    "system.status",
    "files.list",
    "files.read",
    "shell.exec",
    "math.calculate",
    "apps.installed",
    "apps.open",
    "whatsapp.draft",
    "contacts.find",
    "whatsapp.send",
]
READ_WRITE = [*READ_ONLY, "files.write", "files.patch", "files.move", "files.trash", "shell.script"]
WEB = ["web.search", "web.fetch", "music.play"]

Options = argparse.Namespace


def show(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def printable(value: object) -> str:
    """Strip terminal control characters so untrusted text cannot disguise a prompt."""
    text = str(value)
    return "".join(c if c in "\n\t" or c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def print_approval(item: dict[str, Any]) -> None:
    preview = item["preview"]
    print(f"\nApproval needed: {printable(preview.get('summary', ''))}")
    if "argv" in preview:
        print(f"  command: {printable(shlex.join(preview['argv']))}")
    for key, value in preview.items():
        if key in ("summary", "argv") or value in (None, [], ""):
            continue
        text = printable(
            json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value
        )
        if "\n" in text:
            print(f"  {key}:")
            print("\n".join(f"    | {line}" for line in text.splitlines()))
        else:
            print(f"  {key}: {text}")
    print(f"  expires: {item['expires_utc']}")
    print(f"  approval: {item['approval_id']}")


def respond(client: Client, approval_id: str, decision: str) -> None:
    items = client.call("approval.list")["approvals"]
    item = next((entry for entry in items if entry["approval_id"] == approval_id), None)
    if item is None:
        raise NotFound(f"no pending approval {approval_id}")
    client.call(
        "approval.respond",
        approval_id=approval_id,
        decision=decision,
        nonce=item["nonce"],
        action_hash=item["action_hash"],
    )


def follow(client: Client, task_id: str, paths: AppPaths) -> int:
    """Wait for a task, prompting for approvals when a person is at the terminal."""
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    for event in client.events(task_id):
        kind, payload = event["event_type"], event["payload"]
        if kind == "task.state" and payload["to"] in ("WAITING_APPROVAL", "WAITING_USER"):
            with Client(paths) as control:
                task = control.call("task.get", task_id=task_id)
                if task["state"] != payload["to"]:
                    continue
                if task["state"] == "WAITING_USER":
                    print(f"\nQuestion: {printable(task['question'])}")
                    if not interactive or "suar resolve" in task["question"]:
                        return EXIT_WAITING
                    control.call("task.answer", task_id=task_id, text=input("Answer: "))
                    continue
                for item in control.call("approval.list")["approvals"]:
                    if item["task_id"] != task_id:
                        continue
                    print_approval(item)
                    if not interactive:
                        print(f"\nApprove with: suar approve {item['approval_id']}")
                        return EXIT_WAITING
                    answer = input("Allow this exact action once? [y/N] ")
                    decision = "ALLOW" if answer.strip().lower() == "y" else "DENY"
                    respond(control, item["approval_id"], decision)
        elif kind == "action.started":
            print(f"... {payload['tool']}", file=sys.stderr)
    with Client(paths) as control:
        report = control.call("task.report", task_id=task_id)
    print(printable(render_markdown(report)), end="")
    return EXIT_BY_STATE[report["status"]]


def submit(
    options: Options, paths: AppPaths, objective: str, program: list[dict[str, object]]
) -> int:
    checks = [
        {"kind": "file_exists", "id": f"file-exists-{index}", "path": str(Path(path).absolute())}
        for index, path in enumerate(options.expect_file, 1)
    ]
    with Client(paths) as client:
        task = client.call(
            "task.submit",
            client_key=options.key or str(uuid.uuid4()),
            objective=objective,
            mode=options.mode,
            scope_id=options.scope,
            program=program,
            checks=checks,
        )
        if options.detach:
            show(task)
            return 0
        return follow(client, task["task_id"], paths)


def cmd_run(options: Options, paths: AppPaths) -> int:
    return submit(options, paths, options.objective, [])


def cmd_exec(options: Options, paths: AppPaths) -> int:
    argv = options.argv[1:] if options.argv[:1] == ["--"] else options.argv
    if not argv:
        raise SystemExit("suar exec: give a command after --")
    arguments: dict[str, object] = {"argv": argv, "cwd": str(Path(options.cwd).resolve())}
    if options.timeout:
        arguments["timeout_ms"] = options.timeout * 1000
    step: dict[str, object] = {"tool": "shell.exec", "args": arguments}
    return submit(options, paths, f"Run: {shlex.join(argv)}", [step])


def cmd_script(options: Options, paths: AppPaths) -> int:
    script = Path(options.path).resolve()
    arguments: dict[str, object] = {
        "path": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        "interpreter": options.interpreter,
        "cwd": str(Path(options.cwd).resolve()),
    }
    step: dict[str, object] = {"tool": "shell.script", "args": arguments}
    return submit(options, paths, f"Run script: {script}", [step])


def cmd_status(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("task.get", task_id=options.task))
    return 0


def cmd_list(options: Options, paths: AppPaths) -> int:
    cursor: int | None = 0
    with Client(paths) as client:
        while cursor is not None:
            page = client.call("task.list", state=options.state, cursor=cursor)
            for task in page["tasks"]:
                line = f"{task['task_id']}  {task['state']:<16} {task['objective'][:80]}"
                print(" ".join(printable(line).splitlines()))
            cursor = page["next_cursor"]
    return 0


def cmd_report(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        report = client.call("task.report", task_id=options.task)
    if options.json:
        show(report)
    else:
        print(printable(render_markdown(report)), end="")
    return 0


def cmd_events(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        for event in client.events(options.task, options.after):
            print(json.dumps(event, ensure_ascii=False), flush=True)
    return 0


def cmd_cancel(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("task.cancel", task_id=options.task))
    return 0


def cmd_retry(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        task = client.call("task.retry", task_id=options.task, client_key=str(uuid.uuid4()))
        return follow(client, task["task_id"], paths)


def cmd_answer(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("task.answer", task_id=options.task, text=options.text))
    return 0


def cmd_extend(options: Options, paths: AppPaths) -> int:
    units = {"time_ms": options.seconds * 1000, "tool_calls": options.tool_calls}
    with Client(paths) as client:
        show(
            client.call(
                "task.extend_budget",
                task_id=options.task,
                grant_id=options.grant or str(uuid.uuid4()),
                units={kind: value for kind, value in units.items() if value},
            )
        )
    return 0


def cmd_resolve(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        performed = options.outcome == "performed"
        show(client.call("action.resolve", action_id=options.action, performed=performed))
    return 0


def cmd_approvals(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        items = client.call("approval.list")["approvals"]
    for item in items:
        print_approval(item)
    if not items:
        print("No approvals are waiting.")
    return 0


def cmd_approve(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        respond(client, options.approval, "ALLOW")
    print("Approved once.")
    return 0


def cmd_deny(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        respond(client, options.approval, "DENY")
    print("Denied.")
    return 0


def cmd_always(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        if options.forget:
            scope_id, tool = options.forget
            found = client.call("approval.always_forget", scope_id=scope_id, tool=tool)
            print("Removed." if found["removed"] else "There was no such rule.")
            return 0
        rules = client.call("approval.always_list")["rules"]
    for rule in rules:
        print(printable(f"{rule['scope_id']}  {rule['tool_name']}  since {rule['created_utc']}"))
    if not rules:
        print("Nothing is always allowed.")
    return 0


def cmd_scope_grant(options: Options, paths: AppPaths) -> int:
    scope: dict[str, object] = {
        "scope_id": options.id,
        "roots": [str(Path(root).resolve()) for root in options.root],
        "effects": ["READ", "REVERSIBLE"] if options.write else ["READ"],
        "capabilities": options.capability
        or [
            *(READ_WRITE if options.write else READ_ONLY),
            *(WEB if options.network else []),
        ],
        "network": {
            "enabled": options.network,
            "allow_private": options.loopback,
            "hosts": options.host,
        },
    }
    if options.act_after_reading:
        scope["act_after_reading"] = True
    if options.expires:
        scope["expires_utc"] = options.expires
    with Client(paths) as client:
        show(client.call("scope.create", scope=scope))
    return 0


def cmd_scope_list(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("scope.list")["scopes"])
    return 0


def cmd_scope_revoke(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("scope.revoke", scope_id=options.id))
    return 0


def cmd_artifact(options: Options, paths: AppPaths) -> int:
    digest, offset, size = hashlib.sha256(), 0, 1
    with Client(paths) as client:
        while offset < size:
            chunk = client.call("artifact.open", artifact_id=options.artifact, offset=offset)
            data = base64.b64decode(chunk["base64"])
            sys.stdout.buffer.write(data)
            digest.update(data)
            offset, size = offset + len(data), chunk["size"]
            if not data:
                break
    sys.stdout.buffer.flush()
    if size and digest.hexdigest() != chunk["sha256"]:
        raise StorageError("artifact failed verification")
    return 0


def cmd_tools(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        for tool in client.call("tool.list")["tools"]:
            print(f"{tool['name']:<14} {tool['effect_class']:<11} {tool['description']}")
    return 0


def cmd_doctor(options: Options, paths: AppPaths) -> int:
    try:
        # A running supervisor also reports the checks its features add.
        with Client(paths) as client:
            report = client.call("system.doctor")
            running = client.call("system.status")["state"]
    except SuarError as error:
        report = run_doctor(load_config(paths.config_file), paths)
        running = error.message
    if options.json:
        show({**report, "supervisor": running, "login_item": launchd.status()})
    else:
        for item in report["checks"]:
            print(f"{item['status']:<12} {item['check']:<16} {item['detail']}")
        print(f"{'-':<12} {'supervisor':<16} {running}")
        print(f"{'-':<12} {'login item':<16} {launchd.status()}")
    return 0 if report["healthy"] else 1


def cmd_system_status(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("system.status"))
    return 0


def cmd_system_stop(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("system.stop"))
    return 0


def cmd_system_release(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("system.release_hold"))
    return 0


def cmd_service_start(options: Options, paths: AppPaths) -> int:
    """Start a supervisor for this login session without registering a login item."""
    paths.ensure()
    load_config(paths.config_file)
    process = subprocess.Popen(  # noqa: S603 - our own executable, no user input
        [str(launchd.supervisor_executable()), "--serve"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + START_WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            with Client(paths) as client:
                print(f"Supervisor is {client.call('system.status')['state']}.")
                return 0
        except ServiceUnavailable:
            if process.poll() not in (None, 0):
                break
            time.sleep(0.1)
    raise ServiceUnavailable(f"the supervisor did not start; see {paths.logs}")


def cmd_service_install(options: Options, paths: AppPaths) -> int:
    print(f"Installed login item: {launchd.install(paths)}")
    return 0


def cmd_service_uninstall(options: Options, paths: AppPaths) -> int:
    print("Login item removed." if launchd.uninstall() else "No login item was installed.")
    print(f"Your data is kept in {paths.root}")
    return 0


def cmd_config_validate(options: Options, paths: AppPaths) -> int:
    config = load_config(Path(options.file) if options.file else paths.config_file)
    print(f"Valid. sha256 {config.digest()}")
    return 0


def cmd_config_show(options: Options, paths: AppPaths) -> int:
    print(render(load_config(paths.config_file)))
    return 0


def cmd_backup_create(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        print(client.call("backup.create")["path"])
    return 0


def cmd_backup_verify(options: Options, paths: AppPaths) -> int:
    show(backup.verify(Path(options.path).resolve()))
    return 0


def cmd_backup_restore(options: Options, paths: AppPaths) -> int:
    paths.ensure()
    with supervisor_lock(paths):
        previous = backup.restore(paths, Path(options.path).resolve())
    print(f"Restored. Previous data kept at {previous}")
    print("Dispatch is on hold. Start SUAR, review 'suar list', then: suar system release-hold")
    return 0


Command = Callable[[Options, AppPaths], int]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="suar", description="Local, owner-authorized agent")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    def add(group: Any, name: str, handler: Command, text: str) -> argparse.ArgumentParser:
        child: argparse.ArgumentParser = group.add_parser(name, help=text, description=text)
        child.set_defaults(handler=handler)
        return child

    def nested(name: str, text: str) -> Any:
        return commands.add_parser(name, help=text).add_subparsers(required=True, metavar="ACTION")

    def task_options(child: argparse.ArgumentParser) -> None:
        child.add_argument(
            "--mode", choices=("instant", "thinking", "deep_research"), default="instant"
        )
        child.add_argument("--scope", default="scope-status", help="authorization scope id")
        child.add_argument("--expect-file", action="append", default=[], metavar="PATH")
        child.add_argument("--detach", action="store_true", help="return without waiting")
        child.add_argument("--key", help="idempotency key for safe resubmission")

    child = add(commands, "run", cmd_run, "Give SUAR an objective")
    child.add_argument("objective")
    task_options(child)
    child = add(commands, "exec", cmd_exec, "Run one exact command through policy")
    task_options(child)
    child.add_argument("--cwd", default=".")
    child.add_argument("--timeout", type=int, metavar="SECONDS")
    child.add_argument("argv", nargs=argparse.REMAINDER)
    child = add(commands, "script", cmd_script, "Run a reviewed script file")
    task_options(child)
    child.add_argument("--cwd", default=".")
    child.add_argument("--interpreter", choices=("sh", "bash", "zsh", "python3"), default="sh")
    child.add_argument("path")
    for name, handler, text in (
        ("status", cmd_status, "Show one task"),
        ("cancel", cmd_cancel, "Cancel a task"),
        ("retry", cmd_retry, "Run a finished task again as a new task"),
    ):
        add(commands, name, handler, text).add_argument("task")
    child = add(commands, "report", cmd_report, "Show a finished task's report")
    child.add_argument("task")
    child.add_argument("--json", action="store_true")
    child = add(commands, "events", cmd_events, "Stream a task's durable events")
    child.add_argument("task")
    child.add_argument("--after", type=int, default=0)
    child = add(commands, "answer", cmd_answer, "Answer a task's question")
    child.add_argument("task")
    child.add_argument("text")
    child = add(commands, "extend", cmd_extend, "Add budget to a running task")
    child.add_argument("task")
    child.add_argument("--seconds", type=int, default=0)
    child.add_argument("--tool-calls", type=int, default=0)
    child.add_argument("--grant", help="idempotency key for this extension")
    child = add(commands, "resolve", cmd_resolve, "State what an uncertain action really did")
    child.add_argument("action")
    child.add_argument("outcome", choices=("performed", "not-performed"))
    add(commands, "list", cmd_list, "List tasks").add_argument("--state")
    add(commands, "approvals", cmd_approvals, "Show actions waiting for you")
    add(commands, "approve", cmd_approve, "Allow one exact action once").add_argument("approval")
    add(commands, "deny", cmd_deny, "Refuse an action").add_argument("approval")
    add(commands, "always", cmd_always, "Show or remove what is always allowed").add_argument(
        "--forget", nargs=2, metavar=("SCOPE", "TOOL")
    )
    add(commands, "artifact", cmd_artifact, "Write an artifact to stdout").add_argument("artifact")
    add(commands, "tools", cmd_tools, "List tools")
    add(commands, "doctor", cmd_doctor, "Check this installation").add_argument(
        "--json", action="store_true"
    )

    group = nested("scope", "Manage what tasks may do without asking")
    child = add(group, "grant", cmd_scope_grant, "Create an immutable scope")
    child.add_argument("id")
    child.add_argument("--root", action="append", default=[], metavar="DIR")
    child.add_argument("--write", action="store_true", help="allow reversible changes in the roots")
    child.add_argument(
        "--act-after-reading",
        action="store_true",
        help="let the model make changes unasked after reading files or output (injection risk)",
    )
    child.add_argument("--network", action="store_true", help="allow web search and pages")
    child.add_argument("--host", action="append", default=[], help="limit the web to this host")
    child.add_argument("--loopback", action="store_true", help="allow localhost for tests")
    child.add_argument("--capability", action="append", metavar="TOOL")
    child.add_argument("--expires", metavar="ISO8601_UTC")
    add(group, "list", cmd_scope_list, "List scopes")
    add(group, "revoke", cmd_scope_revoke, "Revoke a scope").add_argument("id")
    group = nested("system", "Inspect or stop the supervisor")
    add(group, "status", cmd_system_status, "Show supervisor state")
    add(group, "stop", cmd_system_stop, "Emergency stop: cancel everything and exit")
    add(group, "release-hold", cmd_system_release, "Resume dispatch after a restore")
    group = nested("service", "Run the supervisor")
    add(group, "start", cmd_service_start, "Start now, for this login session")
    add(group, "install", cmd_service_install, "Start automatically at login")
    add(group, "uninstall", cmd_service_uninstall, "Remove the login item, keep data")
    group = nested("config", "Inspect configuration")
    add(group, "validate", cmd_config_validate, "Validate a file").add_argument("file", nargs="?")
    add(group, "show", cmd_config_show, "Show effective settings")
    group = nested("backup", "Back up and restore")
    add(group, "create", cmd_backup_create, "Snapshot the live database")
    add(group, "verify", cmd_backup_verify, "Verify a snapshot").add_argument("path")
    add(group, "restore", cmd_backup_restore, "Restore while stopped").add_argument("path")
    for register in features.command_lines():
        register(commands, add, nested)
    return parser


def main() -> int:
    options = build_parser().parse_args()
    try:
        handler: Command = options.handler
        return handler(options, AppPaths.default())
    except SuarError as error:
        print(f"suar: {printable(error.message)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt, BrokenPipeError:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
