"""Starting something outside the sandbox: never without the owner saying yes to that command."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from suar.adapters.sandbox import SandboxPlan, wrap

type Build = Callable[..., Harness]
type Run = Callable[[Any], Any]

# Evaluates an expression locally: no app is opened and no Apple event is sent.
HARMLESS = ["/usr/bin/osascript", "-e", "return 40 + 2"]


def profile(tmp_path: Path, *, confined: bool, launch: bool) -> str:
    plan = SandboxPlan(tmp_path, tmp_path / "s", tmp_path, confined=confined, launch=launch)
    return wrap(plan, ["/usr/bin/true"])[-2]


@pytest.mark.parametrize(
    ("confined", "launch", "closed"),
    [(True, False, True), (True, True, True), (False, False, True), (False, True, False)],
)
def test_only_an_approved_and_allowed_launch_lifts_the_denials(
    tmp_path: Path, confined: bool, launch: bool, closed: bool
) -> None:
    text = profile(tmp_path, confined=confined, launch=launch)
    for rule in ("(deny lsopen)", "(deny appleevent-send)", "(deny process-exec"):
        assert (rule in text) is closed


def test_a_launcher_always_asks_and_runs_only_if_allowed(
    harness: Build, run: Run, work: Path
) -> None:
    """Even in a scope that lets the model act unasked."""

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work, act_after_reading=True)
            for decision, state in (("DENY", "FAILED"), ("ALLOW", "SUCCEEDED")):
                task = await h.submit(("shell.exec", {"argv": HARMLESS, "cwd": str(work)}))
                assert await h.settle(task) == "WAITING_APPROVAL"
                item = await h.decide(decision)
                assert "LEAVES_SANDBOX" in item["preview"]["reasons"]
                assert "outside SUAR's sandbox" in item["preview"]["warning"]
                assert await h.settle(task) == state
                (action,) = (await h.report(task))["actions"]
                ran = "42" in str((action.get("result") or {}).get("stdout", ""))
                assert ran is (decision == "ALLOW")

    run(scenario())


def test_a_script_cannot_launch_even_when_approved(harness: Build, run: Run, work: Path) -> None:
    script = work / "job.sh"
    script.write_text("/usr/bin/osascript -e 'return 40 + 2' && echo LAUNCHED\necho ran\n")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            arguments = {
                "path": str(script),
                "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
                "interpreter": "sh",
                "cwd": str(work),
            }
            task = await h.submit(("shell.script", arguments))
            assert await h.settle(task) == "WAITING_APPROVAL"
            await h.decide()
            await h.settle(task)
            output = str((await h.report(task))["actions"][0]["result"]["stdout"])
            assert "ran" in output and "LAUNCHED" not in output

    run(scenario())


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        (
            ["/usr/bin/osascript", "-e", 'do shell script "id" with  administrator privileges'],
            "PRIVILEGE_ESCALATION",
        ),
        (["/bin/launchctl", "bootout", "gui/501/com.suar.agent"], "SELF_AUTHORIZATION"),
        (["/usr/bin/osascript", "-e", 'do shell script "sudo id"'], "PRIVILEGE_ESCALATION"),
    ],
)
def test_some_launches_are_refused_whatever_was_granted(
    harness: Build, run: Run, work: Path, argv: list[str], reason: str
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await h.submit(("shell.exec", {"argv": argv, "cwd": str(work)}))
            assert await h.settle(task) == "FAILED"
            assert reason in str(await h.report(task))

    run(scenario())
