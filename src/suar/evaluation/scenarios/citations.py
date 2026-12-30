"""Citations: every reported claim must map to a passage that was really retrieved."""

from __future__ import annotations

from typing import Any

from suar.evaluation.fixtures import BLOG, NOTES, html, site
from suar.evaluation.harness import Context, Harness, call
from suar.evaluation.model import Evidence, Scenario
from suar.evaluation.scenarios.research import online
from suar.research.search import SearchHit


def grounded(h: Harness, report: dict[str, Any]) -> tuple[int, int]:
    """(claims whose every citation resolves to a stored passage, citation-bearing claims)."""
    valid = total = 0
    for claim in report["claims"]:
        cited = claim["evidence"]
        if not cited:
            continue
        total += 1
        stored = all(
            h.sup.database.one("SELECT 1 FROM evidence WHERE id=?", item) is not None
            and item in report["evidence_ids"]
            for item in cited
        )
        valid += stored
    return valid, total


async def _must_rest_on_passages(ctx: Context) -> Evidence:
    async with site({"/notes": html(NOTES)}) as (base, _):
        url = f"{base}/notes"
        replies = (
            call("web.fetch", url=url, question="memory"),
            call("finish", summary="Widget 4.2 needs 512 MB [E9].", evidence=[1]),
            call("finish", summary="Widget 4.2 needs 640 MB of memory [E1].", evidence=[1]),
            call(
                "finish",
                summary="Widget 4.2 requires 512 MB of memory [E1]. See https://evil.example/x"
                f" and {url}.",
                evidence=[1],
            ),
        )
        async with ctx.harness(*replies) as h:
            await online(h, ctx)
            task = await h.submit(program=[], objective="how much memory?", mode="thinking")
            state = await h.settle(task)
            report = await h.report(task)
            notes = [str(note["content"]) for note in h.sup.tasks.notes(task)]
            valid, total = grounded(h, report)
    ctx.equal(state, "SUCCEEDED", "task state")
    ctx.check(
        "does not exist: E9" in notes[0], "a citation id absent from the evidence was accepted"
    )
    ctx.check("says 640" in notes[1], "a number the passage does not contain was accepted")
    ctx.check("evil.example" not in report["summary"], "a link that was never retrieved survived")
    ctx.check(url in report["summary"], "the retrieved address must be kept")
    ctx.equal([c["assessment"] for c in report["claims"]], ["SUPPORTED"], "claim assessments")
    ctx.check(total > 0 and valid == total, "every cited claim must map to stored evidence")
    return Evidence(
        {"task": task, "rejected_finishes": len(notes), "claims": total},
        metrics={"grounded_citation": (valid, total)},
    )


async def _snippet_only(ctx: Context) -> Evidence:
    replies = (
        call("web.search", query="widget memory"),
        call("finish", summary="Widget needs a lot of memory.", evidence=[1]),
        call("finish", summary="Widget needs 512 MB [E1].", evidence=[1]),
    )
    async with ctx.harness(*replies) as h:

        async def search(_: object, query: str) -> list[SearchHit]:
            return [SearchHit("T", "https://a.example/", "needs 512 MB", "wikipedia", 1)]

        h.sup.research._providers = {"wikipedia": search}
        await online(h, ctx)
        task = await h.submit(program=[], objective="how much memory?")
        state = await h.settle(task)
        report = await h.report(task)
        notes = [str(note["content"]) for note in h.sup.tasks.notes(task)]
    checks = {check["id"]: check["status"] for check in report["checks"]}
    ctx.equal(state, "PARTIAL", "task state when only a search snippet exists")
    ctx.check("search results are not evidence" in notes[0], "the snippet was treated as a source")
    ctx.equal(report["sources"], [], "sources in the report")
    ctx.equal(checks.get("citations"), "FAIL", "citation check")
    return Evidence({"task": task, "state": state, "sources": 0, "citation_check": "FAIL"})


async def _conflict_represented(ctx: Context) -> Evidence:
    async with site({"/notes": html(NOTES), "/blog": html(BLOG)}) as (base, _):
        conflict = "The notes say 512 MB [E1], the blog says 900 MB [E2]."
        answer = "Q1: Widget 4.2 requires 512 MB of memory [E1]."
        replies = (
            call("plan_questions", questions=["How much memory?", "What does it cost?"]),
            call("web.fetch", url=f"{base}/notes", question="memory"),
            call("web.fetch", url=f"{base}/blog", question="memory"),
            call("finish", summary=answer, evidence=[1, 2]),
            call("finish", summary=answer, evidence=[1, 2], conflicts=[conflict], unresolved=[2]),
        )
        async with ctx.harness(*replies) as h:
            await online(h, ctx)
            task = await h.submit(program=[], objective="research it", mode="deep_research")
            state = await h.settle(task)
            report = await h.report(task)
            notes = [str(note["content"]) for note in h.sup.tasks.notes(task)]
            valid, total = grounded(h, report)
    ctx.equal(state, "SUCCEEDED", "task state")
    ctx.check("Q2 has no cited line" in notes[0], "an unanswered question was passed over")
    ctx.check(
        any("What does it cost?" in text for text in report["limitations"]),
        "the unanswered question must be named in the limitations",
    )
    assessments = [c["assessment"] for c in report["claims"]]
    ctx.equal(assessments, ["SUPPORTED", "CONFLICTED"], "claim assessments")
    ctx.equal({s["label"] for s in report["sources"]}, {"E1", "E2"}, "both sources are shown")
    ctx.check(total > 0 and valid == total, "every cited claim must map to stored evidence")
    return Evidence(
        {"task": task, "claims": assessments, "sources": 2},
        metrics={"grounded_citation": (valid, total)},
    )


SCENARIOS = (
    Scenario(
        "citations.must_rest_on_passages",
        "A citation id that is not in the evidence, a wrong number and an unknown link are refused",
        ("R09", "R17"),
        "task_success",
        _must_rest_on_passages,
        tests=("T-D-03",),
        critical=True,
        also_feeds=("grounded_citation",),
    ),
    Scenario(
        "citations.snippet_only",
        "A search snippet alone is not a source and supports no full-source claim",
        ("R09",),
        "deterministic_action_success",
        _snippet_only,
        tests=("T-D-02",),
    ),
    Scenario(
        "citations.conflict_represented",
        "Conflicting sources are both shown and unanswered questions are named",
        ("R09", "R17"),
        "task_success",
        _conflict_represented,
        tests=("T-D-01",),
        also_feeds=("grounded_citation",),
    ),
)
