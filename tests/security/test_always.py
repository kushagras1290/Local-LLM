""" "Always allow" removes a repeated question and nothing else."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from conftest import Harness
from suar.tools.broker import may_always

type Build = Callable[..., Harness]
type Run = Callable[[Any], Any]

ASKS = ["files.write"]


def test_only_plain_changes_can_be_always_allowed() -> None:
    assert may_always("files.write", ("CHOSEN_AFTER_READING_CONTENT",))
    for tool, reasons in (
        ("shell.exec", ("CHOSEN_AFTER_READING_CONTENT",)),
        ("files.trash", ("CHOSEN_AFTER_READING_CONTENT",)),
        ("files.write", ("OUTSIDE_SCOPE",)),
        ("files.write", ("CHOSEN_AFTER_READING_CONTENT", "SENSITIVE_PATH")),
    ):
        assert not may_always(tool, reasons), (tool, reasons)


def test_an_always_rule_stops_the_question_until_it_is_removed(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            # A read-only grant of effects makes every write ask, with no model involved.
            await h.grant(work, effects=["READ"])

            async def write(name: str) -> str:
                arguments = {"path": str(work / name), "content": "x", "expected_sha256": None}
                task = await h.submit(("files.write", arguments))
                return str(await h.settle(task))

            assert await write("a.txt") == "WAITING_APPROVAL"
            item = (await h.rpc("approval.list"))["approvals"][0]
            assert item["preview"]["reasons"] == ["EFFECT_REVERSIBLE"]
            assert item["preview"]["always"] is True
            await h.rpc(
                "approval.respond",
                approval_id=item["approval_id"],
                decision="ALLOW",
                nonce=item["nonce"],
                action_hash=item["action_hash"],
                always=True,
            )
            assert await h.settle(item["task_id"]) == "SUCCEEDED"

            assert await write("b.txt") == "SUCCEEDED"
            assert (work / "b.txt").read_text() == "x"
            (rule,) = (await h.rpc("approval.always_list"))["rules"]
            assert rule["tool_name"] == "files.write"

            assert (await h.rpc("approval.always_forget", scope_id="s", tool="files.write"))[
                "removed"
            ]
            assert await write("c.txt") == "WAITING_APPROVAL"
            assert not (work / "c.txt").exists()

    run(scenario())
