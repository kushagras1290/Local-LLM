"""Classification of concrete argv vectors.

This decides whether the owner is asked. It is not the containment boundary: commands that run
without asking are additionally confined by ``suar.adapters.sandbox``, so a misjudged "read-only"
command still cannot write, reach the network or read credential stores.
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from suar.policy.scope import Effect

FORBIDDEN = {
    **dict.fromkeys(
        ("sudo", "su", "doas", "login", "visudo", "dseditgroup"), "PRIVILEGE_ESCALATION"
    ),
    **dict.fromkeys(
        ("csrutil", "spctl", "tccutil", "nvram", "kmutil", "kextload", "bputil"),
        "SECURITY_CONTROL_CHANGE",
    ),
    "security": "CREDENTIAL_STORE_ACCESS",
    "suar": "SELF_AUTHORIZATION",
    "suar-supervisor": "SELF_AUTHORIZATION",
}
# Programs that start work outside any sandbox: through LaunchServices, launchd, Apple events or
# the system schedulers. The owner is asked every time, whatever the scope grants.
LAUNCHERS = (
    "/bin/launchctl",
    "/usr/bin/open",
    "/usr/bin/osascript",
    "/usr/bin/at",
    "/usr/bin/crontab",
)
LEAVES_SANDBOX = "LEAVES_SANDBOX"
WRAPPERS = frozenset(
    "env xargs nohup time nice sh bash zsh dash ksh csh tcsh fish osascript script expect command"
    " caffeinate arch launchctl open at batch crontab parallel watch".split()
)
READ = frozenset(
    "ls cat head tail wc file stat du df uname sw_vers uptime vm_stat which basename dirname cksum"
    " shasum md5 cmp diff true false echo printf pwd grep egrep fgrep rg sort uniq cut tr nl id"
    " whoami date sysctl memory_pressure tree jq".split()
)
REVERSIBLE = frozenset(("mkdir", "touch"))
IRREVERSIBLE = frozenset("rm rmdir unlink shred dd diskutil newfs_apfs kill killall pkill".split())
NETWORK = frozenset(
    "curl wget ssh scp sftp rsync nc ncat ftp telnet ping dig nslookup host gh aws gcloud az"
    " docker kubectl vercel netlify wrangler".split()
)
TEST_TOOLS = frozenset(
    "pytest ruff mypy pyright tsc eslint prettier vitest jest make cmake ctest ninja".split()
)
SUBCOMMANDS: dict[str, dict[str, Effect]] = {
    "git": {
        **dict.fromkeys(
            (
                "status",
                "log",
                "diff",
                "show",
                "rev-parse",
                "ls-files",
                "blame",
                "describe",
                "shortlog",
                "cat-file",
                "ls-tree",
                "merge-base",
            ),
            "READ",
        ),
        # "init" is absent: it writes hooks and config, which run later outside any sandbox.
        **dict.fromkeys(("add", "commit"), "REVERSIBLE"),
        **dict.fromkeys(("reset", "clean", "checkout", "restore", "rebase"), "IRREVERSIBLE"),
        **dict.fromkeys(("push", "fetch", "pull", "clone", "ls-remote"), "EXTERNAL"),
    },
    "cargo": dict.fromkeys(
        ("check", "test", "build", "clippy", "fmt", "doc", "metadata", "tree", "bench"),
        "REVERSIBLE",
    ),
    "swift": dict.fromkeys(("build", "test"), "REVERSIBLE"),
    "go": dict.fromkeys(("build", "test", "vet", "fmt"), "REVERSIBLE"),
    "npm": dict.fromkeys(("test", "run"), "REVERSIBLE"),
    "pnpm": dict.fromkeys(("test", "run"), "REVERSIBLE"),
    "yarn": dict.fromkeys(("test", "run"), "REVERSIBLE"),
}
PROJECT_INSTALL = {
    "cargo": {"add", "update", "fetch", "remove", "generate-lockfile"},
    "uv": {"add", "sync", "lock", "remove"},
    "npm": {"ci", "install", "i", "add", "update"},
    "pnpm": {"install", "add", "i", "update"},
    "yarn": {"install", "add"},
    "go": {"get", "mod"},
}
GLOBAL_INSTALL = {
    "brew": {"install", "upgrade", "uninstall", "reinstall", "tap", "link", "unlink", "cask"},
    "cargo": {"install", "uninstall"},
    "gem": {"install", "uninstall", "update"},
    "pip": {"install", "uninstall"},
    "pip3": {"install", "uninstall"},
    "pipx": {"install", "uninstall", "upgrade"},
    "uv": {"tool", "python", "self", "pip"},
    "go": {"install"},
    "softwareupdate": {"-i", "--install"},
}
FIND_ACTIONS = frozenset(
    ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls")
)
SENSITIVE_HOME = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".config/git/credentials",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".gem/credentials",
    ".terraform.d/credentials.tfrc.json",
    ".config/op",
    ".azure",
    ".vault-token",
    ".pgpass",
    ".cache/huggingface/token",
    ".zsh_history",
    ".zsh_sessions",
    ".bash_history",
    ".config/gh",
    ".config/gcloud",
    ".claude",
    ".claude.json",
    ".codex",
    ".copilot",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Messages",
    "Library/Mail",
    "Library/Safari",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Firefox",
)
# File names that usually hold secrets. The sandbox uses the same list.
SENSITIVE_NAMES = (
    r"(\.env(\..+)?|id_(rsa|dsa|ecdsa|ed25519)|.+\.(pem|p12|pfx|key|keychain-db)|credentials|"
    r"\.netrc|\.npmrc|\.pypirc|\.git-credentials)"
)
_SENSITIVE_NAME = re.compile(rf"(?i)^{SENSITIVE_NAMES}$")
# Installed packages ship public certificates under these; they are not the owner's secrets.
PACKAGE_FOLDERS = ("site-packages", "node_modules")
MAX_SWEPT_ENTRIES = 20_000


@dataclass(slots=True)
class Classification:
    effect: Effect = "UNKNOWN"
    forbidden: list[str] = field(default_factory=list)
    confirm: list[str] = field(default_factory=list)
    needs_network: bool = False
    outside_roots: list[str] = field(default_factory=list)
    destinations: list[str] = field(default_factory=list)


def is_within(path: Path, roots: tuple[str, ...]) -> bool:
    return any(path == Path(root) or Path(root) in path.parents for root in roots)


def fold(text: str) -> str:
    """Spelling-independent form: the default macOS volume ignores case and normalization."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", text).casefold())


def overlaps(first: Path, second: Path) -> bool:
    """True when one existing directory is, contains or lies inside the other.

    Compares identities, not names, so no alternative spelling or link can hide an overlap.
    """

    def contains(outer: Path, inner: Path) -> bool:
        return any(item.exists() and item.samefile(outer) for item in (inner, *inner.parents))

    if not (first.exists() and second.exists()):
        return False
    return contains(first, second) or contains(second, first)


def is_sensitive(path: Path) -> bool:
    path, home = Path(fold(str(path))), Path(fold(str(Path.home())))
    if any(is_within(path, (str(home / fold(item)),)) for item in SENSITIVE_HOME):
        return True
    # A hook or git config edit is deferred code execution. A submodule's or worktree's git
    # directory (.git/modules/x) carries its own hooks and config, however it is put in place.
    if ".git" in path.parts[:-1] and (
        path.name == "config" or {"hooks", "modules", "worktrees"} & set(path.parts)
    ):
        return True
    # So is .git itself: moved aside and replaced, it brings its own hooks and config.
    if path.name == ".git":
        return True
    return bool(_SENSITIVE_NAME.match(path.name))


def _path_candidates(argument: str, cwd: Path) -> list[Path]:
    """Interpret one argument every way a program is likely to read it as a path."""
    texts = [argument]
    if argument.startswith("-"):
        if "=" in argument:
            texts.append(argument.split("=", 1)[1])
        for marker in ("/", "~", ".."):
            if marker in argument:
                texts.append(argument[argument.index(marker) :])
        if not argument.startswith("--"):
            # A value glued to short flags: -fnotes, -rf.env. Counted only if it names a file.
            texts += [argument[start:] for start in range(2, min(len(argument), 6))]
    elif "=" in argument:
        texts.append(argument.split("=", 1)[1])
    found: list[Path] = []
    for text in texts:
        if not text or "\0" in text:
            continue
        expanded = Path(text).expanduser() if text.startswith("~") else Path(text)
        target = expanded if expanded.is_absolute() else cwd / expanded
        try:
            # A URL is not a path, unless it climbs out of the directory or a file really is there.
            if "://" in text and ".." not in expanded.parts and not target.exists():
                continue
            # is_symlink: a dangling link is still a way out for whatever writes through it.
            present = target.exists() or target.is_symlink()
            if text.startswith(("/", "~", "..")) or "/" in text or present:
                found.append(target.resolve())
        except OSError, RuntimeError:
            continue
    return found


def _first_word(arguments: list[str]) -> str:
    return next((item for item in arguments if not item.startswith("-")), "")


def _effect(name: str, arguments: list[str], result: Classification) -> Effect:
    word = _first_word(arguments)
    if word in GLOBAL_INSTALL.get(name, ()) or (
        name in {"npm", "pnpm", "yarn"} and {"-g", "--global", "global"} & set(arguments)
    ):
        result.confirm.append("GLOBAL_INSTALL")
        result.needs_network = True
        return "UNKNOWN"
    if word in PROJECT_INSTALL.get(name, ()):
        result.confirm.append("DEPENDENCY_CHANGE")
        result.needs_network = True
        return "REVERSIBLE"
    if name in SUBCOMMANDS:
        # Global options before the subcommand (git -c, cargo --config) can change what runs.
        if not arguments or arguments[0] != word:
            return "UNKNOWN"
        effect = SUBCOMMANDS[name].get(word, "UNKNOWN")
        result.needs_network = effect == "EXTERNAL"
        return effect
    if name == "find":
        return "UNKNOWN" if FIND_ACTIONS & set(arguments) else "READ"
    if name.startswith("python") and arguments[:1] == ["-m"]:
        return "REVERSIBLE" if arguments[1:2] in (["pytest"], ["unittest"]) else "UNKNOWN"
    if name == "memory_pressure" and set(arguments) - {"-Q"}:
        return "UNKNOWN"  # with arguments it applies real memory pressure to the whole machine
    if name in READ:
        return "READ"
    if name in REVERSIBLE or name in TEST_TOOLS:
        return "REVERSIBLE"
    if name in IRREVERSIBLE:
        return "IRREVERSIBLE"
    if name in NETWORK:
        result.needs_network = True
        return "EXTERNAL"
    return "UNKNOWN"


def launch_refusals(arguments: list[str]) -> list[str]:
    """What a launcher is never allowed to do, whatever the scope or the owner's approval."""
    text = fold(" ".join(arguments))
    refused = []
    if "com.suar" in text or "suar.app" in text:
        refused.append("SELF_AUTHORIZATION")
    if "administrator privileges" in " ".join(text.split()):
        refused.append("PRIVILEGE_ESCALATION")
    return refused


def reads_recursively(name: str, arguments: list[str]) -> bool:
    """A search that opens files nobody named."""
    if name == "rg":
        return True
    if name not in ("grep", "egrep", "fgrep", "diff"):
        return False
    return any(
        item in ("--recursive", "--dereference-recursive", "--directories=recurse")
        or (item.startswith("-") and not item.startswith("--") and set("rR") & set(item))
        for item in arguments
    )


def sweeps_over_secrets(arguments: list[str], cwd: Path) -> bool:
    """True when a search below these folders would reach a secret, or is too large to check."""
    named = [found for item in arguments for found in _path_candidates(item, cwd)]
    seen = 0
    for top in [item for item in named if item.is_dir()] or [cwd]:
        for _, folders, files in os.walk(top):
            folders[:] = [item for item in folders if item not in PACKAGE_FOLDERS]
            seen += len(folders) + len(files)
            if seen > MAX_SWEPT_ENTRIES or any(_SENSITIVE_NAME.match(item) for item in files):
                return True
    return False


# Quotes and backslashes too: a quoted name is still the name.
_WORD_BREAKS = re.compile(r"""[\s;|&()`'"\\]+""")


def classify(
    argv: list[str], executable: Path, cwd: Path, roots: tuple[str, ...], *, trusted: bool
) -> Classification:
    """``trusted`` means the executable came from a system or package-manager directory."""
    result = Classification()
    arguments = argv[1:]
    invoked, actual = Path(argv[0]).name, executable.name
    words = [invoked, actual]
    # find with -exec or -ok starts whatever follows, exactly as a wrapper does.
    launcher = fold(invoked) == "find" and bool(FIND_ACTIONS & set(arguments))
    if invoked in WRAPPERS or actual in WRAPPERS or launcher:
        words += [Path(token).name for item in arguments for token in _WORD_BREAKS.split(item)]
    result.forbidden = list(
        dict.fromkeys(FORBIDDEN[word] for word in map(fold, words) if word in FORBIDDEN)
    )
    if trusted or invoked in TEST_TOOLS or invoked.startswith("python"):
        result.effect = _effect(invoked, arguments, result)
    for argument in arguments:
        if "://" in argument:
            host = urlsplit(
                argument[argument.rfind("=") + 1 :] if "=" in argument.split("://")[0] else argument
            ).hostname
            if host:
                result.destinations.append(host)
        for path in _path_candidates(argument, cwd):
            if is_sensitive(path):
                result.confirm.append("SENSITIVE_PATH")
            if not is_within(path, roots) and str(path) != "/dev/null":
                result.outside_roots.append(str(path))
    if reads_recursively(invoked, arguments) and sweeps_over_secrets(arguments, cwd):
        result.confirm.append("SENSITIVE_PATH")
    result.outside_roots = list(dict.fromkeys(result.outside_roots))
    result.confirm = list(dict.fromkeys(result.confirm))
    return result
