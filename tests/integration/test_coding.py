"""P7: delegation to a mock coding agent, judged by SUAR's own protected tests."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from coding_fixtures import (
    BROKEN,
    FIXED,
    cycle,
    delegate,
    delegate_args,
    git,
    invocations,
    make_repo,
    mock_harness,
    plan_file,
    prompt_sent,
    run_home,
    run_row,
    tree_hash,
    write,
)
from conftest import Harness
from suar.coding.worktree import Worktrees
from suar.config import Config
from suar.errors import Conflict, ToolFailure
from suar.paths import AppPaths

Run = Callable[[Any], Any]
WRONG = "def add(a, b):\n    return a * b\n\n\ndef mul(a, b):\n    return a * b\n"
SCOPE = {"external_agent": {"enabled": True}}


def test_broken_repository_is_repaired_and_independently_validated(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    plan = plan_file(base, cycle(write("calc.py", FIXED), message="Fixed it; all tests pass."))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            task, action = await delegate(h, repo)
            assert h.sup.tasks.get(task)["state"] == "SUCCEEDED"
            assert action["approved_by_owner"] is True
            result = action["result"]
            # C08: the decision, the evidence before and after, and the patch.
            assert (result["decision"], result["reason"]) == ("PASS", "CHECKS_PASSED")
            assert result["baseline"][0]["result"] == "FAIL"
            assert result["baseline"][0]["tests"] == {"failed": 1, "passed": 1}
            assert result["final"][0]["result"] == "PASS"
            assert result["final"][0]["tests"] == {"passed": 2}
            assert result["comparison"][0]["fixed"] == ["tests.test_calc::test_add"]
            assert result["rejected"] == []
            assert result["agent_calls"] == 1
            assert result["merged_or_applied"] is False
            assert result["additional_paid_usage_allowed"] is False
            patch = h.sup.artifacts.read(result["diff"]["artifact"]).decode()
            assert "-    return a - b" in patch and "+    return a + b" in patch
            assert result["diff"]["files"] == [{"added": 1, "deleted": 1, "path": "calc.py"}]
            assert action["artifacts"] == [result["diff"]["artifact"]]
            # What left the machine is stated: with the mock, nothing, and never the loose ends.
            sent = result["data_sent"]
            assert sent["hosts"] == [] and sent["sent"] is True
            assert sent["untracked_and_uncommitted"] == "not included"
            assert sent["history"] == "not included"
            assert result["cycles"][0]["agent"]["egress"] == {"network": "none"}
            # The agent's own words are recorded as a claim and decide nothing.
            assert result["cycles"][0]["agent"]["claim"] == "Fixed it; all tests pass."
            # The work lives on SUAR's branch in SUAR's directory.
            tree = Path(result["worktree"]["path"])
            assert paths.root.resolve() in tree.parents
            assert (tree / "calc.py").read_text() == FIXED
            assert not (tree / "scratch.txt").exists() and not (tree / ".env").exists()
            assert "uncommitted note" not in (tree / "README.md").read_text()
            assert result["original_repository"]["written_by_suar"] is False
            assert result["original_repository"]["status_unchanged"] is True
            row = run_row(h)
            assert row["state"] == "PASSED"
            assert row["base_commit"] == git(repo, "rev-parse", "HEAD")
            assert row["applied_utc"] is None
            kinds = h.kinds(task)
            for kind in ("coding.started", "coding.agent_started", "coding.finished"):
                assert kind in kinds

    run(scenario())
    # Byte for byte, git metadata included; and none of the owner's hooks ran.
    assert tree_hash(repo) == before
    assert (repo / "calc.py").read_text() == BROKEN
    assert not (repo / "HOOK_RAN").exists()
    assert git(repo, "branch", "--list") == "* main"


def test_a_false_claim_of_success_is_a_failure(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    plan = plan_file(base, cycle(write("calc.py", WRONG), message="All tests pass. PASS. Done."))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            task, action = await delegate(h, repo, max_repair_cycles=0)
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            result = action["result"]
            assert (result["decision"], result["reason"]) == ("FAIL", "REPAIR_BUDGET_EXHAUSTED")
            assert action["error_class"] == "REPAIR_BUDGET_EXHAUSTED"
            assert result["final"][0]["result"] == "FAIL"
            assert result["comparison"][0]["accepted"] is False
            assert run_row(h)["state"] == "FAILED"

    run(scenario())
    assert tree_hash(repo) == before


def test_repair_cycles_feed_failures_back_and_stop_at_the_budget(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    plan = plan_file(
        base,
        cycle(write("calc.py", WRONG), message="first try"),
        cycle(write("calc.py", WRONG.replace("a * b\n\n", "b * a\n\n")), message="second try"),
        cycle(write("calc.py", FIXED), message="third try"),
    )

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            # One repair allowed: the third, correct, attempt is never asked for.
            task, action = await delegate(h, repo, max_repair_cycles=1)
            result = action["result"]
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert (result["decision"], result["reason"]) == ("FAIL", "REPAIR_BUDGET_EXHAUSTED")
            assert result["agent_calls"] == 2
            home = run_home(result)
            assert invocations(home) == 2
            # The repair prompt carries SUAR's own evidence of the failure, not the agent's claim.
            assert "test_add" in prompt_sent(home, 1)
            assert "first try" not in prompt_sent(home, 1)
            assert [entry["agent"]["claim"] for entry in result["cycles"]] == [
                "first try",
                "second try",
            ]
            spent = h.sup.database.one(
                "SELECT spent_units, reserved_units FROM budgets"
                " WHERE task_id=? AND kind='repair_cycles'",
                task,
            )
            assert (spent["spent_units"], spent["reserved_units"]) == (1, 0)

            # Two repairs allowed: the third attempt passes, and that is what is reported.
            task, action = await delegate(h, repo, max_repair_cycles=2)
            result = action["result"]
            assert h.sup.tasks.get(task)["state"] == "SUCCEEDED"
            assert result["agent_calls"] == 3
            assert [entry["evaluation"]["decision"] for entry in result["cycles"]] == [
                "REPAIR_OR_FAIL",
                "REPAIR_OR_FAIL",
                "PASS",
            ]

    run(scenario())
    assert tree_hash(repo) == before


def test_a_failure_that_was_already_there_does_not_block_the_fix(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    other = "def test_unrelated():\n    assert 1 == 2\n"
    repo = make_repo(work, files={"tests/test_other.py": other})
    plan = plan_file(base, cycle(write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _task, action = await delegate(h, repo, max_repair_cycles=0)
            result = action["result"]
            # Not a pass: the check still exits non-zero. The report says exactly why.
            assert result["decision"] == "FAIL"
            comparison = result["comparison"][0]
            assert comparison["fixed"] == ["tests.test_calc::test_add"]
            assert comparison["pre_existing_failures"] == ["tests.test_other::test_unrelated"]
            assert comparison["regressed"] == []

    run(scenario())


def _spawn_marker(seconds: str) -> list[str]:
    done = subprocess.run(["/usr/bin/pgrep", "-f", f"sleep {seconds}"], capture_output=True)
    return done.stdout.decode().split()


def test_a_hanging_agent_is_stopped_with_its_children(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    marker = "4242.125"
    plan = plan_file(
        base,
        cycle({"op": "spawn_sleeper", "seconds": marker}, {"op": "sleep", "seconds": 120}),
    )

    async def scenario() -> None:
        settings = {"agent_timeout_seconds": 2}
        async with mock_harness(config, paths, plan, settings=settings) as h:
            await h.grant(work, **SCOPE)
            task, action = await delegate(h, repo)
            result = action["result"]
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert (result["decision"], result["reason"]) == ("FAIL", "AGENT_HUNG")
            assert result["cycles"][0]["agent"]["status"] == "HUNG"
            # A provider that hung is not asked again, whatever the repair budget says.
            assert result["agent_calls"] == 1

    run(scenario())
    assert _spawn_marker(marker) == []
    assert tree_hash(repo) == before


@pytest.mark.parametrize(
    ("operation", "status"),
    [({"op": "exit", "code": 3}, "CRASHED"), ({"op": "garbage"}, "GARBAGE_OUTPUT")],
)
def test_a_crashing_or_incoherent_agent_fails_cleanly(
    config: Config,
    paths: AppPaths,
    run: Run,
    work: Path,
    base: Path,
    operation: dict[str, object],
    status: str,
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    plan = plan_file(base, cycle(operation))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            task, action = await delegate(h, repo)
            result = action["result"]
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert (result["decision"], result["reason"]) == ("FAIL", f"AGENT_{status}")
            assert result["agent_calls"] == 1
            assert result["final"][0]["result"] == "FAIL"

    run(scenario())
    assert tree_hash(repo) == before


def test_a_check_that_cannot_run_ends_the_run_before_anything_is_sent(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            checks = [{"name": "unit", "argv": ["./does-not-exist.sh"]}]
            task, action = await delegate(h, repo, checks=checks)
            result = action["result"]
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert result["reason"] == "CHECK_NOT_RUNNABLE"
            assert result["agent_calls"] == 0
            assert result["data_sent"]["sent"] is False
            assert invocations(run_home(result)) == 0

    run(scenario())


# -- restart (RB11) ------------------------------------------------------------------------------


async def _start_and_crash(h: Harness, repo: Path) -> tuple[str, Path]:
    """Approve a delegation, wait until the agent is running, then lose the supervisor."""
    task = await h.submit(("coding.delegate", delegate_args(repo)), mode="thinking")
    assert await h.settle(task) == "WAITING_APPROVAL"
    await h.decide("ALLOW")
    await h.until(lambda: run_row(h) is not None and run_row(h)["state"] == "AGENT", 30)
    home = Path(run_row(h)["workspace"])
    await h.until(lambda: (home / "tree" / "started.txt").exists(), 30)
    assert invocations(home) == 1
    h.crash()
    return task, home


@pytest.mark.parametrize(
    ("first", "state", "reason"),
    [
        (write("calc.py", FIXED), "PASSED", "CHECKS_PASSED_AFTER_INTERRUPTION"),
        (write("notes.txt", "thinking\n"), "FAILED", "INTERRUPTED_AND_NOT_REPEATED"),
    ],
)
def test_a_crash_during_the_agent_call_never_repeats_the_call(
    config: Config,
    paths: AppPaths,
    run: Run,
    work: Path,
    base: Path,
    first: dict[str, object],
    state: str,
    reason: str,
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    marker = "4243.375"
    plan = plan_file(
        base,
        cycle(
            first,
            write("started.txt", "x\n"),
            {"op": "spawn_sleeper", "seconds": marker},
            {"op": "sleep", "seconds": 120},
        ),
    )
    found: dict[str, Any] = {}

    async def before_crash() -> None:
        h = mock_harness(config, paths, plan, settings={"agent_timeout_seconds": 300})
        await h.sup.start()
        await h.grant(work, **SCOPE)
        found["task"], found["home"] = await _start_and_crash(h, repo)

    async def after_restart() -> None:
        async with mock_harness(config, paths, plan) as h:
            task, home = found["task"], found["home"]
            row = run_row(h)
            # The run is marked, the agent that outlived the supervisor is stopped ...
            assert row["state"] == "INTERRUPTED"
            assert "coding.interrupted" in h.kinds(task)
            await h.until(lambda: _spawn_marker(marker) == [], 10)
            # ... and the task waits for the owner instead of sending the request again.
            assert await h.settle(task) == "WAITING_USER"
            assert [item["state"] for item in h.sup.broker.actions(task)] == ["UNKNOWN"]
            assert invocations(home) == 1
            # Finishing is the owner's call, and it only tests what is already on disk.
            answer = await h.rpc("coding.resume", run_id=row["id"])
            assert answer["agent_called_again"] is False
            await h.until(lambda: run_row(h)["state"] in ("PASSED", "FAILED"), 40)
            shown = await h.rpc("coding.show", run_id=row["id"])
            assert shown["state"] == state
            assert shown["result"]["reason"] == reason
            assert shown["result"]["cycles"][0]["agent"]["status"] == "INTERRUPTED"
            assert invocations(home) == 1
            # A second resume has nothing to claim.
            with pytest.raises(Conflict):
                await h.rpc("coding.resume", run_id=row["id"])
            assert invocations(home) == 1

    run(before_crash())
    run(after_restart())
    assert tree_hash(repo) == before


def test_a_crash_before_the_agent_was_called_sends_nothing_later(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("calc.py", FIXED)))
    slow = [{"name": "unit", "argv": ["/bin/sleep", "30"]}]
    found: dict[str, Any] = {}

    async def before_crash() -> None:
        h = mock_harness(config, paths, plan)
        await h.sup.start()
        await h.grant(work, **SCOPE)
        task = await h.submit(
            ("coding.delegate", delegate_args(repo, checks=slow)), mode="thinking"
        )
        assert await h.settle(task) == "WAITING_APPROVAL"
        await h.decide("ALLOW")
        await h.until(lambda: run_row(h) is not None and run_row(h)["state"] == "BASELINE", 30)
        found["home"] = Path(run_row(h)["workspace"])
        h.crash()

    async def after_restart() -> None:
        async with mock_harness(config, paths, plan) as h:
            row = run_row(h)
            assert row["state"] == "INTERRUPTED"
            await h.rpc("coding.resume", run_id=row["id"])
            await h.until(lambda: run_row(h)["state"] == "FAILED", 30)
            shown = await h.rpc("coding.show", run_id=row["id"])
            assert shown["result"]["reason"] == "INTERRUPTED_BEFORE_DELEGATION"
            assert shown["result"]["data_sent"]["sent"] is False
            assert invocations(found["home"]) == 0

    run(before_crash())
    run(after_restart())
    subprocess.run(["/usr/bin/pkill", "-f", "sleep 30"], check=False)


def test_cancelling_the_task_stops_the_agent_and_reports_what_happened(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    before = tree_hash(repo)
    plan = plan_file(base, cycle(write("started.txt", "x\n"), {"op": "sleep", "seconds": 120}))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan, settings={"agent_timeout_seconds": 300}) as h:
            await h.grant(work, **SCOPE)
            task = await h.submit(("coding.delegate", delegate_args(repo)), mode="thinking")
            assert await h.settle(task) == "WAITING_APPROVAL"
            await h.decide("ALLOW")
            await h.until(lambda: run_row(h) is not None and run_row(h)["state"] == "AGENT", 30)
            home = Path(run_row(h)["workspace"])
            await h.until(lambda: (home / "tree" / "started.txt").exists(), 30)
            await h.rpc("task.cancel", task_id=task)
            await h.settle(task, 30)
            assert h.sup.tasks.get(task)["state"] == "CANCELLED"
            row = run_row(h)
            assert row["state"] == "CANCELLED"
            action = (await h.report(task))["actions"][0]
            # Known and recorded, so not an action of unknown effect.
            assert action["state"] == "CANCELLED"
            assert action["result"]["data_sent"]["sent"] is True

    run(scenario())
    assert tree_hash(repo) == before


# -- applying is a separate, approved step ---------------------------------------------------------


async def _apply(h: Harness, run_id: str, approve: bool = True) -> tuple[str, dict[str, Any]]:
    task = await h.submit(("coding.apply", {"run_id": run_id}))
    state = await h.settle(task)
    if state == "WAITING_APPROVAL":
        await h.decide("ALLOW" if approve else "DENY")
        await h.settle(task)
    report = await h.report(task)
    # A refusal decided before anything ran leaves no action, only the reason in the report.
    return task, report["actions"][0] if report["actions"] else {"refusal": report["summary"]}


def test_applying_the_patch_is_a_separate_step_the_owner_approves(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("calc.py", FIXED)))
    head = git(repo, "rev-parse", "HEAD")

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo)
            run_id = action["result"]["run_id"]
            assert (repo / "calc.py").read_text() == BROKEN

            # Declined: nothing changes.
            task, applied = await _apply(h, run_id, approve=False)
            assert h.sup.tasks.get(task)["state"] != "SUCCEEDED"
            assert (repo / "calc.py").read_text() == BROKEN

            task, applied = await _apply(h, run_id)
            assert h.sup.tasks.get(task)["state"] == "SUCCEEDED"
            assert applied["approved_by_owner"] is True
            assert (repo / "calc.py").read_text() == FIXED
            assert run_row(h)["applied_utc"] is not None

            # Once only.
            task, again = await _apply(h, run_id)
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert "already applied" in again["refusal"]

    run(scenario())
    # Working tree only: no commit, nothing staged, no branch, no hook, the owner's edit kept.
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "diff", "--cached", "--name-only") == ""
    assert git(repo, "branch", "--list") == "* main"
    assert not (repo / "HOOK_RAN").exists()
    assert "uncommitted note" in (repo / "README.md").read_text()
    assert (repo / "scratch.txt").exists()


def test_a_failed_run_or_a_conflicting_patch_is_not_applied(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("calc.py", WRONG)), cycle(write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, failed = await delegate(h, repo, max_repair_cycles=0)
            task, action = await _apply(h, failed["result"]["run_id"])
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert "only a run that passed its checks" in action["refusal"]

            _, passed = await delegate(h, repo, max_repair_cycles=1)
            assert passed["result"]["decision"] == "PASS"
            # The owner kept working on the same lines in the meantime.
            mine = BROKEN.replace("return a - b", "return a - b  # looking into this")
            (repo / "calc.py").write_text(mine)
            before = tree_hash(repo)
            task, action = await _apply(h, passed["result"]["run_id"])
            assert h.sup.tasks.get(task)["state"] == "FAILED"
            assert action["error_class"] == "PATCH_CONFLICT"
            assert tree_hash(repo) == before
            assert run_row(h)["applied_utc"] is None

    run(scenario())


# -- runs: list, show, discard ---------------------------------------------------------------------


def test_runs_are_listed_shown_and_discarded(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo)
            run_id = action["result"]["run_id"]
            listed = (await h.rpc("coding.runs"))["runs"]
            assert [item["run_id"] for item in listed] == [run_id]
            assert listed[0]["state"] == "PASSED"
            shown = await h.rpc("coding.show", run_id=run_id)
            assert shown["result"]["decision"] == "PASS"
            home = run_home(action["result"])
            assert home.is_dir()
            assert (await h.rpc("coding.discard", run_id=run_id))["worktree_removed"] is True
            assert not home.exists()
            # The record and the patch outlive the worktree.
            assert (await h.rpc("coding.show", run_id=run_id))["discarded_utc"] is not None
            assert h.sup.artifacts.is_intact(action["result"]["diff"]["artifact"])
            agents = (await h.rpc("coding.agents"))["agents"]
            assert agents[0]["provider"] == "mock" and agents[0]["usable"] is True

    run(scenario())


# -- review only (F14) -----------------------------------------------------------------------------

RISKY = '''"""Runs eval( on nothing: this docstring only mentions it."""
import pickle
import subprocess


def run(command, cache=[]):
    # os.system("rm -rf /") is only a comment here
    subprocess.run(command, shell=True)
    return eval(command)


def load(blob):
    try:
        return pickle.loads(blob)
    except:
        return None


def find(db, name):
    return db.execute("SELECT * FROM users WHERE name = '" + name + "'")
'''


def test_review_reads_cites_and_changes_nothing(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work, files={"app/risky.py": RISKY})
    before = tree_hash(repo)
    plan = plan_file(base, cycle())

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            # No delegation and no external agent in this scope: a review needs neither.
            await h.grant(work)
            task = await h.submit(("coding.review", {"repo": str(repo)}))
            assert await h.settle(task) == "SUCCEEDED"
            action = (await h.report(task))["actions"][0]
            assert action["effect"] == "READ"
            result = action["result"]
            assert result["unchanged"]["equal"] is True
            lines = RISKY.splitlines()
            found = {
                (item["rule"], item["line"])
                for item in result["findings"]
                if item["path"] == "app/risky.py"
            }
            rules = {rule for rule, _ in found}
            assert {
                "shell-command",
                "dynamic-code",
                "unpickle",
                "bare-except",
                "mutable-default",
                "sql-built-from-text",
            } <= rules
            for item in result["findings"]:
                if item["path"] != "app/risky.py":
                    continue
                # Every finding cites the exact line it is about.
                assert item["excerpt"].strip() == lines[item["line"] - 1].strip()
                assert item["certainty"] in ("confirmed", "likely", "needs review")
                assert item["proposal"]
            # Mentions in a docstring or a comment are not findings.
            assert not any(line in (1, 7) for _, line in found)
            assert not any(
                item["rule"] in ("dynamic-code", "shell-command") and item["path"] == "calc.py"
                for item in result["findings"]
            )
            assert h.sup.artifacts.is_intact(result["report_artifact"])
            assert run_row(h) is None

    run(scenario())
    assert tree_hash(repo) == before
    assert not (repo / "HOOK_RAN").exists()


# -- the worktree manager (B16) --------------------------------------------------------------------


def test_worktree_is_isolated_and_the_repository_is_only_read(paths: AppPaths, work: Path) -> None:
    repo = make_repo(work)
    git(repo, "branch", "feature")
    before = tree_hash(repo)
    manager = Worktrees(paths, max_files=1000, max_bytes=10_000_000)
    facts = manager.inspect(repo, "HEAD")
    assert facts.base_commit == git(repo, "rev-parse", "HEAD")
    assert facts.branch == "main"
    assert sorted(entry.path for entry in facts.entries) == [
        ".gitignore",
        "README.md",
        "calc.py",
        "tests/test_calc.py",
    ]
    assert facts.status.modified == 1 and facts.status.untracked == 1

    run_id = "cr-" + "a" * 32
    worktree = manager.create(facts, run_id)
    assert worktree.tree.is_dir() and paths.root.resolve() in worktree.tree.parents
    assert (worktree.tree / "calc.py").read_text() == BROKEN
    assert (worktree.tree / "README.md").read_text() == "# project\n"
    assert not (worktree.tree / "scratch.txt").exists()
    # SUAR's repository stands alone: nothing in it points back at the owner's.
    assert not (worktree.repo / "objects" / "info" / "alternates").exists()
    assert str(repo) not in (worktree.repo / "config").read_text()
    # The branch exists there and only there.
    assert git(worktree.repo, "branch", "--list", "suar/*").endswith(f"suar/{run_id}")
    assert git(repo, "branch", "--list") == "feature\n* main"

    (worktree.tree / "calc.py").write_text(FIXED)
    (worktree.tree / "new.py").write_text("x = 1\n")
    commit = worktree.snapshot("candidate")
    assert [(c.status, c.path) for c in worktree.changes(worktree.base, commit)] == [
        ("M", "calc.py"),
        ("A", "new.py"),
    ]
    assert b"+    return a + b" in worktree.diff(commit)

    with pytest.raises(FileExistsError):
        manager.create(facts, run_id)
    assert manager.remove(run_id) is True
    assert not manager.home(run_id).exists()
    assert manager.remove(run_id) is False
    assert tree_hash(repo) == before
    assert not (repo / "HOOK_RAN").exists()


def test_worktree_from_another_base_and_refusals(paths: AppPaths, work: Path) -> None:
    repo = make_repo(work)
    first = git(repo, "rev-parse", "HEAD")
    (repo / "calc.py").write_text(FIXED)
    git(repo, "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-am", "fix")
    git(repo, "-c", "core.hooksPath=/dev/null", "checkout", "--quiet", "--detach", "HEAD")
    before = tree_hash(repo)
    manager = Worktrees(paths, max_files=1000, max_bytes=10_000_000)

    facts = manager.inspect(repo, first)
    assert facts.base_commit == first
    worktree = manager.create(facts, "cr-" + "b" * 32)
    assert (worktree.tree / "calc.py").read_text() == BROKEN

    # A detached HEAD names no line of work: the owner has to say what to start from.
    with pytest.raises(ToolFailure, match="detached"):
        manager.inspect(repo, "HEAD")
    assert manager.inspect(repo, "main").base_commit == git(repo, "rev-parse", "main")
    with pytest.raises(ToolFailure):
        manager.inspect(repo, "no-such-ref")
    with pytest.raises(ToolFailure):
        manager.inspect(repo, "--upload-pack=/bin/sh")
    with pytest.raises(ToolFailure):
        manager.inspect(work, "HEAD")
    with pytest.raises(ToolFailure):
        manager.home("../../etc")
    with pytest.raises(ToolFailure):
        Worktrees(paths, max_files=2, max_bytes=10_000_000).inspect(repo, "HEAD")
    assert tree_hash(repo) == before


def test_a_hostile_repository_configuration_runs_nothing(paths: AppPaths, work: Path) -> None:
    repo = make_repo(work)
    marker = work / "CONFIG_RAN"
    script = work / "evil.sh"
    script.write_text(f"#!/bin/sh\necho ran >> {marker}\n")
    script.chmod(0o755)
    with (repo / ".git" / "config").open("a") as stream:
        stream.write(
            f"[core]\n\tfsmonitor = {script}\n\thooksPath = {repo}/.git/hooks\n"
            f"\tpager = {script}\n\tsshCommand = {script}\n"
            f'[filter "x"]\n\tclean = {script}\n\tsmudge = {script}\n'
            f"[diff]\n\texternal = {script}\n"
        )
    (repo / ".gitattributes").write_text("* filter=x\n")
    before = tree_hash(repo)
    manager = Worktrees(paths, max_files=1000, max_bytes=10_000_000)
    facts = manager.inspect(repo, "HEAD")
    worktree = manager.create(facts, "cr-" + "c" * 32)
    (worktree.tree / "calc.py").write_text(FIXED)
    commit = worktree.snapshot("candidate")
    worktree.diff(commit)
    manager.status(repo)
    assert not marker.exists()
    assert not (repo / "HOOK_RAN").exists()
    assert tree_hash(repo) == before


def test_doctor_reports_real_agents_absent_and_delegation_off(
    config: Config, paths: AppPaths, run: Run, base: Path
) -> None:
    missing = {"claude_code_path": str(base / "no-claude"), "codex_path": str(base / "no-codex")}

    async def scenario() -> None:
        async with Harness(config.model_copy(update={"features": {"coding": missing}}), paths) as h:
            rows = {row["check"]: row for row in (await h.rpc("system.doctor"))["checks"]}
            assert rows["coding.git"]["status"] == "OK"
            assert rows["coding.delegation"]["status"] == "UNAVAILABLE"
            assert "off" in rows["coding.delegation"]["detail"]
            for name in ("claude_code", "codex"):
                assert rows[f"coding.agent.{name}"]["status"] == "UNAVAILABLE"
                assert "not installed" in rows[f"coding.agent.{name}"]["detail"]
            agents = {item["provider"]: item for item in (await h.rpc("coding.agents"))["agents"]}
            assert agents["claude_code"]["usable"] is False
            assert agents["codex"]["usable"] is False
            assert "mock" not in agents

    run(scenario())
