"""P6-02/P6-04: plan, install, verify and reuse dependencies through a real supervisor.

The proven end-to-end path is uv against a folder of wheels: no network, a project-local
virtualenv, a lockfile and a verified import. Cargo runs against the installed toolchain when
there is one. No test reaches a live registry.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from deps_fixtures import build_wheel, fake_tools
from suar.adapters.shell import trusted_directories
from suar.config import Config
from suar.deps.model import DepsFailure, Need
from suar.deps.probe import discover
from suar.deps.service import Deps
from suar.deps.settings import Settings
from suar.errors import ConfigError
from suar.paths import AppPaths
from suar.storage.db import Database

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
HAS_UV = shutil.which("uv", path=":".join(trusted_directories())) is not None
HAS_CARGO = shutil.which("cargo", path=":".join(trusted_directories())) is not None
needs_uv = pytest.mark.skipif(not HAS_UV, reason="uv is not installed")
needs_cargo = pytest.mark.skipif(not HAS_CARGO, reason="cargo is not installed")
GREET = "def greet():\n    return 'hello'\n"


def want(project: Path, **fields: object) -> Need:
    """A need as a tool call would deliver it: from JSON, strictly validated."""
    return Need.model_validate_json(json.dumps({"project": str(project), **fields}))


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def index(base: Path) -> Path:
    folder = base / "index"
    build_wheel(folder, "suardemo", "1.0.0", GREET)
    return folder


@pytest.fixture
def project(work: Path) -> Path:
    path = work / "app"
    path.mkdir()
    return path


@pytest.fixture
def chosen(config: Config, index: Path) -> Config:
    return config.model_copy(update={"features": {"deps": {"registries": {"uv": [str(index)]}}}})


def demo(project: Path, index: Path, **extra: object) -> dict[str, object]:
    return {
        "project": str(project),
        "ecosystem": "uv",
        "registry": str(index),
        "packages": [{"name": "suardemo", "constraint": ">=1,<2", "reason": "demo"}],
        **extra,
    }


async def plan(h: Harness, need: dict[str, object]) -> dict[str, Any]:
    return await h.rpc("deps.plan", need=need, scope_id="s")


async def install(h: Harness, plan_id: str, seconds: float = 40) -> tuple[str, dict[str, Any]]:
    task = await h.submit(("deps.install", {"plan_id": plan_id}), mode="thinking")
    state = await h.settle(task, seconds)
    return task, {"state": state, **receipt(h, task)}


def receipt(h: Harness, task: str) -> dict[str, Any]:
    row = h.sup.broker.actions(task)[-1]
    found: dict[str, Any] = json.loads(row["receipt_json"] or "{}")
    return {"action": row["state"], **found}


@pytest.fixture
def deps(paths: AppPaths, base: Path) -> Deps:
    database = Database(paths.database)
    database.migrate()
    tools = fake_tools(
        base / "bin", "uv", "python3", "cargo", "npm", "node", "pnpm", "swift", "brew"
    )
    return Deps(database, Settings(search_path=[str(tools)]))


# -- plans as data -------------------------------------------------------------------------------


def test_a_plan_is_deterministic_data(deps: Deps, project: Path) -> None:
    serde = {"name": "serde", "constraint": "1", "reason": "JSON model", "features": ["derive"]}
    need = want(project, ecosystem="cargo", packages=[serde])
    _, first = deps.plan(need)
    _, second = deps.plan(need)
    body = first.as_dict()
    assert body == second.as_dict() and first.plan_id == second.plan_id
    assert json.loads(json.dumps(body)) == body
    # The C07 contract.
    assert body["ecosystem"] == "cargo" and body["target"] == "project"
    assert body["lockfile"] == "Cargo.lock" and body["global_changes"] is False
    assert body["cost_limit_minor"] == 0 and "restore" in str(body["rollback"])
    assert body["required"][0] == {  # type: ignore[index]
        "name": "serde",
        "constraint": "1",
        "reason": "JSON model",
        "features": ["derive"],
    }
    cargo = str(deps.toolchains(project).get("cargo"))
    assert [step.argv for step in first.steps] == [
        (cargo, "init", "--vcs", "none", "--name", "app"),
        (cargo, "add", "serde@1", "--features", "derive"),
        (cargo, "fetch"),
        (cargo, "check", "--locked", "--offline"),
    ]
    assert body["verification"] == [[cargo, "check", "--locked", "--offline"]]
    assert first.hosts == ("index.crates.io", "static.crates.io")
    # Downloads land in the project, not in ~/.cargo.
    assert dict(first.environment)["CARGO_HOME"].startswith(str(project))


def test_a_plan_follows_the_files_it_was_derived_from(deps: Deps, project: Path) -> None:
    need = want(project, ecosystem="cargo")
    _, before = deps.plan(need)
    (project / "Cargo.toml").write_text('[package]\nname = "app"\nversion = "0.1.0"\n')
    _, after = deps.plan(need)
    assert before.plan_id != after.plan_id
    assert [step.id for step in after.steps] == ["fetch", "verify-check"]


def test_every_ecosystem_plans_with_its_documented_commands(deps: Deps, project: Path) -> None:
    (project / "package.json").write_text("{}")
    (project / "Package.swift").write_text("// swift-tools-version:6.0\n")
    left = {"name": "left-pad", "constraint": "^1.3.0"}

    def commands(**need: Any) -> list[list[str]]:
        _, made = deps.plan(want(project, **need))
        assert made.action == "install", made.blockers
        return [[Path(step.argv[0]).name, *step.argv[1:]] for step in made.steps]

    npm = commands(ecosystem="npm", packages=[left])
    assert npm[0][:4] == ["npm", "install", "--package-lock-only", "--ignore-scripts"]
    assert npm[0][-1] == "left-pad@^1.3.0" and npm[1][:3] == ["npm", "ci", "--ignore-scripts"]
    assert npm[2][0] == "node" and npm[2][-1] == "left-pad"
    pnpm = commands(ecosystem="pnpm", packages=[left])
    assert pnpm[0][:4] == ["pnpm", "add", "--lockfile-only", "--ignore-scripts"]
    assert pnpm[1][:3] == ["pnpm", "install", "--frozen-lockfile"]
    url = "https://github.com/apple/swift-argument-parser"
    swift = commands(ecosystem="swiftpm", packages=[{"name": url, "constraint": "1.5.0"}])
    assert swift[0][-4:] == ["add-dependency", url, "--from", "1.5.0"]
    assert swift[1][-1] == "resolve" and swift[2][1] == "build"
    assert swift[2][-1] == "--disable-automatic-resolution"
    pip = commands(ecosystem="pip", packages=[{"name": "suardemo", "constraint": "==1.0.0"}])
    assert pip[0][1:] == ["-m", "venv", ".venv"]
    assert pip[1][1:4] == ["-m", "pip", "lock"] and "pylock.toml" in pip[1]
    assert pip[2][1:4] == ["-m", "pip", "install"] and pip[2][-2:] == ["-r", "pylock.toml"]
    brew = commands(ecosystem="brew", target="system", packages=[{"name": "jq"}])
    assert brew[0] == ["brew", "install", "--formula", "jq"]
    uv = commands(ecosystem="uv", packages=[{"name": "pypdf", "constraint": ">=6,<7"}])
    assert uv[0][:3] == ["uv", "init", "--bare"]
    assert uv[1][:3] == ["uv", "add", "--no-sync"] and "--no-build" in uv[1]
    assert uv[2][:3] == ["uv", "sync", "--locked"]


def test_rust_inside_the_project_is_planned_without_a_shell(deps: Deps, project: Path) -> None:
    _, made = deps.plan(want(project, ecosystem="rustup"))
    download = made.steps[0].download
    assert download is not None and download.sha256_url == download.url + ".sha256"
    assert download.url.startswith("https://static.rust-lang.org/rustup/dist/")
    installer = made.steps[1].argv
    assert installer[0] == download.destination and "--no-modify-path" in installer
    assert installer[installer.index("--profile") + 1] == "minimal"
    homes = dict(made.environment)
    root = str(project / ".suar-deps/toolchains/rust")
    assert homes["RUSTUP_HOME"] == f"{root}/rustup" and homes["CARGO_HOME"] == f"{root}/cargo"
    assert made.writes == (str(project),) and made.confirm == ("TOOLCHAIN_INSTALL",)
    assert not any(Path(step.argv[0]).name in ("sh", "bash", "curl") for step in made.steps[1:])
    _, wide = deps.plan(want(project, ecosystem="rustup", target="user"))
    assert wide.action == "blocked" and "run rustup yourself" in wide.blockers[0]


def test_a_missing_toolchain_blocks_the_plan_and_says_what_to_do(
    paths: AppPaths, base: Path, project: Path
) -> None:
    database = Database(paths.database)
    database.migrate()
    empty = Deps(database, Settings(search_path=[str(fake_tools(base / "none"))]))
    assert discover(project, (str(base / "none"),)).found == {}
    for ecosystem, hint in (("cargo", "rustup"), ("pnpm", "yourself"), ("uv", "pip")):
        _, made = empty.plan(want(project, ecosystem=ecosystem))
        assert made.action == "blocked" and made.steps == ()
        assert made.blockers[0].startswith("MISSING_TOOLCHAIN") and hint in made.blockers[0]
    _, brew = empty.plan(
        want(project, ecosystem="brew", target="system", packages=[{"name": "jq"}])
    )
    # Homebrew's own installer is a remote script that wants sudo: never planned.
    assert brew.action == "blocked" and "remote shell script" in brew.blockers[0]


def test_bad_names_and_constraints_never_reach_a_command_line(deps: Deps, project: Path) -> None:
    for name in ("--index-url=https://evil.example", "a b", "x;rm -rf ~", "../up", "-e"):
        with pytest.raises(DepsFailure):
            deps.plan(want(project, ecosystem="uv", packages=[{"name": name}]))
    with pytest.raises(DepsFailure, match="constraint"):
        deps.plan(want(project, ecosystem="uv", packages=[{"name": "x", "constraint": "1 -x"}]))
    for bad in ("$(id)", "1;id", "`id`", "1|sh"):
        with pytest.raises(ValueError):
            want(project, packages=[{"name": "x", "constraint": bad}])


def test_settings_are_validated_at_startup(config: Config, paths: AppPaths, base: Path) -> None:
    wrong = config.model_copy(update={"features": {"deps": {"step_timeout_seconds": 0}}})
    with pytest.raises(ConfigError, match=r"features\.deps\.step_timeout_seconds"):
        Harness(wrong, paths)
    inside = config.model_copy(update={"features": {"deps": {"cache_dir": str(paths.root)}}})
    with pytest.raises(ConfigError, match="overlap"):
        Harness(inside, paths)


# -- the proven end-to-end path: uv, project-local, lockfile, verified import, reuse ---------------


@needs_uv
def test_install_verify_record_and_reuse(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            made = await plan(h, demo(project, index))
            assert made["policy"] == {
                "effect": "REVERSIBLE",
                "where": "project",
                "refused": [],
                "needs_approval": [],
                "network": False,
            }
            task, result = await install(h, made["plan"]["plan_id"])
            assert result["state"] == "SUCCEEDED" and "approval.requested" not in h.kinds(task)
            seen = result["observation"]
            assert [step["step"] for step in seen["steps"]] == [
                "init",
                "resolve",
                "install",
                "verify-suardemo",
            ]
            assert seen["steps"][-1]["output"] == "suardemo 1.0.0 imported suardemo"
            # A real environment, a real lockfile, and nothing outside the project.
            assert (project / ".venv/pyvenv.cfg").is_file() and (project / "uv.lock").is_file()
            assert "suardemo>=1,<2" in (project / "pyproject.toml").read_text()
            proof = seen["provenance"]
            assert proof["lock_sha256_before"] is None
            assert proof["lock_sha256_after"] == sha(project / "uv.lock")
            added = {item["name"]: item for item in proof["packages_added"]}
            assert added["suardemo"]["version"] == "1.0.0"
            assert added["suardemo"]["source"] == f"registry+{index}"
            inventory = h.sup.artifacts.read(proof["inventory_artifact"], offset=0, limit=10**6)
            assert hashlib.sha256(inventory).hexdigest() == proof["inventory_sha256"]
            listed = (await h.rpc("deps.capabilities"))["capabilities"][0]
            assert listed["state"] == "VERIFIED" and listed["task_id"] == task
            assert listed["lock_sha256"] == sha(project / "uv.lock")

            # The same need again: recognised from the lockfile hash, nothing reinstalled.
            again = await plan(h, demo(project, index))
            assert again["plan"]["action"] == "reuse" and again["plan"]["hosts"] == []
            assert again["plan"]["reuse_of"] == seen["capability_id"]
            assert [step["phase"] for step in again["plan"]["steps"]] == ["verify"]
            assert again["policy"]["effect"] == "READ"
            before = sha(project / "uv.lock")
            _, reused = await install(h, again["plan"]["plan_id"])
            assert reused["state"] == "SUCCEEDED" and reused["observation"]["reused"] is True
            assert [step["phase"] for step in reused["observation"]["steps"]] == ["verify"]
            assert sha(project / "uv.lock") == before

            # A lockfile that is no longer the verified one ends the reuse.
            with (project / "uv.lock").open("a") as stream:
                stream.write("\n# edited\n")
            changed = await plan(h, demo(project, index))
            assert changed["plan"]["action"] == "install"
            # And so does the owner revoking the record (RB08).
            (project / "uv.lock").write_text((project / "uv.lock").read_text()[:-10])
            assert (await plan(h, demo(project, index)))["plan"]["action"] == "reuse"
            await h.rpc("deps.revoke", capability_id=seen["capability_id"])
            assert (await plan(h, demo(project, index)))["plan"]["action"] == "install"

    run(scenario())


@needs_uv
def test_a_plan_that_changed_after_approval_is_refused(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    async def scenario() -> None:
        async with harness(config=chosen) as h:
            # A scope that may only read: the install has to be approved.
            await h.rpc(
                "scope.create",
                scope={
                    "scope_id": "s",
                    "roots": [str(work)],
                    "capabilities": list(h.sup.broker.registry.names()),
                },
            )
            made = await plan(h, demo(project, index))
            assert made["policy"]["needs_approval"] == []  # the plan itself asks for nothing
            task = await h.submit(
                ("deps.install", {"plan_id": made["plan"]["plan_id"]}), mode="thinking"
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            shown = (await h.rpc("approval.list"))["approvals"][0]["preview"]
            assert shown["plan_id"] == made["plan"]["plan_id"] and "uv add" in shown["commands"]
            assert shown["changes"] == [str(project)] and shown["reasons"] == ["EFFECT_REVERSIBLE"]
            # The project changes between the owner's look and the click.
            (project / "pyproject.toml").write_text('[project]\nname = "other"\nversion = "9"\n')
            await h.decide("ALLOW")
            assert await h.settle(task) == "FAILED"
            result = receipt(h, task)
            assert result["action"] == "CANCELLED" and result["error_class"] == "TARGET_CHANGED"
            assert "action.started" not in h.kinds(task)
            assert not (project / ".venv").exists() and not (project / "uv.lock").exists()

    run(scenario())


@needs_uv
def test_a_failed_install_is_reported_rolled_back_and_not_retried(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    original = '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n'

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            (project / "pyproject.toml").write_text(original)
            need = demo(project, index, packages=[{"name": "absentpkg", "constraint": ">=1"}])
            task, result = await install(h, (await plan(h, need))["plan"]["plan_id"])
            assert result["state"] == "FAILED" and result["error_class"] == "STEP_FAILED"
            seen = result["observation"]
            # One attempt at the failing step, then stop.
            assert [step["step"] for step in seen["steps"]] == ["resolve"]
            assert seen["retried"] is False and "absentpkg" in seen["steps"][0]["output"]
            assert (project / "pyproject.toml").read_text() == original
            assert not (project / "uv.lock").exists()
            assert seen["backup"].keys() == {"pyproject.toml"}
            kept = h.sup.artifacts.read(seen["backup"]["pyproject.toml"], offset=0, limit=10**6)
            assert kept.decode() == original
            listed = (await h.rpc("deps.capabilities"))["capabilities"][0]
            assert listed["state"] == "FAILED"
            assert h.kinds(task).count("action.started") == 1
            # Nothing was recorded as usable, so the next plan is a full install again.
            assert (await plan(h, need))["plan"]["action"] == "install"

    run(scenario())


@needs_uv
def test_a_package_that_does_not_work_is_not_recorded(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    build_wheel(index, "brokenpkg", "1.0.0", "raise RuntimeError('cannot load')\n")

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            need = demo(project, index, packages=[{"name": "brokenpkg", "constraint": "==1.0.0"}])
            _, result = await install(h, (await plan(h, need))["plan"]["plan_id"])
            assert result["state"] == "FAILED" and result["error_class"] == "VERIFICATION_FAILED"
            assert "cannot load" in result["observation"]["steps"][-1]["output"]
            # The manifest and lockfile it added are gone again; installing it proved nothing.
            assert not (project / "pyproject.toml").exists()
            assert not (project / "uv.lock").exists()
            assert (await h.rpc("deps.capabilities"))["capabilities"][0]["state"] == "FAILED"

    run(scenario())


@needs_uv
def test_a_package_from_an_undeclared_source_is_refused_before_install(
    harness: Build, run: Run, chosen: Config, base: Path, work: Path, project: Path, index: Path
) -> None:
    elsewhere = build_wheel(base / "elsewhere", "sidedoor", "1.0.0")
    manifest = (
        '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.9"\n'
        'dependencies = ["sidedoor"]\n\n[tool.uv.sources]\n'
        f'sidedoor = {{ path = "{elsewhere}" }}\n'
    )

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            (project / "pyproject.toml").write_text(manifest)
            _, result = await install(h, (await plan(h, demo(project, index)))["plan"]["plan_id"])
            assert result["state"] == "FAILED" and result["error_class"] == "UNTRUSTED_SOURCE"
            seen = result["observation"]
            assert "sidedoor" in seen["error"] and "install" not in [
                step["step"] for step in seen["steps"]
            ]
            assert (project / "pyproject.toml").read_text() == manifest
            assert not (project / ".venv").exists()

    run(scenario())


@needs_uv
def test_an_interrupted_install_is_unknown_until_the_owner_says(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    build_wheel(index, "slowpkg", "1.0.0", "import time\ntime.sleep(6)\n")
    need = demo(project, index, packages=[{"name": "slowpkg", "constraint": "==1.0.0"}])

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            task = await h.submit(
                ("deps.install", {"plan_id": (await plan(h, need))["plan"]["plan_id"]}),
                mode="thinking",
            )
            await h.until(lambda: (project / ".venv/pyvenv.cfg").exists(), 30)
            await h.until(
                lambda: h.sup.database.one("SELECT 1 FROM dep_capabilities WHERE state='RUNNING'")
            )
            h.crash()
        async with harness(config=chosen) as h:
            # Recovery cannot know how far the install got. It says so and does not run it again.
            row = h.sup.broker.actions(task)[-1]
            assert row["state"] == "UNKNOWN"
            assert (await h.rpc("deps.capabilities"))["capabilities"][0]["state"] == "UNKNOWN"
            await asyncio.sleep(0.3)
            assert h.kinds(task).count("action.started") == 1
            again = await h.rpc("deps.plan", need=need)
            assert again["plan"]["action"] == "install"
            status = await h.rpc("system.status")
            assert status["features"]["deps"] == {"verified": 0, "unknown": 1}

    run(scenario())


@needs_uv
def test_cancelling_an_install_stops_it_and_restores_the_manifest(
    harness: Build, run: Run, chosen: Config, work: Path, project: Path, index: Path
) -> None:
    build_wheel(index, "slowpkg", "1.0.0", "import time\ntime.sleep(30)\n")
    need = demo(project, index, packages=[{"name": "slowpkg", "constraint": "==1.0.0"}])

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant(work)
            task = await h.submit(
                ("deps.install", {"plan_id": (await plan(h, need))["plan"]["plan_id"]}),
                mode="thinking",
            )
            await h.until(lambda: (project / ".venv/pyvenv.cfg").exists(), 30)
            await asyncio.sleep(0.5)
            await h.rpc("task.cancel", task_id=task)
            assert await h.settle(task) == "CANCELLED"
            result = receipt(h, task)
            assert result["action"] == "CANCELLED" and result["observation"]["retried"] is False
            assert not (project / "pyproject.toml").exists()
            assert (await h.rpc("deps.capabilities"))["capabilities"][0]["state"] == "FAILED"

    run(scenario())


# -- Cargo against the installed toolchain ---------------------------------------------------------


@needs_cargo
def test_cargo_builds_a_crate_offline_against_its_lockfile(
    harness: Build, run: Run, config: Config, work: Path, project: Path
) -> None:
    (project / "src").mkdir()
    (project / "Cargo.toml").write_text(
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n'
    )
    (project / "src/main.rs").write_text('fn main() { println!("ok"); }\n')
    need: dict[str, object] = {"project": str(project), "ecosystem": "cargo", "verify": ["build"]}

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work, network={"enabled": True})
            made = await plan(h, need)
            assert made["policy"]["needs_approval"] == [] and made["policy"]["network"] is True
            _, result = await install(h, made["plan"]["plan_id"], 55)
            assert result["state"] == "SUCCEEDED", result
            seen = result["observation"]
            assert [step["step"] for step in seen["steps"]] == ["fetch", "verify-build"]
            assert (project / "Cargo.lock").is_file() and (project / "target/debug/app").is_file()
            assert seen["provenance"]["lock_sha256_after"] == sha(project / "Cargo.lock")
            # Nothing needed the registry, and nothing got to it.
            assert seen["network"]["contacted"] == {} and seen["network"]["refused"] == {}
            assert (project / ".suar-deps/cache/cargo").is_dir()
            again = await plan(h, need)
            assert again["plan"]["action"] == "reuse" and again["policy"]["network"] is False

    run(scenario())
