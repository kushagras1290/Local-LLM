"""Archiving hides a task from the recent list and nothing else; a purge removes the mark."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from conftest import Harness

type Build = Callable[..., Harness]
type Run = Callable[[Any], Any]


def test_an_archived_task_moves_lists_and_can_be_purged(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await h.submit(("files.list", {"path": str(work)}))
            await h.settle(task)

            async def listed(archived: bool) -> list[str]:
                answer = await h.rpc("task.list", newest_first=True, archived=archived)
                return [row["task_id"] for row in answer["tasks"]]

            await h.rpc("task.archive", task_id=task, archived=True)
            assert (await listed(False), await listed(True)) == ([], [task])
            await h.rpc("task.archive", task_id=task, archived=False)
            assert (await listed(False), await listed(True)) == ([task], [])

            await h.rpc("task.archive", task_id=task, archived=True)
            selector = {"tasks": [task]}
            plan = await h.rpc("privacy.plan", selector=selector)
            await h.rpc("privacy.purge", selector=selector, token=plan["token"])
            assert await listed(True) == []

    run(scenario())
