"""Ecosystem adapters: each turns a need into the exact commands its package manager documents.

Flags were checked against the tools' official references on 2026-12-28 (uv 0.14, pip 26.3,
Cargo 1.101, rustup 1.29, npm 11/12, pnpm 12, SwiftPM 6.4, Homebrew 7). Rules shared by all:

* a project install writes only inside the project (or the owner's configured cache), always
  through the native solver and its lockfile, and never runs package build scripts unless asked;
* anything that lands in the home directory or a system prefix is a separate, explicit target;
* no adapter ever emits a shell, a pipe, ``sudo`` or a profile edit. Where the official install
  is a remote script (Homebrew, pnpm), the plan is blocked and says what the owner can do.
"""

from __future__ import annotations

import platform
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from suar.adapters.shell import SYSTEM_DIRECTORIES
from suar.deps.lockfiles import LOCAL
from suar.deps.model import (
    NAME_PATTERN,
    SCRATCH,
    URL_NAME_PATTERN,
    DepsFailure,
    Download,
    Ecosystem,
    Need,
    Plan,
    Requirement,
    Step,
    state_directory,
)
from suar.deps.probe import (
    TOOL_CONFIG,
    Toolchains,
    executable_identity,
    file_sha256,
    newest_python,
    read_regular,
    rust_root,
)
from suar.deps.settings import Settings

PYPI: Final = "https://pypi.org/simple"
PYPI_HOSTS: Final = ("pypi.org", "files.pythonhosted.org")
NPM_REGISTRY: Final = "https://registry.npmjs.org/"
CRATES_IO: Final = "registry+https://github.com/rust-lang/crates.io-index"
CRATES_HOSTS: Final = ("index.crates.io", "static.crates.io")
RUST_HOST: Final = "static.rust-lang.org"
BREW_HOSTS: Final = ("formulae.brew.sh", "ghcr.io", "pkg-containers.githubusercontent.com")
SWIFT_SOURCES: Final = ("https://github.com/",)
RUSTUP_INIT_MAX_BYTES: Final = 64 * 1024 * 1024
ROLLBACK_PROJECT: Final = (
    "restore the prior manifest and lockfile; installed files stay in the project and are"
    " replaced by the next install"
)
ROLLBACK_GLOBAL: Final = "none; SUAR cannot undo an install outside the project"
CARGO_CHECKS: Final = ("check", "build", "test")
SWIFT_CHECKS: Final = ("build", "test")
_PYTHON_CONSTRAINT = re.compile(
    r"^\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!\-]+(\s*,\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!\-]+)*\s*$"
)
_SEMVER = re.compile(r"^\d+\.\d+\.\d+(-[0-9A-Za-z.\-]+)?$")
_PYTHON_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_SLUG = re.compile(r"[^a-z0-9]+")
# A requirement pip resolves from an index by name, with its extras, versions, marker and hashes.
_PLAIN_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._\-]*)(\s*\[[A-Za-z0-9._,\- ]*\])?"
    r"(\s*(===|==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_\-]+"
    r"(\s*,\s*(==|>=|<=|~=|!=|<|>)\s*[A-Za-z0-9.*+!_\-]+)*)?"
    r"(\s*;((?!\s-)[^#])*)?(\s+--hash[= ][A-Za-z0-9]+:[A-Fa-f0-9]+)*$"
)
# Options that change where wheels come from or how they are checked, never what gets run.
_PLAIN_OPTION = re.compile(
    r"^(--require-hashes|--prefer-binary|(--index-url|--extra-index-url|-i)[= ]\s*https://\S+)$"
)
# pip builds an archive it finds by this name in the project, even with --only-binary.
_SOURCE_ARCHIVE = re.compile(r"(?i)\.(tar(\.(gz|bz2|xz|lzma))?|tgz|tbz|txz|zip)$")
_COMMENT_LINE = re.compile(r"(^|\s+)#.*$")
_ENCODING_LINE = re.compile(r"coding[:=]")
# Imports every top-level module the installed distribution itself lists, so no name is guessed.
# Plain enough for any Python 3.8+: the environment's interpreter is not SUAR's.
PYTHON_DISTRIBUTION_CHECK: Final = (
    "import importlib, importlib.metadata as md, sys\n"
    "name = sys.argv[1]\n"
    "dist = md.distribution(name)\n"
    "found = set()\n"
    "for item in dist.files or []:\n"
    "    parts = item.parts\n"
    "    if len(parts) == 2 and parts[1] == '__init__.py':\n"
    "        found.add(parts[0])\n"
    "    elif len(parts) == 1 and item.suffix in ('.py', '.so'):\n"
    "        found.add(parts[0].split('.')[0])\n"
    "modules = sorted(m for m in found if m.isidentifier() and not m.startswith('_'))\n"
    "for module in modules:\n"
    "    importlib.import_module(module)\n"
    "print(name, dist.version, 'imported', ','.join(modules) or '(no public module)')\n"
)
PYTHON_MODULE_CHECK: Final = (
    "import importlib, sys\n"
    "module = importlib.import_module(sys.argv[1])\n"
    "print(sys.argv[1], getattr(module, '__version__', 'imported'))\n"
)
NODE_MODULE_CHECK: Final = "await import(process.argv[1]); console.log(process.argv[1], 'imported')"


@dataclass(frozen=True, slots=True)
class Context:
    need: Need
    project: Path
    tools: Toolchains
    settings: Settings

    def cache(self, name: str) -> Path:
        if self.settings.cache_dir is not None:
            return Path(self.settings.cache_dir) / name
        return state_directory(self.project) / "cache" / name

    def tool(self, name: str) -> Path | None:
        return self.tools.get(name)

    def trusted(self, ecosystem: str) -> list[str]:
        return self.settings.registries.get(ecosystem, [])

    def path(self, *tools: Path) -> str:
        """Each tool's own directory first (cargo needs rustc, npm needs node), then the system."""
        return ":".join(dict.fromkeys([*(str(t.parent) for t in tools), *SYSTEM_DIRECTORIES]))


@dataclass(frozen=True, slots=True)
class Registry:
    url: str
    hosts: tuple[str, ...]
    confirm: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()
    directory: bool = False


def missing(tool: str, advice: str) -> str:
    return f"MISSING_TOOLCHAIN: {tool} is not installed. {advice}"


def _names(need: Need, pattern: str = NAME_PATTERN) -> None:
    for item in need.packages:
        if not re.fullmatch(pattern, item.name):
            raise DepsFailure(f"not a valid package name: {item.name[:80]!r}", reason="BAD_NAME")


def _slug(project: Path) -> str:
    return _SLUG.sub("-", project.name.lower()).strip("-") or "project"


def _registry(context: Context, ecosystem: str, default: str, hosts: tuple[str, ...]) -> Registry:
    """The official registry, or one the caller named. An unlisted one needs the owner."""
    chosen = context.need.registry
    if chosen is None or chosen == default:
        return Registry(default, hosts)
    known = chosen in context.trusted(ecosystem)
    confirm = () if known else ("UNKNOWN_REGISTRY",)
    if chosen.startswith("/"):
        if ecosystem not in ("uv", "pip"):
            return Registry(chosen, (), blockers=("REGISTRY_UNSUPPORTED: not a URL",))
        return Registry(str(Path(chosen).resolve()), (), confirm, directory=True)
    parts = urlsplit(chosen)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        return Registry(
            chosen,
            (),
            blockers=("INSECURE_REGISTRY: a registry must be an https URL without credentials",),
        )
    host = parts.hostname if parts.port in (None, 443) else f"{parts.hostname}:{parts.port}"
    return Registry(chosen, (host,), confirm)


def _preconditions(
    context: Context, manifests: tuple[str, ...], lockfile: str | None, tools: tuple[Path, ...]
) -> dict[str, object]:
    project = context.project
    return {
        "manifests": {name: file_sha256(project / name) for name in manifests},
        "lockfile": file_sha256(project / lockfile) if lockfile else None,
        "executables": {tool.name: executable_identity(tool) for tool in tools},
        "tool_config": {
            name: file_sha256(project / name) for name in TOOL_CONFIG if (project / name).is_file()
        },
    }


def _config_confirm(context: Context, names: tuple[str, ...]) -> tuple[str, ...]:
    """A project file that can point the package manager somewhere else is the owner's call."""
    present = any((context.project / name).exists() for name in names)
    return ("PROJECT_TOOL_CONFIG",) if present else ()


def _writes(context: Context, *extra: Path) -> tuple[str, ...]:
    paths = [context.project, *extra]
    if context.settings.cache_dir is not None:
        paths.append(Path(context.settings.cache_dir))
    return tuple(dict.fromkeys(str(path) for path in paths))


def _blocked(context: Context, ecosystem: Ecosystem, *reasons: str) -> Plan:
    need = context.need
    return Plan(ecosystem, need.target, str(context.project), need.packages, blockers=reasons)


def _only_project(context: Context, ecosystem: Ecosystem) -> Plan | None:
    if context.need.target == "project":
        return None
    return _blocked(
        context, ecosystem, f"TARGET_UNSUPPORTED: {ecosystem} installs are project-local only"
    )


# -- Python: uv ----------------------------------------------------------------------------------


def _python_spec(item: Requirement) -> str:
    if item.constraint and not _PYTHON_CONSTRAINT.fullmatch(item.constraint):
        raise DepsFailure(
            f"{item.name}: write the constraint as a version specifier such as >=5,<6",
            reason="BAD_CONSTRAINT",
        )
    extras = f"[{','.join(item.features)}]" if item.features else ""
    return f"{item.name}{extras}{item.constraint.replace(' ', '')}"


def _python_checks(need: Need, python: str) -> list[Step]:
    for module in need.verify:
        if not _PYTHON_MODULE.fullmatch(module):
            raise DepsFailure(f"not a module name: {module!r}", reason="BAD_VERIFY")
    steps = [
        Step(
            f"verify-{item.name}",
            "verify",
            f"Import what {item.name} provides",
            (python, "-I", "-c", PYTHON_DISTRIBUTION_CHECK, item.name),
        )
        for item in need.packages
    ]
    steps += [
        Step(
            f"verify-import-{module}",
            "verify",
            f"Import {module}",
            (python, "-I", "-c", PYTHON_MODULE_CHECK, module),
        )
        for module in need.verify
    ]
    if not steps:
        steps.append(
            Step(
                "verify-python",
                "verify",
                "Start the environment's interpreter",
                (python, "-I", "-c", "import sys; print(sys.version)"),
            )
        )
    return steps


def _uv_global(context: Context, uv: Path) -> Plan:
    need = context.need
    if len(need.packages) != 1:
        raise DepsFailure("a user-wide tool install takes exactly one package")
    home = Path.home()
    builds = () if need.allow_builds else ("--no-build",)
    return Plan(
        "uv",
        need.target,
        str(context.project),
        need.packages,
        steps=(
            Step(
                "install",
                "install",
                "Install a command-line tool for this user",
                (str(uv), "tool", "install", *builds, _python_spec(need.packages[0])),
                network=True,
            ),
            Step("verify", "verify", "List installed tools", (str(uv), "tool", "list")),
        ),
        environment=(("PATH", context.path(uv)), ("UV_NO_PROGRESS", "1")),
        writes=(str(home / ".local/share/uv"), str(home / ".local/bin"), str(home / ".cache/uv")),
        registry=PYPI,
        hosts=PYPI_HOSTS,
        build_scripts="unconfined" if need.allow_builds else "blocked",
        confirm=("BUILD_SCRIPTS",) if need.allow_builds else (),
        rollback=ROLLBACK_GLOBAL,
        preconditions=_preconditions(context, (), None, (uv,)),
    )


def plan_uv(context: Context) -> Plan:
    need, project = context.need, context.project
    _names(need)
    uv = context.tool("uv")
    if uv is None:
        return _blocked(
            context,
            "uv",
            missing("uv", "Use ecosystem pip, or install uv yourself (https://docs.astral.sh/uv)."),
        )
    if need.target != "project":
        return _uv_global(context, uv)
    registry = _registry(context, "uv", PYPI, PYPI_HOSTS)
    index = (
        ("--no-index", "--find-links", registry.url)
        if registry.directory
        else ("--default-index", registry.url)
    )
    builds = () if need.allow_builds else ("--no-build",)
    # Unset: uv picks the first interpreter it finds. Set: a version such as 3.13.
    python_choice = ("--python", need.toolchain) if need.toolchain else ()
    online = bool(registry.hosts)
    steps: list[Step] = []
    if not (project / "pyproject.toml").exists():
        steps.append(
            Step(
                "init",
                "resolve",
                "Create pyproject.toml",
                (
                    str(uv),
                    "init",
                    "--bare",
                    "--no-workspace",
                    "--vcs",
                    "none",
                    "--name",
                    _slug(project),
                    *python_choice,
                ),
            )
        )
    if need.packages:
        specs = tuple(_python_spec(item) for item in need.packages)
        steps.append(
            Step(
                "resolve",
                "resolve",
                "Add the requirement and resolve uv.lock",
                (str(uv), "add", "--no-sync", *python_choice, *index, *builds, *specs),
                network=online,
            )
        )
    else:
        steps.append(
            Step(
                "resolve",
                "resolve",
                "Resolve uv.lock",
                (str(uv), "lock", *python_choice, *index, *builds),
                network=online,
            )
        )
    steps.append(
        Step(
            "install",
            "install",
            "Install exactly what uv.lock pins into .venv",
            (str(uv), "sync", "--locked", *python_choice, *index, *builds),
            network=online,
        )
    )
    steps += _python_checks(need, str(project / ".venv/bin/python"))
    python = context.tool("python3")
    tools = (uv, python) if python else (uv,)
    return Plan(
        "uv",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=(
            # Every searched folder, so uv can find an interpreter other than the first.
            ("PATH", ":".join(dict.fromkeys([str(uv.parent), *context.tools.searched]))),
            ("UV_CACHE_DIR", str(context.cache("uv"))),
            ("UV_NO_CONFIG", "1"),
            ("UV_NO_PROGRESS", "1"),
            # A missing interpreter is reported, not fetched into the home directory.
            ("UV_PYTHON_DOWNLOADS", "never"),
            ("PYTHONDONTWRITEBYTECODE", "1"),
        ),
        writes=_writes(context),
        manifests=("pyproject.toml",),
        lockfile="uv.lock",
        registry=registry.url,
        hosts=registry.hosts,
        trusted_sources=(f"registry+{registry.url}", f"{LOCAL}+."),
        markers=(str(project / ".venv/pyvenv.cfg"),),
        build_scripts="confined" if need.allow_builds else "blocked",
        rollback=ROLLBACK_PROJECT,
        blockers=registry.blockers,
        confirm=(*registry.confirm, *(("BUILD_SCRIPTS",) if need.allow_builds else ())),
        preconditions=_preconditions(context, ("pyproject.toml",), "uv.lock", tools),
    )


# -- Python: pip ---------------------------------------------------------------------------------


def _requirement_lines(text: str) -> list[str]:
    """Logical lines as pip joins them: a backslash continues a line, but not a comment."""
    lines: list[str] = []
    pending = ""
    for line in text.splitlines():
        comment = _COMMENT_LINE.match(line) is not None
        if line.endswith("\\") and not comment:
            pending += line.strip("\\")
            continue
        lines.append(pending + (f" {line}" if comment else line))
        pending = ""
    lines.append(pending)
    return [_COMMENT_LINE.sub("", line).strip() for line in lines]


def _runs_build_code(path: Path) -> str | None:
    """Why pip could run code from this requirements file although builds are off."""
    data = read_regular(path) or b""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "it is not UTF-8"
    if any(_ENCODING_LINE.search(line) for line in text.splitlines()[:2]):
        return "it declares its own text encoding"
    for number, line in enumerate(_requirement_lines(text), start=1):
        if not line or _PLAIN_OPTION.fullmatch(line):
            continue
        found = _PLAIN_REQUIREMENT.fullmatch(line)
        if found is None or _SOURCE_ARCHIVE.search(found["name"]):
            return f"line {number} is a path, a URL, another file or a build option"
    return None


def plan_pip(context: Context) -> Plan:
    """A venv plus pip's own lock (pylock.toml, PEP 751; experimental in pip 25.1 to 26.3)."""
    need, project = context.need, context.project
    _names(need)
    if blocked := _only_project(context, "pip"):
        return blocked
    python = newest_python(context.tools, need.toolchain)
    if python is None:
        return _blocked(context, "pip", missing("python3", "Install Python yourself."))
    registry = _registry(context, "pip", PYPI, PYPI_HOSTS)
    index = (
        ("--no-index", "--find-links", registry.url)
        if registry.directory
        else ("--index-url", registry.url)
    )
    binary = () if need.allow_builds else ("--only-binary", ":all:")
    venv = str(project / ".venv/bin/python")
    common = ("--disable-pip-version-check", "--no-input")
    declared = ("-r", "requirements.txt") if (project / "requirements.txt").is_file() else ()
    specs = tuple(_python_spec(item) for item in need.packages)
    for item in need.packages:
        if _SOURCE_ARCHIVE.search(item.name):
            raise DepsFailure(f"not a valid package name: {item.name[:80]!r}", reason="BAD_NAME")
    if declared and not need.allow_builds:
        if why := _runs_build_code(project / "requirements.txt"):
            return _blocked(
                context,
                "pip",
                f"BUILD_SCRIPTS_REQUIRED: in requirements.txt {why}, so pip may run build code."
                " Plan with allow_builds to permit that, with your approval.",
            )
    if not declared and not specs:
        raise DepsFailure("nothing to install: no requirements.txt and no packages")
    online = bool(registry.hosts)
    steps: list[Step] = []
    if not (project / ".venv/pyvenv.cfg").exists():
        steps.append(Step("venv", "resolve", "Create .venv", (str(python), "-m", "venv", ".venv")))
    steps += [
        Step(
            "resolve",
            "resolve",
            "Resolve pylock.toml with hashes",
            (
                venv,
                "-m",
                "pip",
                "lock",
                *common,
                *binary,
                *index,
                "-o",
                "pylock.toml",
                *declared,
                *specs,
            ),
            network=online,
        ),
        Step(
            "install",
            "install",
            "Install exactly what pylock.toml pins into .venv",
            (
                venv,
                "-m",
                "pip",
                "install",
                *common,
                "--no-deps",
                *binary,
                *index,
                "-r",
                "pylock.toml",
            ),
            network=online,
        ),
        *_python_checks(need, venv),
    ]
    manifests = ("requirements.txt",) if declared else ()
    return Plan(
        "pip",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=(
            ("PATH", context.path(python)),
            ("PIP_CACHE_DIR", str(context.cache("pip"))),
            ("PIP_CONFIG_FILE", "/dev/null"),
            ("PYTHONDONTWRITEBYTECODE", "1"),
        ),
        writes=_writes(context),
        manifests=manifests,
        lockfile="pylock.toml",
        registry=registry.url,
        hosts=registry.hosts,
        trusted_sources=(
            f"registry+{registry.url}",
            *(f"registry+https://{h}" for h in registry.hosts),
        ),
        markers=(str(project / ".venv/pyvenv.cfg"),),
        build_scripts="confined" if need.allow_builds else "blocked",
        rollback=ROLLBACK_PROJECT,
        blockers=registry.blockers,
        confirm=(*registry.confirm, *(("BUILD_SCRIPTS",) if need.allow_builds else ())),
        preconditions=_preconditions(context, manifests, "pylock.toml", (python,)),
    )


# -- Rust: Cargo and a project-local toolchain -----------------------------------------------------


def _crate_spec(item: Requirement) -> str:
    return f"{item.name}@{item.constraint.strip()}" if item.constraint.strip() else item.name


def _cargo_environment(context: Context, cargo: Path) -> tuple[tuple[str, str], ...]:
    root = rust_root(context.project)
    local = root in cargo.parents
    home = root / "cargo" if local else context.cache("cargo")
    environment = [
        ("PATH", context.path(cargo)),
        # Downloads go to this registry cache, never to ~/.cargo.
        ("CARGO_HOME", str(home)),
        ("CARGO_TERM_COLOR", "never"),
        ("CARGO_NET_RETRY", "2"),
        # A toolchain the project asks for but that is absent is an error, not a silent install.
        ("RUSTUP_AUTO_INSTALL", "0"),
    ]
    if local:
        environment.append(("RUSTUP_HOME", str(root / "rustup")))
    return tuple(environment)


def _cargo_global(context: Context, cargo: Path) -> Plan:
    need = context.need
    if len(need.packages) != 1:
        raise DepsFailure("a user-wide binary install takes exactly one crate")
    home = Path.home()
    return Plan(
        "cargo",
        need.target,
        str(context.project),
        need.packages,
        steps=(
            Step(
                "install",
                "install",
                "Build and install a binary crate for this user",
                (str(cargo), "install", _crate_spec(need.packages[0])),
                network=True,
            ),
            Step("verify", "verify", "List installed binaries", (str(cargo), "install", "--list")),
        ),
        environment=(("PATH", context.path(cargo)), ("CARGO_TERM_COLOR", "never")),
        writes=(str(home / ".cargo"),),
        registry=CRATES_IO,
        hosts=CRATES_HOSTS,
        build_scripts="unconfined",
        rollback=ROLLBACK_GLOBAL,
        preconditions=_preconditions(context, (), None, (cargo,)),
    )


def plan_cargo(context: Context) -> Plan:
    """Crates are declared in Cargo.toml and pinned by Cargo.lock; ``cargo install`` is global."""
    need, project = context.need, context.project
    _names(need)
    cargo = context.tool("cargo")
    if cargo is None:
        return _blocked(
            context,
            "cargo",
            missing(
                "cargo",
                'Plan ecosystem "rustup" for this project to install Rust inside it; nothing'
                " outside the project changes.",
            ),
        )
    if need.registry is not None:
        return _blocked(context, "cargo", "REGISTRY_UNSUPPORTED: only crates.io is planned")
    if need.target != "project":
        return _cargo_global(context, cargo)
    checks = need.verify or ("check",)
    if unknown := [item for item in checks if item not in CARGO_CHECKS]:
        raise DepsFailure(f"verify must be one of {', '.join(CARGO_CHECKS)}: {unknown[0]!r}")
    steps: list[Step] = []
    if not (project / "Cargo.toml").exists():
        steps.append(
            Step(
                "init",
                "resolve",
                "Create a binary crate",
                (str(cargo), "init", "--vcs", "none", "--name", _slug(project)),
            )
        )
    for item in need.packages:
        features = ("--features", ",".join(item.features)) if item.features else ()
        steps.append(
            Step(
                f"add-{item.name}",
                "resolve",
                f"Declare {item.name} in Cargo.toml",
                (str(cargo), "add", _crate_spec(item), *features),
                network=True,
            )
        )
    pinned = not need.packages and (project / "Cargo.lock").exists()
    steps.append(
        Step(
            "fetch",
            "resolve",
            "Resolve Cargo.lock and download the crates it pins",
            (str(cargo), "fetch", *(("--locked",) if pinned else ())),
            network=True,
        )
    )
    steps += [
        Step(
            f"verify-{name}",
            "verify",
            f"cargo {name} against the lockfile, offline",
            (str(cargo), name, "--locked", "--offline"),
        )
        for name in checks
    ]
    return Plan(
        "cargo",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=_cargo_environment(context, cargo),
        writes=_writes(context),
        manifests=("Cargo.toml",),
        lockfile="Cargo.lock",
        registry=CRATES_IO,
        hosts=CRATES_HOSTS,
        trusted_sources=(CRATES_IO, "sparse+https://index.crates.io/", LOCAL),
        # build.rs and proc macros run during verification: confined, with no network.
        build_scripts="confined",
        rollback=ROLLBACK_PROJECT,
        confirm=_config_confirm(context, (".cargo/config.toml", ".cargo/config")),
        preconditions=_preconditions(context, ("Cargo.toml",), "Cargo.lock", (cargo,)),
    )


def host_triple() -> str:
    machine = "aarch64" if platform.machine() == "arm64" else "x86_64"
    return f"{machine}-apple-darwin"


def plan_rustup(context: Context) -> Plan:
    """Rust inside the project: RUSTUP_HOME and CARGO_HOME both under .suar-deps.

    The official one-liner pipes a script into a shell. This fetches the same ``rustup-init``
    binary directly, checks it against the published digest and runs it with fixed arguments.
    """
    need, project = context.need, context.project
    if blocked := _only_project(context, "rustup"):
        return replace(
            blocked,
            blockers=(
                "TARGET_UNSUPPORTED: SUAR installs Rust inside a project only. A user-wide"
                " install changes ~/.cargo, ~/.rustup and shell profiles: run rustup yourself.",
            ),
        )
    if need.packages or need.registry:
        raise DepsFailure("the rustup plan takes no packages; set toolchain to pick a version")
    root = rust_root(project)
    installer = root / "rustup-init"
    url = f"https://{RUST_HOST}/rustup/dist/{host_triple()}/rustup-init"
    cargo, rustc = root / "cargo/bin/cargo", root / "cargo/bin/rustc"
    return Plan(
        "rustup",
        "project",
        str(project),
        (),
        steps=(
            Step(
                "download",
                "resolve",
                "Download rustup-init and check its published SHA-256",
                download=Download(url, f"{url}.sha256", str(installer), RUSTUP_INIT_MAX_BYTES),
                network=True,
            ),
            Step(
                "install",
                "install",
                "Install the minimal Rust toolchain inside the project",
                (
                    str(installer),
                    "-y",
                    "--no-modify-path",
                    "--profile",
                    "minimal",
                    "--default-toolchain",
                    need.toolchain or "stable",
                    "--default-host",
                    host_triple(),
                ),
                network=True,
            ),
            Step("verify-cargo", "verify", "Run cargo", (str(cargo), "--version")),
            Step("verify-rustc", "verify", "Run rustc", (str(rustc), "--version")),
        ),
        environment=(
            ("PATH", ":".join((str(cargo.parent), *SYSTEM_DIRECTORIES))),
            ("RUSTUP_HOME", str(root / "rustup")),
            ("CARGO_HOME", str(root / "cargo")),
            ("RUSTUP_INIT_SKIP_PATH_CHECK", "yes"),
            ("RUSTUP_AUTO_INSTALL", "0"),
        ),
        writes=(str(project),),
        registry=f"https://{RUST_HOST}",
        hosts=(RUST_HOST,),
        markers=(str(cargo), str(rustc)),
        rollback="delete .suar-deps/toolchains/rust inside the project; nothing else is touched",
        # It runs a downloaded installer, so the owner sees it once even though it is local.
        confirm=("TOOLCHAIN_INSTALL",),
        preconditions={"toolchain": need.toolchain or "stable", "host": host_triple()},
    )


# -- Node: npm and pnpm --------------------------------------------------------------------------


def _node_spec(item: Requirement) -> str:
    return f"{item.name}@{item.constraint.strip()}" if item.constraint.strip() else item.name


def _node_checks(need: Need, node: Path) -> list[Step]:
    modules = need.verify or tuple(item.name for item in need.packages)
    steps = [
        Step(
            f"verify-import-{module}",
            "verify",
            f"Import {module}",
            (str(node), "--input-type=module", "-e", NODE_MODULE_CHECK, module),
        )
        for module in modules
    ]
    return steps or [Step("verify-node", "verify", "Start node", (str(node), "--version"))]


def _node_environment(context: Context, *tools: Path) -> tuple[tuple[str, str], ...]:
    return (
        ("PATH", context.path(*tools)),
        ("npm_config_cache", str(context.cache("npm"))),
        ("npm_config_update_notifier", "false"),
        # The owner's ~/.npmrc may hold a registry token; the install never reads it.
        ("npm_config_userconfig", f"{SCRATCH}/npmrc"),
        ("npm_config_globalconfig", f"{SCRATCH}/npmrc-global"),
    )


def _npm_global(context: Context, npm: Path, node: Path) -> Plan:
    need = context.need
    prefix = npm.resolve().parent.parent if npm.is_symlink() else npm.parent.parent
    specs = tuple(_node_spec(item) for item in need.packages)
    if not specs:
        raise DepsFailure("a global install needs at least one package")
    return Plan(
        "npm",
        need.target,
        str(context.project),
        need.packages,
        steps=(
            Step(
                "install",
                "install",
                "Install packages into npm's global prefix",
                (
                    str(npm),
                    "install",
                    "--global",
                    "--ignore-scripts",
                    "--no-audit",
                    "--no-fund",
                    *specs,
                ),
                network=True,
            ),
            Step(
                "verify",
                "verify",
                "List global packages",
                (str(npm), "ls", "--global", "--depth=0"),
            ),
        ),
        environment=(("PATH", context.path(npm, node)), ("npm_config_update_notifier", "false")),
        writes=(str(prefix / "lib/node_modules"), str(prefix / "bin"), str(Path.home() / ".npm")),
        registry=NPM_REGISTRY,
        hosts=("registry.npmjs.org",),
        rollback=ROLLBACK_GLOBAL,
        preconditions=_preconditions(context, (), None, (npm, node)),
    )


def plan_npm(context: Context) -> Plan:
    need, project = context.need, context.project
    _names(need)
    npm, node = context.tool("npm"), context.tool("node")
    if npm is None or node is None:
        return _blocked(context, "npm", missing("node/npm", "Install Node.js yourself."))
    if need.target != "project":
        return _npm_global(context, npm, node)
    registry = _registry(context, "npm", NPM_REGISTRY, ("registry.npmjs.org",))
    quiet = ("--no-audit", "--no-fund", "--registry", registry.url)
    scripts = () if need.allow_builds else ("--ignore-scripts",)
    steps: list[Step] = []
    if not (project / "package.json").exists():
        steps.append(Step("init", "resolve", "Create package.json", (str(npm), "init", "--yes")))
    steps += [
        Step(
            "resolve",
            "resolve",
            "Resolve package-lock.json without installing",
            (
                str(npm),
                "install",
                "--package-lock-only",
                "--ignore-scripts",
                *quiet,
                *tuple(_node_spec(item) for item in need.packages),
            ),
            network=True,
        ),
        Step(
            "install",
            "install",
            "Install exactly what package-lock.json pins into node_modules",
            (str(npm), "ci", *scripts, *quiet),
            network=True,
        ),
        *_node_checks(need, node),
    ]
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(registry.url))
    return Plan(
        "npm",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=_node_environment(context, npm, node),
        writes=_writes(context),
        manifests=("package.json",),
        lockfile="package-lock.json",
        registry=registry.url,
        hosts=registry.hosts,
        trusted_sources=(f"registry+{origin}", LOCAL),
        markers=(str(project / "node_modules/.package-lock.json"),),
        build_scripts="confined" if need.allow_builds else "blocked",
        rollback=ROLLBACK_PROJECT,
        blockers=registry.blockers,
        confirm=(
            *registry.confirm,
            *(("BUILD_SCRIPTS",) if need.allow_builds else ()),
            *_config_confirm(context, (".npmrc",)),
        ),
        preconditions=_preconditions(context, ("package.json",), "package-lock.json", (npm, node)),
    )


def plan_pnpm(context: Context) -> Plan:
    need, project = context.need, context.project
    _names(need)
    if blocked := _only_project(context, "pnpm"):
        return blocked
    pnpm, node = context.tool("pnpm"), context.tool("node")
    if pnpm is None or node is None:
        return _blocked(
            context,
            "pnpm",
            missing(
                "pnpm",
                "Its installers are a remote script or a global npm install, which SUAR does not"
                " run by itself. Install pnpm yourself (https://pnpm.io/installation), or use"
                " ecosystem npm.",
            ),
        )
    if not (project / "package.json").exists():
        return _blocked(context, "pnpm", "NO_MANIFEST: create package.json first")
    registry = _registry(context, "pnpm", NPM_REGISTRY, ("registry.npmjs.org",))
    store = ("--store-dir", str(context.cache("pnpm-store")), "--registry", registry.url)
    # pnpm 10 and later already refuse unreviewed build scripts; the flag also stops the project's.
    scripts = () if need.allow_builds else ("--ignore-scripts",)
    specs = tuple(_node_spec(item) for item in need.packages)
    resolve = (
        (str(pnpm), "add", "--lockfile-only", "--ignore-scripts", *store, *specs)
        if specs
        else (str(pnpm), "install", "--lockfile-only", "--ignore-scripts", *store)
    )
    steps = [
        Step(
            "resolve", "resolve", "Resolve pnpm-lock.yaml without installing", resolve, network=True
        ),
        Step(
            "install",
            "install",
            "Install exactly what pnpm-lock.yaml pins into node_modules",
            (str(pnpm), "install", "--frozen-lockfile", *scripts, *store),
            network=True,
        ),
        *_node_checks(need, node),
    ]
    return Plan(
        "pnpm",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=_node_environment(context, pnpm, node),
        writes=_writes(context),
        manifests=("package.json",),
        lockfile="pnpm-lock.yaml",
        registry=registry.url,
        hosts=registry.hosts,
        trusted_sources=("registry", LOCAL),
        markers=(str(project / "node_modules/.modules.yaml"),),
        build_scripts="confined" if need.allow_builds else "blocked",
        rollback=ROLLBACK_PROJECT,
        blockers=registry.blockers,
        confirm=(
            *registry.confirm,
            *(("BUILD_SCRIPTS",) if need.allow_builds else ()),
            *_config_confirm(context, (".npmrc", ".pnpmfile.cjs", ".pnpmfile.mjs")),
        ),
        preconditions=_preconditions(context, ("package.json",), "pnpm-lock.yaml", (pnpm, node)),
    )


# -- SwiftPM -------------------------------------------------------------------------------------


def _swift_version(item: Requirement) -> tuple[str, str]:
    text = item.constraint.strip()
    exact = text.startswith("==")
    version = text.removeprefix("==").removeprefix(">=").strip()
    if not _SEMVER.fullmatch(version):
        raise DepsFailure(
            f"{item.name}: write the constraint as 1.2.3 (up to the next major) or ==1.2.3",
            reason="BAD_CONSTRAINT",
        )
    return ("--exact" if exact else "--from", version)


def plan_swiftpm(context: Context) -> Plan:
    """Dependencies are git repositories pinned by revision in Package.resolved."""
    need, project = context.need, context.project
    _names(need, URL_NAME_PATTERN)
    if blocked := _only_project(context, "swiftpm"):
        return blocked
    swift = context.tool("swift")
    if swift is None:
        return _blocked(
            context, "swiftpm", missing("swift", "Install the Xcode Command Line Tools yourself.")
        )
    if not (project / "Package.swift").exists():
        return _blocked(context, "swiftpm", "NO_MANIFEST: create Package.swift first")
    if need.registry is not None:
        return _blocked(context, "swiftpm", "REGISTRY_UNSUPPORTED: packages are named by URL")
    checks = need.verify or ("build",)
    if unknown := [item for item in checks if item not in SWIFT_CHECKS]:
        raise DepsFailure(f"verify must be one of {', '.join(SWIFT_CHECKS)}: {unknown[0]!r}")
    allowed = (*SWIFT_SOURCES, *context.trusted("swiftpm"))
    confirm = tuple(
        "UNKNOWN_REGISTRY" for item in need.packages if not item.name.startswith(allowed)
    )[:1]
    cache = context.cache("swiftpm")
    # SwiftPM's own nested sandbox cannot start inside SUAR's, which stays in force.
    shared = (
        "--disable-sandbox",
        # Checkouts are git repositories, which the sandbox lets exist only under .suar-deps:
        # a hook in one would otherwise run later, outside any sandbox.
        "--scratch-path",
        str(cache / "build"),
        "--cache-path",
        str(cache / "cache"),
        "--config-path",
        str(cache / "config"),
        "--security-path",
        str(cache / "security"),
    )
    steps = [
        Step(
            f"add-{index}",
            "resolve",
            f"Declare {item.name} in Package.swift",
            (str(swift), "package", *shared, "add-dependency", item.name, *_swift_version(item)),
        )
        for index, item in enumerate(need.packages, start=1)
    ]
    hosts = tuple(dict.fromkeys(urlsplit(item.name).hostname or "" for item in need.packages))
    steps.append(
        Step(
            "resolve",
            "resolve",
            "Resolve Package.resolved and fetch the pinned revisions",
            (str(swift), "package", *shared, "resolve"),
            network=bool(hosts),
        )
    )
    steps += [
        Step(
            f"verify-{name}",
            "verify",
            f"swift {name} using only the pinned versions",
            (str(swift), name, *shared, "--disable-automatic-resolution"),
        )
        for name in checks
    ]
    return Plan(
        "swiftpm",
        "project",
        str(project),
        need.packages,
        steps=tuple(steps),
        environment=(
            ("PATH", context.path(swift)),
            # The compilers' shared module caches live outside the project; keep them inside.
            ("CLANG_MODULE_CACHE_PATH", str(cache / "clang-modules")),
            ("SWIFTPM_MODULECACHE_OVERRIDE", str(cache / "swift-modules")),
        ),
        writes=_writes(context),
        manifests=("Package.swift",),
        lockfile="Package.resolved",
        registry="git",
        hosts=hosts,
        trusted_sources=tuple(f"remoteSourceControl+https://{host}/*" for host in hosts),
        build_scripts="confined",
        rollback=ROLLBACK_PROJECT,
        confirm=confirm,
        preconditions=_preconditions(context, ("Package.swift",), "Package.resolved", (swift,)),
    )


# -- Homebrew ------------------------------------------------------------------------------------


def plan_brew(context: Context) -> Plan:
    """Homebrew changes a prefix shared by the whole machine, so it is never the quiet path."""
    need = context.need
    _names(need)
    if need.target != "system":
        return _blocked(
            context,
            "brew",
            "TARGET_UNSUPPORTED: a Homebrew install is system-wide; ask for target system",
        )
    brew = context.tool("brew")
    if brew is None:
        return _blocked(
            context,
            "brew",
            missing(
                "Homebrew",
                "Its installer is a remote shell script that asks for administrator rights, so"
                " SUAR will not run it. Install it yourself from https://brew.sh, or use a"
                " project-local ecosystem instead.",
            ),
        )
    if not need.packages or any(item.constraint.strip() for item in need.packages):
        raise DepsFailure("name the formulae to install; Homebrew does not take constraints")
    prefix = brew.parent.parent
    names = tuple(item.name for item in need.packages)
    return Plan(
        "brew",
        "system",
        str(context.project),
        need.packages,
        steps=(
            Step(
                "install",
                "install",
                "Install formulae into the Homebrew prefix",
                (str(brew), "install", "--formula", *names),
                network=True,
            ),
            Step(
                "verify",
                "verify",
                "List the installed versions",
                (str(brew), "list", "--versions", *names),
            ),
        ),
        environment=(
            ("PATH", context.path(brew)),
            ("HOMEBREW_NO_AUTO_UPDATE", "1"),
            ("HOMEBREW_NO_ANALYTICS", "1"),
            ("HOMEBREW_NO_ENV_HINTS", "1"),
            ("HOMEBREW_NO_INSTALL_CLEANUP", "1"),
            ("HOMEBREW_NO_INSTALL_UPGRADE", "1"),
            ("HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK", "1"),
            ("HOMEBREW_NO_ASK", "1"),
        ),
        writes=(str(prefix), str(Path.home() / "Library/Caches/Homebrew")),
        # Homebrew has no lockfile; bottles are addressed by SHA-256 in its own metadata.
        registry="homebrew/core",
        hosts=BREW_HOSTS,
        # Formula install hooks run outside the sandbox, with the owner's rights.
        build_scripts="unconfined",
        rollback=ROLLBACK_GLOBAL,
        preconditions=_preconditions(context, (), None, (brew,)),
    )


ADAPTERS: Final[dict[Ecosystem, Callable[[Context], Plan]]] = {
    "uv": plan_uv,
    "pip": plan_pip,
    "cargo": plan_cargo,
    "rustup": plan_rustup,
    "npm": plan_npm,
    "pnpm": plan_pnpm,
    "swiftpm": plan_swiftpm,
    "brew": plan_brew,
}
