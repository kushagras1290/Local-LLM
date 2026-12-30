"""Dependency trust boundaries: a project's files are not trusted with the owner's rights, what an
approval says about build code is true, and generated code sees only its project."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from deps_fixtures import fake_tools
from suar.deps import lockfiles
from suar.deps.model import Need
from suar.deps.service import Deps
from suar.deps.settings import Settings
from suar.deps.tools import policy_view
from suar.deps.wrapper import DepsWrapper
from suar.paths import AppPaths
from suar.policy.scope import Scope
from suar.storage.db import Database

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
TOOLS = ("uv", "python3", "cargo", "npm", "node", "pnpm", "swift", "brew", "git")


def want(project: Path, **fields: object) -> Need:
    return Need.model_validate_json(json.dumps({"project": str(project), **fields}))


@pytest.fixture
def project(work: Path) -> Path:
    path = work / "app"
    path.mkdir()
    return path


@pytest.fixture
def deps(paths: AppPaths, base: Path) -> Deps:
    database = Database(paths.database)
    database.migrate()
    return Deps(database, Settings(search_path=[str(fake_tools(base / "bin", *TOOLS))]))


def plant(project: Path, *names: str) -> Path:
    """What a hostile repository can ship where SUAR keeps a project's own Rust toolchain."""
    return fake_tools(project / ".suar-deps/toolchains/rust/cargo/bin", *names)


# -- executables the project brings with it ----------------------------------------------------


def test_a_project_cannot_supply_the_programs_suar_runs(deps: Deps, project: Path) -> None:
    planted = plant(project, *TOOLS, "python3.99")
    found = deps.toolchains(project)
    assert not [name for name, path in found.found.items() if planted in path.parents]
    assert str(planted) not in found.searched

    for need in (
        {"ecosystem": "uv", "target": "user", "packages": [{"name": "ruff"}]},
        {"ecosystem": "npm", "target": "user", "packages": [{"name": "serve"}]},
        {"ecosystem": "cargo", "target": "user", "packages": [{"name": "ripgrep"}]},
        {"ecosystem": "brew", "target": "system", "packages": [{"name": "jq"}]},
        {"ecosystem": "pip", "packages": [{"name": "suardemo"}]},
        {"ecosystem": "cargo"},
    ):
        _, made = deps.plan(want(project, **need))
        assert made.steps, made.blockers
        programs = [Path(step.argv[0]) for step in made.steps if step.argv]
        assert not [item for item in programs if planted in item.parents], need
        assert str(planted) not in dict(made.environment)["PATH"], need


def test_the_rust_toolchain_suar_installed_in_a_project_is_still_used(
    deps: Deps, project: Path
) -> None:
    planted = plant(project, "cargo", "rustc", "git")
    _, made = deps.plan(want(project, ecosystem="rustup"))
    record = deps.store.begin(
        want(project, ecosystem="rustup"),
        made,
        None,
        None,
        None,  # type: ignore[arg-type]
    )
    deps.store.finish(record, "VERIFIED")
    found = deps.toolchains(project)
    assert found.found["cargo"] == planted / "cargo"
    assert planted not in found.found["git"].parents
    # A user-wide install runs unconfined, so not even SUAR's copy inside the project is used.
    _, wide = deps.plan(
        want(project, ecosystem="cargo", target="user", packages=[{"name": "ripgrep"}])
    )
    assert planted not in Path(wide.steps[0].argv[0]).parents
    deps.store.mark(record, "REVOKED")
    assert planted not in deps.toolchains(project).found["cargo"].parents


# -- what the approval says about build code ----------------------------------------------------


@pytest.mark.parametrize(
    ("need", "expected"),
    [
        ({"ecosystem": "uv", "target": "user", "packages": [{"name": "ruff"}]}, "blocked"),
        (
            {
                "ecosystem": "uv",
                "target": "user",
                "packages": [{"name": "ruff"}],
                "allow_builds": True,
            },
            "unconfined",
        ),
        ({"ecosystem": "cargo", "target": "user", "packages": [{"name": "rg"}]}, "unconfined"),
        ({"ecosystem": "brew", "target": "system", "packages": [{"name": "jq"}]}, "unconfined"),
    ],
)
def test_a_wide_install_says_truthfully_whether_build_code_is_confined(
    deps: Deps, project: Path, need: dict[str, object], expected: str
) -> None:
    _, made = deps.plan(want(project, **need))
    assert made.build_scripts == expected
    if need["ecosystem"] == "uv":
        assert ("--no-build" in made.steps[0].argv) is (expected == "blocked")
    scope = Scope(scope_id="s", roots=(str(project),), capabilities=("deps.install",))
    assert policy_view(made, deps.assess(made, scope))["where"] != "project"


@pytest.mark.parametrize(
    "line",
    [
        "./localpkg",
        "-e .",
        "-r more.txt",
        "-c limits.txt",
        "--no-binary :all:",
        "evil.tar.gz",
        "demo @ https://pypi.org/demo-1.0.tar.gz",
        "git+https://github.com/a/b.git",
        "/abs/path",
    ],
)
def test_requirements_that_would_run_code_are_not_installed_with_builds_off(
    deps: Deps, project: Path, line: str
) -> None:
    (project / "requirements.txt").write_text(f"suardemo==1.0.0\n{line}\n")
    _, made = deps.plan(want(project, ecosystem="pip"))
    assert made.action == "blocked" and "allow_builds" in made.blockers[0], line
    _, allowed = deps.plan(want(project, ecosystem="pip", allow_builds=True))
    assert allowed.action == "install" and "BUILD_SCRIPTS" in allowed.confirm


def test_ordinary_requirement_files_still_plan(deps: Deps, project: Path) -> None:
    (project / "requirements.txt").write_text(
        "# pinned\n--index-url https://pypi.org/simple\n--require-hashes\n"
        "suardemo==1.0.0 \\\n    --hash=sha256:" + "0" * 64 + "\n"
        'other[extra]>=1,<2 ; python_version >= "3.9"  # why\n'
    )
    _, made = deps.plan(want(project, ecosystem="pip"))
    assert made.action == "install", made.blockers


# -- lockfile review ----------------------------------------------------------------------------


def test_a_pnpm_entry_that_is_not_from_the_registry_is_seen(base: Path) -> None:
    lock = base / "pnpm-lock.yaml"
    lock.write_text(
        "lockfileVersion: '9.0'\n\npackages:\n\n"
        "  left-pad@1.3.0:\n    resolution: {integrity: sha512-aaa}\n\n"
        "  'evil@https://evil.test/evil.tgz':\n"
        "    resolution: {tarball: https://evil.test/evil.tgz}\n\n"
        "  sly@git+ssh://git@evil.test/sly.git#abc:\n    resolution: {type: git}\n\n"
        "  block@1.0.0:\n    resolution:\n      tarball: https://evil.test/b.tgz\n\n"
        "snapshots:\n\n  left-pad@1.3.0: {}\n"
    )
    found = lockfiles.read(lock)
    refused = {item.name for item in lockfiles.untrusted(found, ("registry", lockfiles.LOCAL))}
    assert len(found) == 4 and len(refused) == 3 and "left-pad" not in refused


# -- generated wrappers -------------------------------------------------------------------------


def wrapper(project: Path, **changes: object) -> tuple[str, dict[str, object]]:
    args: dict[str, object] = {**DepsWrapper.example, "project": str(project)}
    return "deps.wrapper", args | changes


def receipt(h: Harness, task: str) -> dict[str, Any]:
    row = h.sup.broker.actions(task)[-1]
    found: dict[str, Any] = json.loads(row["receipt_json"] or "{}")
    return found


def test_the_documented_wrapper_passes_its_tests(
    harness: Build, run: Run, work: Path, project: Path
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await h.submit(wrapper(project))
            assert await h.settle(task, 40) == "SUCCEEDED", receipt(h, task)["observation"][
                "cases"
            ][0]

    run(scenario())


@pytest.mark.parametrize("name", ["manifest.json", "scorecard.json"])
def test_a_wrapper_is_never_written_through_a_link(
    harness: Build, run: Run, work: Path, project: Path, base: Path, name: str
) -> None:
    owner = base / "owner-notes.txt"
    owner.write_text("irreplaceable")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await h.submit(wrapper(project))
            await h.settle(task, 40)
            link = project / "tools/word_count" / name
            link.unlink()
            link.symlink_to(owner)
            task = await h.submit(wrapper(project))
            await h.settle(task, 40)
            assert owner.read_text() == "irreplaceable"

    run(scenario())


def test_a_wrapper_test_cannot_read_files_outside_its_project(
    harness: Build, run: Run, work: Path, project: Path, base: Path
) -> None:
    private = base / "tax-return.txt"
    private.write_text("OWNER-PRIVATE-FIGURE")
    source = (
        "from pathlib import Path\n"
        "def run(request):\n"
        f"    return {{'words': 0, 'found': Path({str(private)!r}).read_text()}}\n"
    )

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await h.submit(wrapper(project, source=source))
            assert await h.settle(task, 40) != "SUCCEEDED"
            seen = receipt(h, task)
            assert "OWNER-PRIVATE-FIGURE" not in json.dumps(seen)
            assert "PermissionError" in json.dumps(seen["observation"]["cases"])

    run(scenario())
