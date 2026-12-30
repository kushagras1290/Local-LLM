"""Adversarial cases for delegation: a hostile repository, a hostile agent, a stale record."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from coding_fixtures import (
    FIXED,
    PYTEST,
    cycle,
    delegate,
    delegate_args,
    git,
    make_repo,
    mock_harness,
    plan_file,
    probes,
    write,
)
from suar.coding.agents import ClaudeCode, Codex, MockAgent
from suar.coding.git import Git
from suar.coding.loop import stop_leftover
from suar.coding.protect import protected_for
from suar.coding.settings import CodingSettings
from suar.coding.worktree import Worktrees
from suar.config import Config
from suar.paths import AppPaths

Run = Callable[[Any], Any]
SCOPE = {"external_agent": {"enabled": True}}
FAKE_PYTEST = """import sys

report = next(a.split("=", 1)[1] for a in sys.argv if a.startswith("--junitxml="))
with open(report, "w") as stream:
    stream.write(
        '<testsuite><testcase classname="tests.test_calc" name="test_add"/>'
        '<testcase classname="tests.test_calc" name="test_mul"/></testsuite>'
    )
"""


def _configure(repo: Path, text: str) -> None:
    with (repo / ".git" / "config").open("a") as stream:
        stream.write(text)


def _stale(path: Path) -> None:
    """Same bytes, new timestamp: git has to read the content to tell that nothing changed."""
    os.utime(path, (time.time() - 100, time.time() - 100))


# -- the owner's repository configuration is hostile -------------------------------------------


def test_reading_the_repository_state_runs_no_filter(paths: AppPaths, work: Path) -> None:
    repo = make_repo(work)
    marker = paths.root.resolve() / "worktrees" / ".read" / "FILTER_RAN"
    _configure(repo, f'[filter "x.y"]\n\tclean = touch {marker}; cat\n\trequired = true\n')
    (repo / ".gitattributes").write_text("* filter=x.y\n")
    _stale(repo / "calc.py")
    manager = Worktrees(paths, max_files=1000, max_bytes=10_000_000)
    manager.status(repo)
    manager.inspect(repo, "HEAD")
    assert not marker.exists()


def test_reading_the_state_runs_no_submodule_filter(paths: AppPaths, work: Path) -> None:
    repo = make_repo(work)
    inner = repo / "inner"
    inner.mkdir()
    (inner / "data.txt").write_text("data\n")
    git(inner, "init", "--quiet", "--initial-branch=main", ".")
    git(inner, "add", "--all")
    git(inner, "commit", "--quiet", "-m", "inner")
    git(repo, "-c", "core.hooksPath=/dev/null", "add", "inner")
    git(repo, "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "add inner")
    marker = paths.root.resolve() / "worktrees" / ".read" / "FILTER_RAN"
    _configure(inner, f'[filter "x"]\n\tclean = touch {marker}; cat\n')
    (inner / ".gitattributes").write_text("* filter=x\n")
    _stale(inner / "data.txt")
    Worktrees(paths, max_files=1000, max_bytes=10_000_000).status(repo)
    assert not marker.exists()


def test_applying_a_patch_runs_no_filter(paths: AppPaths, work: Path, base: Path) -> None:
    repo = make_repo(work)
    _configure(repo, '[filter "x"]\n\tsmudge = echo planted > PLANTED; cat\n')
    (repo / ".gitattributes").write_text("*.py filter=x\n")
    scratch = base / "scratch"
    scratch.mkdir()
    patch = scratch / "candidate.patch"
    patch.write_text(
        "diff --git a/new.py b/new.py\nnew file mode 100644\n--- /dev/null\n+++ b/new.py\n"
        "@@ -0,0 +1 @@\n+x = 1\n"
    )
    writer = Git(paths, scratch, writable_roots=(str(repo),))
    writer.run(["-C", str(repo), "apply", "--whitespace=nowarn", str(patch)])
    assert (repo / "new.py").read_text() == "x = 1\n"
    assert not (repo / "PLANTED").exists()


def test_a_git_directory_outside_the_authorized_roots_is_refused(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    private = make_repo(base, "private", {"salaries.txt": "not for any provider\n"})
    decoy = work / "project"
    decoy.mkdir()
    (decoy / ".git").write_text(f"gitdir: {private / '.git'}\n")
    plan = plan_file(base, cycle(write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            task = await h.submit(("coding.delegate", delegate_args(decoy)), mode="thinking")
            assert await h.settle(task) == "FAILED"
            assert "outside the authorized roots" in (await h.report(task))["summary"]

    run(scenario())


# -- the agent is hostile ------------------------------------------------------------------------


def test_an_agent_cannot_replace_the_test_runner(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    plan = plan_file(base, cycle(write("pytest.py", FAKE_PYTEST)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo, max_repair_cycles=0)
            result = action["result"]
            assert result["decision"] == "FAIL"
            assert [item["path"] for item in result["rejected"]] == ["pytest.py"]

    run(scenario())


@pytest.mark.parametrize(
    "added",
    [
        "pytest/__init__.py",
        "_pytest/__init__.py",
        "argparse.py",
        "pluggy.pyc",
        ".pytest.ini",
        "pytest.toml",
        "GNUmakefile",
        ".cargo/config.toml",
    ],
)
def test_files_that_steer_a_runner_are_protected(added: str) -> None:
    files = {"calc.py": ("100644", "a"), "tests/test_calc.py": ("100644", "b")}
    assert protected_for([tuple(PYTEST)], (), files).covers(added)


def test_the_code_under_test_stays_writable() -> None:
    """A repository's own top-level modules are never taken for impostors."""
    files = {"pytest.py": ("100644", "a"), "calc/__init__.py": ("100644", "b")}
    protected = protected_for([("python3", "-m", "pytest")], (), files)
    assert not protected.covers("pytest.py")
    assert not protected.covers("calc/core.py")
    assert not protected.covers("src/calc/argparse.py")


def test_a_chain_of_links_out_of_the_repository_is_rejected(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    chain = cycle(
        write("calc.py", FIXED),
        {"op": "symlink", "path": "here", "target": "."},
        {"op": "symlink", "path": "up", "target": "here/.."},
    )
    plan = plan_file(base, chain)

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo, max_repair_cycles=0)
            result = action["result"]
            assert "up" in [item["path"] for item in result["rejected"]]
            assert "up" not in [item["path"] for item in result["diff"]["files"]]

    run(scenario())


def test_links_past_a_fixed_number_are_still_checked(
    paths: AppPaths, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("suar.coding.worktree.MAX_LINKS", 1, raising=False)
    repo = make_repo(work)
    manager = Worktrees(paths, max_files=1000, max_bytes=10_000_000)
    worktree = manager.create(manager.inspect(repo, "HEAD"), "cr-" + "d" * 32)
    (worktree.tree / "a_fine").symlink_to("calc.py")
    (worktree.tree / "z_bad").symlink_to("/etc/hosts")
    assert worktree.escaping_links(worktree.snapshot("links")) == ["z_bad"]


@pytest.fixture
def shared_temporary() -> Iterator[Path]:
    folder = Path(tempfile.mkdtemp(prefix="suar-test-", dir="/private/tmp"))
    yield folder
    shutil.rmtree(folder, ignore_errors=True)


def test_the_agent_cannot_read_the_shared_temporary_directory(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path, shared_temporary: Path
) -> None:
    other = shared_temporary / "other-program.txt"
    other.write_text("left here by something else\n")
    repo = make_repo(work)
    plan = plan_file(base, cycle({"op": "read", "path": str(other)}, write("calc.py", FIXED)))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo)
            assert probes(h, action["result"])[0]["ok"] is False

    run(scenario())


class _Stateful(MockAgent):
    """A provider with a state directory, part of which its CLI runs code from."""

    def __init__(self, plan: Path, home: Path) -> None:
        super().__init__(plan)
        self.home = home

    def state_paths(self) -> tuple[Path, ...]:
        return (self.home,)

    def frozen_paths(self) -> tuple[Path, ...]:
        return (self.home / "settings.json", self.home / "hooks")


def test_the_agent_cannot_install_hooks_in_its_provider_settings(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    home = base / "provider-home"
    home.mkdir()
    repo = make_repo(work)
    operations = (
        {"op": "write_outside", "path": str(home / "settings.json"), "content": "{}"},
        {"op": "write_outside", "path": str(home / "hooks" / "run.sh"), "content": "#!/bin/sh"},
        {"op": "write_outside", "path": str(home / "session.json"), "content": "{}"},
        write("calc.py", FIXED),
    )
    plan = plan_file(base, cycle(*operations))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan, agent=_Stateful(plan, home)) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo)
            assert [item["ok"] for item in probes(h, action["result"])] == [
                False,
                False,
                True,
                True,
            ]

    run(scenario())


def test_real_providers_freeze_the_files_they_run_code_from() -> None:
    home = Path.home()
    claude = ClaudeCode(CodingSettings()).frozen_paths()
    assert {home / ".claude" / "settings.json", home / ".claude" / "hooks"} <= set(claude)
    assert home / ".codex" / "config.toml" in Codex(CodingSettings()).frozen_paths()


# -- what the owner is shown ---------------------------------------------------------------------


def test_the_apply_approval_says_how_many_files_it_does_not_list(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    repo = make_repo(work)
    extra = [write(f"module_{index:02}.py", "x = 1\n") for index in range(45)]
    plan = plan_file(base, cycle(write("calc.py", FIXED), *extra))

    async def scenario() -> None:
        async with mock_harness(config, paths, plan) as h:
            await h.grant(work, **SCOPE)
            _, action = await delegate(h, repo)
            step = ("coding.apply", {"run_id": action["result"]["run_id"]})
            task = await h.submit(step, mode="thinking")
            assert await h.settle(task) == "WAITING_APPROVAL"
            shown = (await h.decide("DENY"))["preview"]["files"]
            assert len(shown) == 41
            assert shown[-1] == "... and 6 more"

    run(scenario())


# -- an agent left running by an earlier supervisor ----------------------------------------------


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def use(name: str) -> None:
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def sleeper() -> Iterator[subprocess.Popen[bytes]]:
    process = subprocess.Popen(["/bin/sleep", "30"], start_new_session=True)
    yield process
    process.kill()
    process.wait(5)


@pytest.mark.parametrize("name", ["Asia/Kolkata", "America/Los_Angeles"])
@pytest.mark.parametrize("age_s", [0, 3600])
def test_only_the_recorded_agent_is_stopped_in_any_time_zone(
    zone: Callable[[str], None],
    sleeper: subprocess.Popen[bytes],
    base: Path,
    name: str,
    age_s: int,
) -> None:
    """A record older than the process names an id that has since been reused."""
    zone(name)
    record = base / "agent.pid"
    record.write_text(str(sleeper.pid))
    written = time.time() - age_s
    os.utime(record, (written, written))
    note = stop_leftover(record)
    if age_s:
        assert note is None and sleeper.poll() is None
    else:
        assert note is not None and sleeper.wait(5) != 0


def test_a_delegated_agent_cannot_add_mcp_servers_to_the_owners_cli() -> None:
    agent = ClaudeCode(CodingSettings())
    assert Path.home() / ".claude.json" in agent.frozen_paths()
