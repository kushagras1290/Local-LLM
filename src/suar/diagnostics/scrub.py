"""What a diagnostics bundle may say about this Mac: no secrets, no home paths, no names.

Redaction is pattern based and cannot recognise every secret, so the bundle also leaves content
out by construction (see ``inspect.PAYLOAD_KEYS``). This module only cleans what remains.
"""

from __future__ import annotations

import os
import pwd
import re
from pathlib import Path

from suar.paths import AppPaths
from suar.redaction import redact

HOME_MARK = "~"
ROOT_MARK = "$SUAR_HOME"
LOGS_MARK = "$SUAR_LOGS"
USER_MARK = "<user>"
HOST_MARK = "<host>"
MIN_NAME_CHARS = 3
# Names that are also ordinary words: replacing them would garble text and hide nothing.
COMMON_NAMES = frozenset({"root", "user", "admin", "local", "localhost", "mac", "macbook"})
MAX_TEXT_CHARS = 2000
_OTHER_USERS = re.compile(r"(?i)/Users/(?!Shared(?:/|\b)|<user>)[^/\s\"'\\:,;<>]+")


def _login_name() -> str:
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        return ""


def _word(name: str) -> re.Pattern[str] | None:
    if len(name) < MIN_NAME_CHARS or name.casefold() in COMMON_NAMES:
        return None
    return re.compile(rf"(?i)(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


def _prefix(path: str) -> re.Pattern[str]:
    # Followed by a separator or the end, so /Users/ann does not match inside /Users/anna.
    return re.compile(rf"{re.escape(path)}(?![A-Za-z0-9_.\-])")


class Scrubber:
    """Counts what it changed, so the manifest can say how much was removed."""

    def __init__(
        self,
        paths: AppPaths,
        *,
        home: Path | None = None,
        user: str | None = None,
        host: str | None = None,
    ) -> None:
        home = Path.home() if home is None else home
        marks = {
            **self._spellings(paths.logs, LOGS_MARK),
            **self._spellings(paths.root, ROOT_MARK),
            **self._spellings(home, HOME_MARK),
        }
        # Longest first: the SUAR home usually lies inside the home directory.
        self._prefixes = [
            (_prefix(path), mark)
            for path, mark in sorted(marks.items(), key=lambda item: -len(item[0]))
            if path not in ("", "/")
        ]
        node = os.uname().nodename if host is None else host
        names = [
            (_login_name() if user is None else user, USER_MARK),
            (node, HOST_MARK),
            (node.split(".", 1)[0], HOST_MARK),
        ]
        self._words = [(pattern, mark) for name, mark in names if (pattern := _word(name))]
        self.secrets = 0
        self.private = 0

    @staticmethod
    def _spellings(path: Path, mark: str) -> dict[str, str]:
        found = {str(path): mark}
        try:
            found[str(path.resolve())] = mark
        except OSError, RuntimeError:
            pass
        return found

    def text(self, value: str) -> str:
        cleaned = redact(value)
        if cleaned != value:
            self.secrets += 1
        general = cleaned
        for pattern, mark in self._prefixes:
            # The marks hold no backslash, so they are safe as replacement templates.
            general = pattern.sub(mark, general)
        general = _OTHER_USERS.sub(f"/Users/{USER_MARK}", general)
        for pattern, mark in self._words:
            general = pattern.sub(mark, general)
        if general != cleaned:
            self.private += 1
        return general

    def value(self, value: object) -> object:
        """Scrub every string in a JSON-shaped value, keys included."""
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(str(key)): self.value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.value(item) for item in value]
        if value is None or isinstance(value, bool | int | float):
            return value
        return self.text(str(value))

    def clipped(self, value: str, limit: int = MAX_TEXT_CHARS) -> str:
        text = self.text(value)
        if len(text) <= limit:
            return text
        return f"{text[:limit]}[... {len(text) - limit} characters omitted]"


def visible(text: str) -> str:
    """Escape control characters, so log text cannot drive a terminal that prints it."""
    return "".join(c if c == "\t" or c.isprintable() else f"\\x{ord(c):02x}" for c in text)
