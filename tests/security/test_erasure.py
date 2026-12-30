"""Deleting a memory, or forgetting a file, must also reach the training data built from it."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import media_fixtures as mf
from adapt_support import builder, configured, objective_in, run_task, wait_job
from conftest import Harness, call
from suar.config import Config
from suar.errors import InvalidRequest
from suar.features import media as media_plug
from suar.features import memory as memory_plug
from suar.paths import AppPaths

Build = Callable[..., Harness]
Run = Callable[[Any], Any]

MARKER = "The zanzibarquokka nests at 7731 Xylophonia Street"
NEEDLE = "zanzibarquokka"
BYSTANDER = "Tell me the colour of the bicycle shed."


def replies(work: Path, document: Path | None = None) -> Callable[[list[dict[str, str]]], str]:
    """A scripted planner: one tool call chosen by the objective, then an answer."""

    def reply(messages: list[dict[str, str]]) -> str:
        if any(message["role"] == "tool" for message in messages):
            # A document answer has to cite a passage and be about it.
            summary = "Budget approved for travel [E1]." if document else "Found it."
            return call("finish", summary=summary, evidence=[1])
        seen = json.dumps(messages)
        if objective_in("HELDOUT", work) in seen:
            return call("files.read", path=str(work / "notes.txt"))
        if BYSTANDER in seen:
            return call("memory.search", query="bicycle shed")
        if document is None:
            return call("memory.search", query="zanzibarquokka nests")
        return call("document.read", path=str(document))

    return reply


def held(paths: AppPaths, needle: str) -> list[str]:
    """Job files that still hold ``needle``."""
    jobs = paths.root / "adapters" / "jobs"
    return [
        str(item.relative_to(jobs))
        for item in sorted(jobs.rglob("*"))
        if item.is_file() and needle.encode() in item.read_bytes()
    ]


async def examples(h: Harness) -> str:
    """Every byte of every stored example."""
    return "".join(
        row["example_json"] for row in h.sup.database.all("SELECT example_json FROM adapt_examples")
    )


async def seeded(h: Harness, work: Path) -> tuple[str, str]:
    """A memory, a task that read it (held in training) and an unrelated task (held out)."""
    (work / "notes.txt").write_text("The staging value is 42.\n")
    await h.grant(work)
    added = await h.rpc("memory.add", scope_id="s", content=MARKER)
    reader = await run_task(h, objective_in("TRAIN", work))
    await h.rpc("adapt.mark", task_id=reader, with_content=True)
    other = await run_task(h, objective_in("HELDOUT", work))
    await h.rpc("adapt.mark", task_id=other)
    assert NEEDLE in await examples(h)
    return str(added["memory"]["memory_id"]), reader


@pytest.mark.parametrize("stopped", [False, True], ids=["running-job", "stopped-job"])
def test_deleting_a_memory_reaches_examples_and_job_snapshots(
    harness: Build, run: Run, config: Config, paths: AppPaths, work: Path, stopped: bool
) -> None:
    seen: dict[str, Any] = {"behaviour": {"delay": 0.05}}

    async def scenario() -> None:
        chosen = configured(config, iterations=400)
        async with harness(
            replies(work), config=chosen, features=[builder(seen), memory_plug.build]
        ) as h:
            memory_id, reader = await seeded(h, work)
            job = await h.rpc("adapt.train.start")
            assert held(paths, NEEDLE), "the snapshot holds the text before the deletion"
            if stopped:
                await h.until(
                    lambda: seen["adapt"].jobs.status(job["job_id"])["iterations_done"] > 0, 20
                )
                await h.rpc("adapt.train.cancel")
                done = await wait_job(h, seen["adapt"], job["job_id"])
                assert done["state"] == "CANCELLED", done

            removed = await h.rpc("memory.delete", memory_id=memory_id)
            assert removed["training_examples_removed"] >= 1

            assert NEEDLE not in await examples(h)
            done = await wait_job(h, seen["adapt"], job["job_id"])
            assert done["state"] == "FAILED" and done["adapter_id"] is None, done
            assert "removed" in done["reason"] and not done["resumable"]
            assert held(paths, NEEDLE) == []
            left = h.sup.database.all("SELECT task_id FROM adapt_examples")
            assert [row["task_id"] for row in left] != [] and reader not in {
                row["task_id"] for row in left
            }, "unrelated examples stay"
            with pytest.raises(InvalidRequest, match="deleted"):
                await h.rpc("adapt.mark", task_id=reader, with_content=True)

    run(scenario())


def test_an_owner_correction_that_quotes_a_memory_goes_with_it(
    harness: Build, run: Run, config: Config, work: Path
) -> None:
    async def scenario() -> None:
        async with harness(
            replies(work), config=configured(config), features=[builder({}), memory_plug.build]
        ) as h:
            await h.grant(work)
            added = await h.rpc("memory.add", scope_id="s", content=MARKER)
            task = await run_task(h, BYSTANDER)
            await h.rpc(
                "adapt.correct",
                task_id=task,
                summary=f"As noted: {MARKER}.",
                with_content=True,
            )
            assert NEEDLE in await examples(h)
            await h.rpc("memory.delete", memory_id=added["memory"]["memory_id"])
            assert NEEDLE not in await examples(h)

    run(scenario())


def test_forgetting_a_file_reaches_reports_receipts_and_examples(
    harness: Build, run: Run, config: Config, work: Path
) -> None:
    mf.docx(work / "n.docx", ["Meeting notes", f"{MARKER}. Budget approved for travel."])

    async def scenario() -> None:
        async with harness(
            replies(work, work / "n.docx"),
            config=configured(config),
            features=[builder({}), media_plug.build],
        ) as h:
            await h.grant(work)
            task = await run_task(h, "Read the meeting notes document.")
            assert (await h.report(task))["status"] == "SUCCEEDED", await h.report(task)
            assert NEEDLE in json.dumps(await h.report(task))

            await h.rpc("media.forget", target=str(work / "n.docx"))

            assert NEEDLE not in json.dumps(await h.report(task))
            for table, column in (("actions", "receipt_json"), ("reports", "report_json")):
                for row in h.sup.database.all(f"SELECT {column} AS body FROM {table}"):
                    assert NEEDLE not in str(row["body"]), table
            # The citations are gone, so nothing else would stop this task being marked.
            with pytest.raises(InvalidRequest, match="deleted"):
                await h.rpc("adapt.mark", task_id=task, with_content=True)
            assert NEEDLE not in await examples(h)

    run(scenario())


def test_an_adapter_that_already_learned_the_text_is_named(
    harness: Build, run: Run, config: Config, work: Path
) -> None:
    """Training cannot be undone. The owner is told which adapter to roll back or archive."""
    seen: dict[str, Any] = {}

    async def scenario() -> None:
        async with harness(
            replies(work), config=configured(config), features=[builder(seen), memory_plug.build]
        ) as h:
            memory_id, _ = await seeded(h, work)
            job = await h.rpc("adapt.train.start")
            done = await wait_job(h, seen["adapt"], job["job_id"])
            assert done["state"] == "SUCCEEDED", done
            assert (await h.rpc("adapt.status"))["adapters_with_removed_examples"] == []

            await h.rpc("memory.delete", memory_id=memory_id)

            status = await h.rpc("adapt.status")
            assert status["adapters_with_removed_examples"] == [done["adapter_id"]]
            await h.rpc("adapt.archive", adapter_id=done["adapter_id"])
            assert (await h.rpc("adapt.status"))["adapters_with_removed_examples"] == []

    run(scenario())
