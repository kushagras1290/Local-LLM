"""Symlink-safe filesystem tools (B15).

Paths are resolved once to pick an authorized root, then walked component by component from an
open directory descriptor with O_NOFOLLOW. A symlink swapped in after the check therefore fails
to open instead of redirecting the operation.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import errno
import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import Field

from suar.errors import ToolFailure
from suar.policy.commands import is_sensitive, is_within
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact
from suar.storage.tasks import new_id
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_CONTENT_CHARS = 256 * 1024
MAX_READ_BYTES = 64 * 1024
MAX_ENTRIES = 500
RENAME_EXCL = 0x4
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

PathText = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_libc = ctypes.CDLL(None, use_errno=True)


@dataclass(frozen=True, slots=True)
class Target:
    root: str
    parts: tuple[str, ...]

    @property
    def path(self) -> Path:
        return Path(self.root, *self.parts)


def locate(raw: str, context: ToolContext) -> Target:
    """Map a path to an authorized root. The final component itself is never followed."""
    path = Path(raw)
    if not path.is_absolute():
        raise ToolFailure("path must be absolute")
    if path.name in ("", "..") or ".." in path.parts:
        raise ToolFailure("path may not contain '..'")
    actual = path.parent.resolve() / path.name
    roots = [root for root in context.scope.roots if is_within(actual, (root,))]
    if not roots:
        raise ToolFailure("path is outside the authorized roots", reason="OUTSIDE_SCOPE")
    root = max(roots, key=len)
    return Target(root, actual.relative_to(root).parts)


@contextmanager
def open_parent(target: Target) -> Iterator[int]:
    if not target.parts:
        raise ToolFailure("the operation needs a path below an authorized root")
    descriptor = os.open(target.root, DIRECTORY_FLAGS)
    try:
        for part in target.parts[:-1]:
            child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    except OSError as error:
        raise _failure(error) from error
    finally:
        os.close(descriptor)


def _failure(error: OSError) -> ToolFailure:
    reasons = {
        errno.ENOENT: "path does not exist",
        errno.ELOOP: "path is a symbolic link",
        errno.ENOTDIR: "path crosses a symbolic link or a non-directory",
        errno.EACCES: "permission denied",
        errno.EPERM: "operation not permitted by macOS",
        errno.ENOSPC: "disk is full",
        errno.EEXIST: "destination already exists",
        errno.EISDIR: "path is a directory",
        errno.EXDEV: "source and destination are on different volumes",
    }
    text = reasons.get(error.errno or 0, os.strerror(error.errno or 0))
    return ToolFailure(text, errno=errno.errorcode.get(error.errno or 0, "UNKNOWN"))


def read_regular(parent: int, name: str, limit: int = MAX_FILE_BYTES) -> bytes:
    # O_NONBLOCK so opening a FIFO cannot hang the supervisor.
    descriptor = os.open(
        name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
    )
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ToolFailure("path is not a regular file")
        if info.st_size > limit:
            raise ToolFailure(f"file is larger than {limit} bytes")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ToolFailure(f"file is larger than {limit} bytes")
    return data


def current_digest(target: Target) -> str | None:
    """sha256 of the file, or None when nothing exists there."""
    with open_parent(target) as parent:
        try:
            os.stat(target.parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        return hashlib.sha256(read_regular(parent, target.parts[-1])).hexdigest()


def rename_exclusive(source_fd: int, source: str, target_fd: int, target: str) -> None:
    """Atomic rename that fails instead of replacing an existing destination."""
    result = _libc.renameatx_np(
        ctypes.c_int(source_fd),
        os.fsencode(source),
        ctypes.c_int(target_fd),
        os.fsencode(target),
        ctypes.c_uint(RENAME_EXCL),
    )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def write_atomic(target: Target, data: bytes, expected: str | None) -> None:
    """Replace or create a file, refusing if it changed since ``expected`` was observed."""
    with open_parent(target) as parent:
        name = target.parts[-1]
        mode = 0o644
        if expected is not None:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            mode = stat.S_IMODE(info.st_mode)
        temporary = f".suar-{new_id('w')}"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
            if expected is None:
                rename_exclusive(parent, temporary, parent, name)
            else:
                if hashlib.sha256(read_regular(parent, name)).hexdigest() != expected:
                    raise ToolFailure("file changed concurrently", reason="STALE_REVISION")
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)
        if read_regular(parent, name) != data:
            raise ToolFailure("written content failed verification", reason="VERIFY_FAILED")


def _facts(tool: str, effect: Effect, targets: list[Target], identity: dict[str, object]) -> Facts:
    sensitive = any(is_sensitive(target.path) for target in targets)
    return Facts(
        capability=tool,
        effect=effect,
        confirm=("SENSITIVE_PATH",) if sensitive else (),
        identity=identity,
    )


class ReadArguments(Arguments):
    path: PathText
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(gt=0, le=MAX_READ_BYTES)] = 16384


class FilesRead(Tool[ReadArguments]):
    name = "files.read"
    description = "Read part of one file inside an authorized root. Returns its sha256."
    tags = ("filesystem", "read")
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {"path": "/authorized/root/README.md"}
    arguments = ReadArguments

    def prepare(self, args: ReadArguments, context: ToolContext) -> Prepared:
        target = locate(args.path, context)
        return Prepared(
            facts=_facts(self.name, "READ", [target], {"path": str(target.path)}),
            preview={"summary": "Read a file", "path": str(target.path), "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ReadArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        target = locate(args.path, context)
        with open_parent(target) as parent:
            data = read_regular(parent, target.parts[-1])
        window = data[args.offset : args.offset + args.limit]
        observation: dict[str, object] = {
            "path": str(target.path),
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "offset": args.offset,
            "more": args.offset + len(window) < len(data),
        }
        if b"\0" in window:
            observation["base64"] = base64.b64encode(window[:4096]).decode()
        else:
            observation["text"] = redact(window.decode("utf-8", "replace"))
        return ToolResult("SUCCEEDED", observation)


class ListArguments(Arguments):
    path: PathText


class FilesList(Tool[ListArguments]):
    name = "files.list"
    description = "List one directory inside an authorized root (names, types, sizes)."
    tags = ("filesystem", "read")
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {"path": "/authorized/root"}
    arguments = ListArguments

    def prepare(self, args: ListArguments, context: ToolContext) -> Prepared:
        target = locate(args.path, context)
        return Prepared(
            facts=_facts(self.name, "READ", [target], {"path": str(target.path)}),
            preview={"summary": "List a directory", "path": str(target.path), "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ListArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        target = locate(args.path, context)
        descriptor = os.open(target.root, DIRECTORY_FLAGS)
        try:
            for part in target.parts:
                child = os.open(part, DIRECTORY_FLAGS, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            names = sorted(os.listdir(descriptor))
            entries: list[object] = []
            for name in names[:MAX_ENTRIES]:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                kind = (
                    "dir"
                    if stat.S_ISDIR(info.st_mode)
                    else "symlink"
                    if stat.S_ISLNK(info.st_mode)
                    else "file"
                    if stat.S_ISREG(info.st_mode)
                    else "other"
                )
                entries.append({"name": name, "type": kind, "size": info.st_size})
        except OSError as error:
            raise _failure(error) from error
        finally:
            os.close(descriptor)
        return ToolResult(
            "SUCCEEDED",
            {
                "path": str(target.path),
                "entries": entries,
                "total": len(names),
                "truncated": len(names) > MAX_ENTRIES,
            },
        )


async def _commit_text(
    target: Target, text: str, before: str | None, context: ToolContext
) -> ToolResult:
    artifacts: tuple[str, ...] = ()
    observation: dict[str, object] = {"path": str(target.path), "before_sha256": before}
    if before is not None:
        with open_parent(target) as parent:
            original = read_regular(parent, target.parts[-1])
        if hashlib.sha256(original).hexdigest() != before:
            raise ToolFailure("file changed concurrently", reason="STALE_REVISION")
        snapshot = context.artifacts.put(
            original,
            mime="application/octet-stream",
            task_id=context.task_id,
            action_id=context.action_id,
            purpose=f"snapshot:{context.action_id}",
        )
        artifacts = (snapshot,)
        observation["snapshot_id"] = snapshot
    data = text.encode()
    write_atomic(target, data, before)
    observation |= {"after_sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    return ToolResult("SUCCEEDED", observation, artifacts)


def _mutation(tool: str, summary: str, target: Target, before: str | None, text: str) -> Prepared:
    after = hashlib.sha256(text.encode()).hexdigest()
    return Prepared(
        facts=_facts(
            tool,
            "REVERSIBLE",
            [target],
            {"path": str(target.path), "before": before, "after": after},
        ),
        preview={
            "summary": summary,
            "path": str(target.path),
            "before_sha256": before,
            "after_sha256": after,
            "content": text[:4000],
            "content_truncated": len(text) > 4000,
            "effect": "REVERSIBLE",
            "reversible": True,
            "rollback": "the previous content is kept as an artifact"
            if before
            else "move the new file to the trash",
        },
        timeout_ms=30_000,
        reconcile={"kind": "content", "path": str(target.path), "before": before, "after": after},
    )


class WriteArguments(Arguments):
    path: PathText
    content: Annotated[str, Field(max_length=MAX_CONTENT_CHARS)]
    expected_sha256: Digest | None = None


class FilesWrite(Tool[WriteArguments]):
    name = "files.write"
    description = (
        "Create a file, or replace one when expected_sha256 is its current sha256 (from"
        " files.read). The old content is snapshotted."
    )
    tags = ("filesystem", "write")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/notes.txt",
        "content": "hello\n",
    }
    arguments = WriteArguments

    def prepare(self, args: WriteArguments, context: ToolContext) -> Prepared:
        target = locate(args.path, context)
        before = current_digest(target)
        if before != args.expected_sha256:
            raise ToolFailure(
                "file already exists; pass its current sha256 as expected_sha256"
                if args.expected_sha256 is None
                else "file does not match expected_sha256; read it again",
                reason="STALE_REVISION",
            )
        summary = "Create a file" if before is None else "Replace a file"
        return _mutation(self.name, summary, target, before, args.content)

    async def run(
        self, args: WriteArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        target = locate(args.path, context)
        return await _commit_text(target, args.content, args.expected_sha256, context)


class PatchArguments(Arguments):
    path: PathText
    expected_sha256: Digest
    old: Annotated[str, Field(min_length=1, max_length=MAX_CONTENT_CHARS)]
    new: Annotated[str, Field(max_length=MAX_CONTENT_CHARS)]


class FilesPatch(Tool[PatchArguments]):
    name = "files.patch"
    description = (
        "Replace one exact, unique text fragment in a file. expected_sha256 comes from files.read."
    )
    tags = ("filesystem", "write")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/app.py",
        "expected_sha256": "0" * 64,
        "old": "retries = 1",
        "new": "retries = 3",
    }
    arguments = PatchArguments

    def _patched(self, args: PatchArguments, target: Target) -> str:
        with open_parent(target) as parent:
            data = read_regular(parent, target.parts[-1])
        if hashlib.sha256(data).hexdigest() != args.expected_sha256:
            raise ToolFailure(
                "file does not match expected_sha256; read it again", reason="STALE_REVISION"
            )
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ToolFailure("file is not UTF-8 text") from error
        if (count := text.count(args.old)) != 1:
            raise ToolFailure(f"'old' must occur exactly once; it occurs {count} times")
        return text.replace(args.old, args.new)

    def prepare(self, args: PatchArguments, context: ToolContext) -> Prepared:
        target = locate(args.path, context)
        prepared = _mutation(
            self.name, "Edit a file", target, args.expected_sha256, self._patched(args, target)
        )
        del prepared.preview["content"], prepared.preview["content_truncated"]
        prepared.preview.update(old=args.old, new=args.new)
        return prepared

    async def run(
        self, args: PatchArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        target = locate(args.path, context)
        text = self._patched(args, target)
        return await _commit_text(target, text, args.expected_sha256, context)


def _entry_identity(target: Target) -> dict[str, object]:
    with open_parent(target) as parent:
        info = os.stat(target.parts[-1], dir_fd=parent, follow_symlinks=False)
    return {
        "path": str(target.path),
        "device": info.st_dev,
        "inode": info.st_ino,
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
    }


def _copy_verified(source_fd: int, source: str, target_fd: int, target: str) -> None:
    """Cross-volume move of one regular file: copy, verify, only then remove the source."""
    data = read_regular(source_fd, source)
    mode = stat.S_IMODE(os.stat(source, dir_fd=source_fd, follow_symlinks=False).st_mode)
    descriptor = os.open(
        target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=target_fd
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if read_regular(target_fd, target) != data or read_regular(source_fd, source) != data:
            raise ToolFailure("copy verification failed; the original is intact")
    except BaseException:
        os.unlink(target, dir_fd=target_fd)
        raise
    os.fsync(target_fd)
    os.unlink(source, dir_fd=source_fd)


class MoveArguments(Arguments):
    source: PathText
    destination: PathText


class FilesMove(Tool[MoveArguments]):
    name = "files.move"
    description = (
        "Move or rename a file or directory inside the authorized roots. destination is the full"
        " new path. Never overwrites."
    )
    tags = ("filesystem", "write")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {
        "source": "/authorized/root/a.txt",
        "destination": "/authorized/root/docs/a.txt",
    }
    arguments = MoveArguments

    def prepare(self, args: MoveArguments, context: ToolContext) -> Prepared:
        source, destination = locate(args.source, context), locate(args.destination, context)
        identity = _entry_identity(source)
        with open_parent(destination) as parent:
            with contextlib.suppress(FileNotFoundError):
                os.stat(destination.parts[-1], dir_fd=parent, follow_symlinks=False)
                raise ToolFailure("destination already exists")
        return Prepared(
            facts=_facts(
                self.name,
                "REVERSIBLE",
                [source, destination],
                {"source": identity, "destination": str(destination.path)},
            ),
            preview={
                "summary": "Move an item",
                "source": str(source.path),
                "destination": str(destination.path),
                "effect": "REVERSIBLE",
                "reversible": True,
                "rollback": "move it back",
            },
            timeout_ms=self.timeout_ms,
            reconcile={
                "kind": "move",
                "source": str(source.path),
                "destination": str(destination.path),
                "device": identity["device"],
                "inode": identity["inode"],
            },
        )

    async def run(
        self, args: MoveArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        source, destination = locate(args.source, context), locate(args.destination, context)
        with open_parent(source) as source_fd, open_parent(destination) as target_fd:
            try:
                rename_exclusive(source_fd, source.parts[-1], target_fd, destination.parts[-1])
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                _copy_verified(source_fd, source.parts[-1], target_fd, destination.parts[-1])
            os.fsync(target_fd)
        return ToolResult(
            "SUCCEEDED", {"source": str(source.path), "destination": str(destination.path)}
        )


class TrashArguments(Arguments):
    path: PathText


class FilesTrash(Tool[TrashArguments]):
    name = "files.trash"
    description = "Move a file or directory to the macOS Trash. Nothing is permanently deleted."
    tags = ("filesystem", "write", "delete")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {"path": "/authorized/root/old.txt"}
    arguments = TrashArguments

    @staticmethod
    def _trash(context: ToolContext) -> Path:
        configured = context.config.execution.trash_directory
        return Path(configured) if configured else Path.home() / ".Trash"

    def prepare(self, args: TrashArguments, context: ToolContext) -> Prepared:
        target = locate(args.path, context)
        identity = _entry_identity(target)
        # The action id makes the destination unique and lets recovery find it.
        name = f"{target.path.stem} {context.action_id[-8:]}{target.path.suffix}"
        destination = self._trash(context) / name
        return Prepared(
            facts=_facts(self.name, "REVERSIBLE", [target], {"source": identity}),
            preview={
                "summary": "Move an item to the Trash",
                "path": str(target.path),
                "destination": str(destination),
                "effect": "REVERSIBLE",
                "reversible": True,
                "rollback": "move it back from the Trash",
            },
            timeout_ms=self.timeout_ms,
            reconcile={
                "kind": "move",
                "source": str(target.path),
                "destination": str(destination),
                "device": identity["device"],
                "inode": identity["inode"],
            },
        )

    async def run(
        self, args: TrashArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        target = locate(args.path, context)
        destination = Path(str(prepared.preview["destination"]))
        with open_parent(target) as source_fd:
            trash_fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                rename_exclusive(source_fd, target.parts[-1], trash_fd, destination.name)
            finally:
                os.close(trash_fd)
        return ToolResult("SUCCEEDED", {"path": str(target.path), "trashed_to": str(destination)})


def reconcile_files(record: dict[str, object]) -> str:
    """Decide from disk state whether an interrupted file action happened."""
    if record.get("kind") == "content":
        path = Path(str(record["path"]))
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        except OSError:
            return "UNKNOWN"
        if digest == record["after"]:
            return "SUCCEEDED"
        return "FAILED" if digest == record["before"] else "UNKNOWN"
    if record.get("kind") == "move":
        identity = (record["device"], record["inode"])

        def matches(raw: object) -> bool:
            try:
                info = Path(str(raw)).lstat()
            except OSError:
                return False
            return (info.st_dev, info.st_ino) == identity

        at_source, at_destination = matches(record["source"]), matches(record["destination"])
        if at_destination and not at_source:
            return "SUCCEEDED"
        if at_source and not Path(str(record["destination"])).exists():
            return "FAILED"
    return "UNKNOWN"
