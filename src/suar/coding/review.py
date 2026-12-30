"""Review a repository without changing it (F14).

Reads files and reports what it finds, each finding with the file, the line and the line's text.
Nothing is executed, installed or written. Every rule states how sure it is: a syntax error is a
fact, a string built into a shell command is likely a defect, a call to ``eval`` only deserves a
look. The tree is fingerprinted before and after, so the report can show that it changed nothing.
"""

from __future__ import annotations

import ast
import hashlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from suar.policy.commands import is_sensitive
from suar.redaction import redact

SKIPPED_DIRECTORIES: Final = frozenset(
    ".git node_modules .venv venv __pycache__ target dist build .tox .mypy_cache .pytest_cache"
    " .ruff_cache .next .gradle Pods DerivedData".split()
)
MAX_FILES: Final = 5000
MAX_FILE_BYTES: Final = 512 * 1024
MAX_TOTAL_BYTES: Final = 64 * 1024 * 1024
MAX_FINDINGS: Final = 300
EXCERPT_CHARS: Final = 200
LANGUAGES: Final = {
    ".py": "Python",
    ".rs": "Rust",
    ".go": "Go",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".swift": "Swift",
    ".java": "Java",
    ".kt": "Kotlin",
    ".c": "C",
    ".h": "C",
    ".cc": "C++",
    ".cpp": "C++",
    ".rb": "Ruby",
    ".sh": "Shell",
    ".sql": "SQL",
    ".html": "HTML",
    ".css": "CSS",
    ".md": "Markdown",
}
MANIFESTS: Final = frozenset(
    "pyproject.toml setup.py setup.cfg requirements.txt uv.lock poetry.lock package.json"
    " package-lock.json pnpm-lock.yaml yarn.lock Cargo.toml Cargo.lock go.mod go.sum Package.swift"
    " Makefile Dockerfile docker-compose.yml build.gradle pom.xml Gemfile".split()
)
ENTRY_NAMES: Final = frozenset(
    "main.py __main__.py manage.py app.py main.rs main.go index.js index.ts main.swift".split()
)
SEVERITY: Final = {"high": 0, "medium": 1, "low": 2, "info": 3}
_MARKER: Final = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
_CONFLICT: Final = re.compile(r"^(<{7} |>{7} |={7}$)")


@dataclass(frozen=True, slots=True)
class Finding:
    rule: str
    severity: str
    certainty: str
    path: str
    line: int
    message: str
    proposal: str


@dataclass(slots=True)
class _Scan:
    languages: dict[str, int] = field(default_factory=dict)
    manifests: list[str] = field(default_factory=list)
    readme: str | None = None
    entry_points: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    lines: dict[tuple[str, int], str] = field(default_factory=dict)
    digests: dict[str, str] = field(default_factory=dict)
    not_read: list[dict[str, str]] = field(default_factory=list)
    files: int = 0
    bytes: int = 0


def _walk(root: Path) -> list[Path]:
    found: list[Path] = []
    for folder, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(d for d in directories if d not in SKIPPED_DIRECTORIES)
        found += [Path(folder) / name for name in sorted(names)]
    return found


def fingerprint(root: Path) -> str:
    """Digest of every file's path, type, size and content, git's own state included."""
    digest = hashlib.sha256()
    for folder, directories, names in os.walk(root, followlinks=False):
        directories.sort()
        for name in sorted(names):
            path = Path(folder) / name
            info = path.lstat()
            digest.update(f"{path.relative_to(root)}\0{info.st_mode}\0{info.st_size}\0".encode())
            if path.is_symlink():
                digest.update(os.readlink(path).encode())
            elif path.is_file():
                with path.open("rb") as stream:
                    digest.update(hashlib.file_digest(stream, "sha256").digest())
    return digest.hexdigest()


class _Python(ast.NodeVisitor):
    def __init__(self, path: str, out: list[Finding]) -> None:
        self._path = path
        self._out = out

    def _add(
        self, node: ast.AST, rule: str, severity: str, certainty: str, message: str, proposal: str
    ) -> None:
        line = int(getattr(node, "lineno", 1))
        self._out.append(Finding(rule, severity, certainty, self._path, line, message, proposal))

    @staticmethod
    def _name(node: ast.expr) -> str:
        if isinstance(node, ast.Name):
            return node.id
        if isinstance(node, ast.Attribute):
            return f"{_Python._name(node.value)}.{node.attr}"
        return ""

    @staticmethod
    def _built(node: ast.expr) -> bool:
        """True when a string is assembled from parts at run time."""
        if isinstance(node, ast.JoinedStr):
            return any(isinstance(part, ast.FormattedValue) for part in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Mod):
            return True
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
        )

    def visit_Call(self, node: ast.Call) -> None:
        name = self._name(node.func)
        first = node.args[0] if node.args else None
        keywords = {item.arg: item.value for item in node.keywords if item.arg}
        shell = keywords.get("shell")
        if name in ("eval", "exec"):
            self._add(
                node,
                "dynamic-code",
                "medium",
                "needs review",
                f"{name}() runs text as code; it is a defect if any part of the text is input.",
                "Parse the value (ast.literal_eval, json) or dispatch on a fixed table.",
            )
        elif name == "os.system" or (
            name.startswith("subprocess.")
            and isinstance(shell, ast.Constant)
            and shell.value is True
        ):
            built = first is not None and not isinstance(first, ast.Constant)
            self._add(
                node,
                "shell-command",
                "high" if built else "low",
                "likely" if built else "needs review",
                "A command line assembled at run time is passed to a shell: command injection"
                " if any part is input."
                if built
                else "A fixed command line is run by a shell.",
                "Pass an argument list and drop shell=True.",
            )
        elif name.endswith(".execute") and first is not None and self._built(first):
            self._add(
                node,
                "sql-built-from-text",
                "high",
                "likely",
                "The SQL statement is assembled from values: SQL injection if any is input.",
                "Use placeholders and pass the values as parameters.",
            )
        elif name in ("pickle.load", "pickle.loads"):
            self._add(
                node,
                "unpickle",
                "medium",
                "needs review",
                "Unpickling runs code chosen by whoever wrote the data.",
                "Use a data-only format for anything that is not your own file.",
            )
        verify = keywords.get("verify")
        if isinstance(verify, ast.Constant) and verify.value is False:
            self._add(
                node,
                "tls-verification-off",
                "medium",
                "likely",
                "Certificate verification is switched off for this request.",
                "Remove verify=False; trust the right CA instead.",
            )
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None:
            self._add(
                node,
                "bare-except",
                "low",
                "confirmed",
                "A bare except also catches KeyboardInterrupt and SystemExit.",
                "Name the exceptions this code can handle.",
            )
        self.generic_visit(node)

    def _defaults(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if isinstance(default, ast.List | ast.Dict | ast.Set):
                self._add(
                    default,
                    "mutable-default",
                    "medium",
                    "confirmed",
                    f"{node.name}() has a mutable default; it is shared between calls.",
                    "Default to None and create the value inside the function.",
                )
        self.generic_visit(node)

    visit_FunctionDef = _defaults
    visit_AsyncFunctionDef = _defaults

    def visit_Assert(self, node: ast.Assert) -> None:
        if isinstance(node.test, ast.Tuple) and node.test.elts:
            self._add(
                node,
                "assert-always-true",
                "medium",
                "confirmed",
                "This assert tests a non-empty tuple, which is always true.",
                "Remove the parentheses: assert condition, message.",
            )
        self.generic_visit(node)

    def visit_Compare(self, node: ast.Compare) -> None:
        for operator, right in zip(node.ops, node.comparators, strict=True):
            literal = isinstance(right, ast.Constant) and isinstance(right.value, str | int | float)
            if isinstance(operator, ast.Is | ast.IsNot) and literal:
                if not isinstance(right.value, bool):  # type: ignore[attr-defined]
                    self._add(
                        node,
                        "identity-comparison",
                        "medium",
                        "confirmed",
                        "'is' compares identity, not value; with a literal the result is"
                        " unreliable.",
                        "Compare with == or !=.",
                    )
        self.generic_visit(node)


def _text_rules(path: str, text: str, out: list[Finding]) -> None:
    for number, line in enumerate(text.splitlines(), 1):
        if redact(line) != line:
            out.append(
                Finding(
                    "possible-credential",
                    "high",
                    "needs review",
                    path,
                    number,
                    "This line matches a credential pattern. The value is not shown.",
                    "If it is real: revoke it, remove it from history, load it from the"
                    " environment or the Keychain.",
                )
            )
        elif _CONFLICT.match(line):
            out.append(
                Finding(
                    "merge-conflict-marker",
                    "high",
                    "confirmed",
                    path,
                    number,
                    "An unresolved merge conflict marker.",
                    "Resolve the conflict.",
                )
            )
        elif _MARKER.search(line):
            out.append(
                Finding(
                    "open-marker",
                    "info",
                    "confirmed",
                    path,
                    number,
                    "A note left in the code.",
                    "Decide whether it is still open.",
                )
            )


def _read(path: Path, relative: str, scan: _Scan) -> str | None:
    if path.is_symlink():
        scan.not_read.append({"path": relative, "why": "symbolic link, not followed"})
        return None
    if is_sensitive(path):
        scan.not_read.append({"path": relative, "why": "credential file; present, not read"})
        return None
    size = path.stat().st_size
    if size > MAX_FILE_BYTES or scan.bytes + size > MAX_TOTAL_BYTES:
        scan.not_read.append({"path": relative, "why": "too large for this review"})
        return None
    data = path.read_bytes()
    scan.bytes += len(data)
    scan.digests[relative] = hashlib.sha256(data).hexdigest()
    if b"\0" in data[:8192]:
        return None
    return data.decode("utf-8", "replace")


def review(root: Path) -> dict[str, object]:
    before = fingerprint(root)
    scan = _Scan()
    paths = _walk(root)
    for path in paths[:MAX_FILES]:
        relative = str(path.relative_to(root))
        scan.files += 1
        language = LANGUAGES.get(path.suffix.lower())
        if language:
            scan.languages[language] = scan.languages.get(language, 0) + 1
        if path.name in MANIFESTS:
            scan.manifests.append(relative)
        if scan.readme is None and path.name.lower().startswith("readme"):
            scan.readme = relative
        try:
            text = _read(path, relative, scan)
        except OSError:
            scan.not_read.append({"path": relative, "why": "could not be read"})
            continue
        if text is None:
            continue
        found: list[Finding] = []
        if path.suffix == ".py":
            try:
                tree = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError) as error:
                line = int(getattr(error, "lineno", 1) or 1)
                detail = getattr(error, "msg", None) or type(error).__name__
                found.append(
                    Finding(
                        "syntax-error",
                        "high",
                        "confirmed",
                        relative,
                        line,
                        f"Python cannot parse this file: {detail}.",
                        "Correct the syntax; the module cannot be imported as it is.",
                    )
                )
            else:
                _Python(relative, found).visit(tree)
                if '__name__ == "__main__"' in text or "__name__ == '__main__'" in text:
                    scan.entry_points.append(relative)
        if path.name in ENTRY_NAMES and relative not in scan.entry_points:
            scan.entry_points.append(relative)
        if (
            language
            or path.name in MANIFESTS
            or path.suffix in ("", ".txt", ".toml", ".yml", ".yaml", ".json", ".env", ".cfg")
        ):
            _text_rules(relative, text, found)
        lines = text.splitlines()
        for finding in found:
            if 0 < finding.line <= len(lines):
                scan.lines[(finding.path, finding.line)] = lines[finding.line - 1]
        scan.findings += found
    after = fingerprint(root)
    ordered = sorted(scan.findings, key=lambda f: (SEVERITY[f.severity], f.path, f.line, f.rule))
    findings = [
        {
            "id": f"F{number}",
            "rule": item.rule,
            "severity": item.severity,
            "certainty": item.certainty,
            "path": item.path,
            "line": item.line,
            # The line as it is in the file, apart from redaction and length.
            "excerpt": redact(scan.lines.get((item.path, item.line), "").strip())[:EXCERPT_CHARS],
            "file_sha256": scan.digests.get(item.path),
            "message": item.message,
            "proposal": item.proposal,
        }
        for number, item in enumerate(ordered[:MAX_FINDINGS], 1)
    ]
    limits = [
        "Static reading only: nothing was executed, no tests were run, no dependency was"
        " installed or inspected.",
        "Rules are pattern checks. 'likely' and 'needs review' findings must be confirmed by a"
        " person; the absence of a finding is not evidence of the absence of a defect.",
    ]
    if len(paths) > MAX_FILES:
        limits.append(f"{len(paths) - MAX_FILES} files beyond the first {MAX_FILES} were not read.")
    if len(ordered) > MAX_FINDINGS:
        limits.append(f"{len(ordered) - MAX_FINDINGS} lower-ranked findings are not listed.")
    return {
        "root": str(root),
        "inventory": {
            "files": scan.files,
            "bytes_read": scan.bytes,
            "languages": dict(sorted(scan.languages.items(), key=lambda item: -item[1])),
            "manifests": scan.manifests[:50],
            "readme": scan.readme,
            "entry_points": scan.entry_points[:50],
            "git_repository": (root / ".git").exists(),
        },
        "findings": findings,
        "counts": {
            severity: sum(1 for item in ordered if item.severity == severity)
            for severity in SEVERITY
        },
        "not_read": scan.not_read[:100],
        "limits": limits,
        "unchanged": {"before": before, "after": after, "equal": before == after},
        "modified": False,
    }
