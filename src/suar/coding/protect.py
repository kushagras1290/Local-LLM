"""The protected suite: files an agent may not change, because they decide whether it passed.

"Tests cannot be modified to pass" is enforced on names, not on intent: any difference from the
base commit at a protected path - edited, deleted, replaced, or newly created - is rejected and
undone before the tests run. That covers the tests, their fixtures and snapshots, the files that
configure a test runner (a new ``conftest.py`` can skip a test as well as an edited one), the
dependency manifests and lock files the baseline was measured on, and any file the check commands
themselves name.

A new module can also replace the runner without touching a single test: ``python -m pytest``
imports from the working directory first. A file added where Python looks first, under the name of
a standard library module or of the runner's own, is rejected the same way.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Final

from suar.canonical import canonical_hash
from suar.policy.commands import fold

TESTS: Final = (
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/spec/**",
    "**/fixtures/**",
    "**/testdata/**",
    "**/__snapshots__/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*.test.*",
    "**/*.spec.*",
    "**/*Tests.swift",
)
CONFIGURATION: Final = (
    "**/conftest.py",
    "**/pytest.ini",
    "**/.pytest.ini",
    "**/pytest.toml",
    "**/.pytest.toml",
    "**/tox.ini",
    "**/setup.cfg",
    "**/pyproject.toml",
    "**/noxfile.py",
    "**/.coveragerc",
    "**/sitecustomize.py",
    "**/usercustomize.py",
    "**/*.pth",
    "**/Makefile",
    # make reads this one before Makefile.
    "**/GNUmakefile",
    "**/justfile",
    "**/.justfile",
    "**/.npmrc",
    "**/.mocharc*",
    "**/.cargo/config*",
    "**/go.work",
    "**/package.json",
    "**/jest.config.*",
    "**/vitest.config.*",
    "**/Cargo.toml",
    "**/go.mod",
    "**/Package.swift",
    "**/.gitattributes",
    "**/.gitmodules",
)
LOCKS: Final = (
    "**/uv.lock",
    "**/poetry.lock",
    "**/requirements*.txt",
    "**/package-lock.json",
    "**/pnpm-lock.yaml",
    "**/yarn.lock",
    "**/Cargo.lock",
    "**/go.sum",
    "**/Package.resolved",
)
DEFAULT_PATTERNS: Final = (*TESTS, *CONFIGURATION, *LOCKS)
# What a test run imports besides the standard library.
RUNNER_MODULES: Final = frozenset(
    "pytest _pytest pluggy iniconfig packaging pygments py exceptiongroup tomli colorama".split()
)
_IMPORTABLE: Final = (".py", ".pyc", ".so")


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    """``**/`` spans directories, ``*`` and ``?`` stay inside one name. The whole path must match.

    Names are compared folded: the default macOS volume would open ``Conftest.py`` for a runner
    that asked for ``conftest.py``.
    """
    text = fold(pattern)
    parts: list[str] = []
    index = 0
    while index < len(text):
        if text.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif text.startswith("**", index):
            parts.append(".*")
            index += 2
        elif text[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif text[index] == "?":
            parts.append("[^/]")
            index += 1
        else:
            parts.append(re.escape(text[index]))
            index += 1
    return re.compile("".join(parts))


@dataclass(frozen=True, slots=True)
class Protected:
    patterns: tuple[str, ...]
    # Whole paths, taken literally: the files the check commands name.
    exact: tuple[str, ...] = ()
    # Module names that may not appear anew in ``import_roots``, the folders Python searches first.
    shadows: tuple[str, ...] = ()
    import_roots: tuple[str, ...] = ("",)

    def _shadows(self, folded: str) -> bool:
        """A module file, or a package's ``__init__``, directly under an import root."""
        for root in self.import_roots:
            prefix = f"{fold(root)}/" if root else ""
            if not folded.startswith(prefix):
                continue
            first, _, rest = folded.removeprefix(prefix).partition("/")
            if rest:
                name, module = first, rest.startswith("__init__.") and rest.endswith(_IMPORTABLE)
            else:
                name, module = first.split(".", 1)[0], first.endswith(_IMPORTABLE)
            if module and any(name == fold(item) for item in self.shadows):
                return True
        return False

    def covers(self, path: str) -> bool:
        folded = fold(path)
        if any(folded == fold(item) for item in self.exact):
            return True
        if self._shadows(folded):
            return True
        return any(_compile(pattern).fullmatch(folded) for pattern in self.patterns)

    def manifest(self, files: dict[str, tuple[str, str]]) -> dict[str, str]:
        """Protected path -> "mode object" as recorded in a commit."""
        return {
            path: f"{mode} {blob}"
            for path, (mode, blob) in sorted(files.items())
            if self.covers(path)
        }

    def digest(self, files: dict[str, tuple[str, str]]) -> str:
        return canonical_hash(
            {
                "patterns": list(self.patterns),
                "exact": list(self.exact),
                "files": self.manifest(files),
                **({"shadows": list(self.shadows)} if self.shadows else {}),
            }
        )


def referenced(argv: tuple[str, ...], files: dict[str, tuple[str, str]]) -> list[str]:
    """Tracked files a check command names, so that the command cannot be changed through them."""
    found: list[str] = []
    for argument in argv:
        for text in (argument, argument.split("=", 1)[-1]):
            candidate = str(PurePosixPath(text)).removeprefix("./")
            if candidate in files:
                found.append(candidate)
    return list(dict.fromkeys(found))


def protected_for(
    checks: list[tuple[str, ...]], extra: tuple[str, ...], files: dict[str, tuple[str, str]]
) -> Protected:
    named = [path for argv in checks for path in referenced(argv, files)]
    # A script's own folder is searched before anything else, like the top folder for ``-m``.
    folders = (str(PurePosixPath(path).parent) for path in named if path.endswith(".py"))
    roots = tuple(dict.fromkeys(("", *(item for item in folders if item != "."))))
    # A name the repository already uses is its own code, which the task may have to change.
    taken = set()
    for root in roots:
        prefix = f"{root}/" if root else ""
        for path in files:
            if path.startswith(prefix):
                first = path.removeprefix(prefix).split("/", 1)[0]
                taken.add(fold(first.split(".", 1)[0]))
    shadows = sorted(
        name for name in sys.stdlib_module_names | RUNNER_MODULES if fold(name) not in taken
    )
    return Protected(
        tuple(dict.fromkeys((*DEFAULT_PATTERNS, *extra))),
        tuple(dict.fromkeys(named)),
        tuple(shadows),
        roots,
    )
