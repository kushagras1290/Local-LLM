"""Delegation to an external coding agent with independent QA, and read-only review (P7)."""

from __future__ import annotations

import argparse
import shlex
import time
from pathlib import Path
from typing import Any

from suar.errors import InvalidRequest
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths

POLL_SECONDS = 1.0
SCOPE_TOOLS = ("coding.delegate", "coding.review", "coding.apply", "files.list", "files.read")
Options = argparse.Namespace


def build(services: Services) -> Feature:
    from suar.coding.plug import build_feature

    return build_feature(services)


def _call(paths: AppPaths, method: str, **params: object) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call(method, **params))
    return 0


def _agents(options: Options, paths: AppPaths) -> int:
    return _call(paths, "coding.agents")


def _runs(options: Options, paths: AppPaths) -> int:
    return _call(paths, "coding.runs", limit=options.limit)


def _show(options: Options, paths: AppPaths) -> int:
    return _call(paths, "coding.show", run_id=options.run)


def _discard(options: Options, paths: AppPaths) -> int:
    return _call(paths, "coding.discard", run_id=options.run)


def _resume(options: Options, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        client.call("coding.resume", run_id=options.run)
        while (run := client.call("coding.show", run_id=options.run))["state"] == "QA":
            time.sleep(POLL_SECONDS)
        show(run)
    return 0 if run["state"] == "PASSED" else 1


def _scope(options: Options, paths: AppPaths) -> int:
    from suar.coding.agents import default_agents
    from suar.coding.settings import CodingSettings
    from suar.config import load_config

    config = load_config(paths.config_file)
    agents = default_agents(CodingSettings.model_validate(config.features.get("coding", {})))
    if options.provider not in agents:
        raise InvalidRequest(f"unknown provider {options.provider!r}; known: {', '.join(agents)}")
    hosts = [host for host, _ in agents[options.provider].destinations]
    scope: dict[str, object] = {
        "scope_id": options.id,
        "roots": [str(Path(root).resolve()) for root in options.root],
        "effects": ["READ", "REVERSIBLE"],
        "capabilities": list(SCOPE_TOOLS),
        # The provider's own hosts and nothing else.
        "network": {"enabled": bool(hosts), "hosts": hosts},
        "external_agent": {"enabled": True},
    }
    if options.expires:
        scope["expires_utc"] = options.expires
    return _call(paths, "scope.create", scope=scope)


def _check(text: str, number: int) -> dict[str, object]:
    name, separator, command = text.partition("=")
    if not separator or " " in name:
        name, command = f"check{number}", text
    argv = shlex.split(command)
    if not argv:
        raise InvalidRequest("--check needs a command, for example: unit='python3 -m pytest -q'")
    return {"name": name, "argv": argv}


def _delegate(options: Options, paths: AppPaths) -> int:
    from suar.cli import submit

    arguments: dict[str, object] = {
        "repo": str(Path(options.repo).resolve()),
        "objective": options.objective,
        "provider": options.provider,
        "checks": [_check(text, number) for number, text in enumerate(options.check, 1)],
        "base_ref": options.base,
        "max_repair_cycles": options.repairs,
        "protect": options.protect,
    }
    if options.acceptance:
        arguments["acceptance"] = options.acceptance
    step: dict[str, object] = {"tool": "coding.delegate", "args": arguments}
    return submit(options, paths, f"Delegate: {options.objective}", [step])


def _review(options: Options, paths: AppPaths) -> int:
    from suar.cli import submit

    repo = str(Path(options.repo).resolve())
    step: dict[str, object] = {"tool": "coding.review", "args": {"repo": repo}}
    return submit(options, paths, f"Review without changes: {repo}", [step])


def _apply(options: Options, paths: AppPaths) -> int:
    from suar.cli import submit

    step: dict[str, object] = {"tool": "coding.apply", "args": {"run_id": options.run}}
    return submit(options, paths, f"Apply the patch of {options.run}", [step])


def _task_options(child: Any, mode: str) -> None:
    child.add_argument("--mode", choices=("instant", "thinking", "deep_research"), default=mode)
    child.add_argument("--scope", required=True, help="authorization scope id")
    child.add_argument("--detach", action="store_true", help="return without waiting")
    child.add_argument("--key", help="idempotency key for safe resubmission")
    child.set_defaults(expect_file=[])


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("coding", "Delegate coding to an external agent, checked by SUAR's own tests")
    add(group, "agents", _agents, "Show which external coding CLIs are installed and usable")
    add(group, "runs", _runs, "List delegations").add_argument("--limit", type=int, default=20)
    add(group, "show", _show, "Show one delegation and its evidence").add_argument("run")
    add(
        group, "resume", _resume, "Test an interrupted run's existing patch; calls no agent"
    ).add_argument("run")
    add(group, "discard", _discard, "Remove a run's worktree; its patch is kept").add_argument(
        "run"
    )
    child = add(group, "scope", _scope, "Create a scope that allows delegation to one provider")
    child.add_argument("id")
    child.add_argument("--root", action="append", required=True, metavar="DIR")
    child.add_argument("--provider", required=True)
    child.add_argument("--expires", metavar="ISO8601_UTC")
    child = add(group, "delegate", _delegate, "Hand a task to an agent; you approve what is sent")
    _task_options(child, "deep_research")
    child.add_argument("--repo", default=".")
    child.add_argument("--provider", required=True)
    child.add_argument(
        "--check", action="append", required=True, metavar="NAME='COMMAND ARGS'",
        help="a check SUAR runs itself; repeat for more",
    )  # fmt: skip
    child.add_argument("--acceptance", default="")
    child.add_argument("--base", default="HEAD", help="branch, tag or commit to start from")
    child.add_argument("--repairs", type=int, default=3)
    child.add_argument("--protect", action="append", default=[], metavar="GLOB")
    child.add_argument("objective")
    child = add(group, "review", _review, "Review a repository without changing anything")
    _task_options(child, "thinking")
    child.add_argument("repo", nargs="?", default=".")
    child = add(group, "apply", _apply, "Apply a run's tested patch to your working tree")
    _task_options(child, "instant")
    child.add_argument("run")
