"""Fixture repositories and a mock-agent harness shared by the coding tests."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from conftest import Harness
from suar.coding.agents import Agent, MockAgent
from suar.coding.plug import build_feature
from suar.config import Config, DelegationConfig
from suar.features import Feature, Services
from suar.paths import AppPaths

GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Owner",
    "GIT_AUTHOR_EMAIL": "owner@example.invalid",
    "GIT_COMMITTER_NAME": "Owner",
    "GIT_COMMITTER_EMAIL": "owner@example.invalid",
}
BROKEN = "def add(a, b):\n    return a - b\n\n\ndef mul(a, b):\n    return a * b\n"
FIXED = "def add(a, b):\n    return a + b\n\n\ndef mul(a, b):\n    return a * b\n"
TESTS = (
    "import calc\n\n\ndef test_add():\n    assert calc.add(2, 3) == 5\n\n\n"
    "def test_mul():\n    assert calc.mul(2, 3) == 6\n"
)
HOOK = '#!/bin/sh\necho ran >> "$(git rev-parse --show-toplevel)/HOOK_RAN"\n'
PYTEST = [sys.executable, "-m", "pytest", "-q"]
CHECKS = [{"name": "unit", "argv": PYTEST}]


def git(repo: Path, *arguments: str) -> str:
    done = subprocess.run(
        ["/usr/bin/git", *arguments], cwd=repo, env=GIT_ENV, capture_output=True, check=True
    )
    return done.stdout.decode().strip()


def make_repo(work: Path, name: str = "project", files: dict[str, str] | None = None) -> Path:
    """A repository whose test suite starts with one failing test, plus the owner's loose ends:
    an uncommitted edit, untracked files, a secret that is not tracked, and hooks."""
    repo = work / name
    (repo / "tests").mkdir(parents=True)
    content = {
        "calc.py": BROKEN,
        "tests/test_calc.py": TESTS,
        "README.md": "# project\n",
        ".gitignore": ".env\n__pycache__/\n",
    } | (files or {})
    for path, text in content.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    git(repo, "init", "--quiet", "--initial-branch=main", ".")
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "initial")
    for hook in ("pre-commit", "post-checkout", "post-commit", "post-index-change"):
        path = repo / ".git" / "hooks" / hook
        path.write_text(HOOK)
        path.chmod(0o755)
    (repo / "README.md").write_text("# project\n\nuncommitted note\n")
    (repo / "scratch.txt").write_text("untracked work in progress\n")
    (repo / ".env").write_text("API_TOKEN=owner-private-value-123456\n")
    return repo


def tree_hash(root: Path) -> dict[str, str]:
    """Every file under ``root``, .git included: path -> mode and content digest."""
    found: dict[str, str] = {}
    for folder, directories, names in os.walk(root):
        directories.sort()
        for name in names:
            path = Path(folder) / name
            info = path.lstat()
            body = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
            found[str(path.relative_to(root))] = (
                f"{info.st_mode:o}:{hashlib.sha256(body).hexdigest()}"
            )
    return found


def write(path: str, content: str) -> dict[str, object]:
    return {"op": "write", "path": path, "content": content}


def plan_file(base: Path, *cycles: dict[str, object]) -> Path:
    path = base / "plan.json"
    path.write_text(json.dumps({"cycles": list(cycles)}))
    return path


def cycle(
    *operations: dict[str, object], message: str = "Done.", **extra: object
) -> dict[str, object]:
    return {"ops": list(operations), "message": message, **extra}


def enabled(config: Config, **coding: object) -> Config:
    return config.model_copy(
        update={
            "delegation": DelegationConfig(enabled=True),
            "features": {
                "coding": {"agent_timeout_seconds": 20, "test_timeout_seconds": 60} | coding
            },
        }
    )


def with_agents(**agents: Agent) -> list[Callable[[Services], Feature]]:
    return [lambda services: build_feature(services, agents=dict(agents))]


def mock_harness(config: Config, paths: AppPaths, plan: Path, **options: Any) -> Harness:
    agent = options.pop("agent", None) or MockAgent(plan)
    settings = options.pop("settings", {})
    return Harness(enabled(config, **settings), paths, features=with_agents(mock=agent), **options)


def delegate_args(repo: Path, **extra: object) -> dict[str, object]:
    return {
        "repo": str(repo),
        "objective": "Make the failing test in tests/test_calc.py pass.",
        "provider": "mock",
        "checks": CHECKS,
    } | extra


async def delegate(
    h: Harness, repo: Path, *, approve: bool = True, seconds: float = 90, **extra: object
) -> tuple[str, dict[str, Any]]:
    """Submit one delegation, answer the approval, and return the task and its tool result."""
    task = await h.submit(("coding.delegate", delegate_args(repo, **extra)), mode="thinking")
    assert await h.settle(task) == "WAITING_APPROVAL"
    await h.decide("ALLOW" if approve else "DENY")
    await h.settle(task, seconds)
    report = await h.report(task)
    return task, report["actions"][0]


def run_row(h: Harness) -> Any:
    return h.sup.database.one("SELECT * FROM coding_runs ORDER BY created_utc DESC LIMIT 1")


def probes(h: Harness, result: dict[str, Any], cycle_index: int = 0) -> list[dict[str, Any]]:
    """What the mock agent's own attempts returned, from the log SUAR kept of its output."""
    log_id = result["cycles"][cycle_index]["agent"]["log_artifact"]
    text = h.sup.artifacts.read(log_id).decode()
    body = text.split("== stdout ==\n", 1)[1].split("\n== stderr ==", 1)[0]
    found: list[dict[str, Any]] = json.loads(body)["probes"]
    return found


def run_home(result: dict[str, Any]) -> Path:
    return Path(result["worktree"]["path"]).parent


def invocations(home: Path) -> int:
    record = home / "tmp" / "mock-invocations"
    return len(record.read_text().splitlines()) if record.is_file() else 0


def prompt_sent(home: Path, cycle_index: int) -> str:
    return (home / "tmp" / f"mock-prompt-{cycle_index}.txt").read_text()
