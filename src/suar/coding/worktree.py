"""Task-owned worktrees in a SUAR-owned repository (B16).

The owner's repository is only ever read. ``git worktree add`` there would write a branch, a
worktree entry and objects into their ``.git``; instead each run gets a bare repository of its own
under SUAR's state directory, holding one parentless commit with the files of the base commit,
and the worktree and its branch live in that. Nothing of the owner's - working tree, index,
branches, hooks, configuration, object store - changes, and the agent receives neither history
nor anything untracked.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tarfile
from collections import OrderedDict, deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Final

from suar.canonical import canonical_hash
from suar.coding.git import Git, GitError
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.policy.commands import fold, is_sensitive, is_within
from suar.redaction import contains_secret, redact

BASE_REF: Final = re.compile(r"^(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._/\-]{0,199}$")
RUN_ID: Final = re.compile(r"^cr-[0-9a-f]{32}$")
SUBMODULE: Final = "160000"
SYMLINK: Final = "120000"
SCAN_FILE_BYTES: Final = 256 * 1024
SCAN_TOTAL_BYTES: Final = 24 * 1024 * 1024
SCAN_CACHE: Final = 16
BINARY_PROBE: Final = 8192
# The kernel gives up on a path after 32 links; a longer chain leads nowhere at all.
MAX_HOPS: Final = 40
MAX_ALTERNATES: Final = 32
MAX_ALTERNATES_BYTES: Final = 64 * 1024
EPOCH: Final = "2000-01-01T00:00:00Z"


@dataclass(frozen=True, slots=True)
class Entry:
    path: str
    mode: str
    blob: str
    size: int


@dataclass(frozen=True, slots=True)
class Status:
    head: str
    digest: str
    modified: int
    untracked: int


@dataclass(frozen=True, slots=True)
class RepoFacts:
    """What a delegation would start from, read from the owner's repository without writing."""

    root: Path
    objects: Path
    branch: str | None
    base_ref: str
    base_commit: str
    base_tree: str
    # Files the agent would receive.
    entries: tuple[Entry, ...]
    # Tracked files kept back, each with the reason.
    withheld: tuple[tuple[str, str], ...]
    submodules: tuple[str, ...]
    lfs: bool
    unscanned: int
    status: Status
    remotes: tuple[str, ...]

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.entries)

    def scope_hash(self) -> str:
        """Pins exactly which content leaves: the tree, minus what is kept back."""
        return canonical_hash({"tree": self.base_tree, "withheld": [p for p, _ in self.withheld]})


@dataclass(frozen=True, slots=True)
class Change:
    status: str
    path: str


def _records(data: bytes) -> list[str]:
    return [item.decode("utf-8", "surrogateescape") for item in data.split(b"\0") if item]


def _encode(paths: list[str]) -> bytes:
    return b"".join(path.encode("utf-8", "surrogateescape") + b"\0" for path in paths)


def way_out(link: str, links: dict[str, str]) -> tuple[str, ...] | None:
    """The links followed from ``link`` if together they leave the tree, otherwise None.

    One link may go through another (``up -> here/..`` with ``here -> .``), so the target is
    walked a component at a time rather than normalised as text.
    """
    names = {fold(name): name for name in links}
    followed = [link]
    place = list(PurePosixPath(link).parent.parts)
    if links[link].startswith("/"):
        return (link,)
    pending = deque(links[link].split("/"))
    while pending:
        part = pending.popleft()
        if part in ("", "."):
            continue
        if part == "..":
            if not place:
                return tuple(followed)
            place.pop()
            continue
        place.append(part)
        through = names.get(fold("/".join(place)))
        if through is None:
            continue
        followed.append(through)
        if links[through].startswith("/"):
            return tuple(followed)
        if len(followed) > MAX_HOPS:
            return None
        place.pop()
        pending.extendleft(reversed(links[through].split("/")))
    return None


def _outside_stores(objects: Path, allowed: tuple[str, ...]) -> bool:
    """True when the object store reaches, by a link or an alternate, a place not allowed."""
    pending, seen = [objects], 0
    while pending:
        store = pending.pop().resolve()
        seen += 1
        if seen > MAX_ALTERNATES or not is_within(store, allowed):
            return True
        for folder, directories, files in os.walk(store):
            for name in (*directories, *files):
                item = Path(folder) / name
                if item.is_symlink() and not is_within(item.resolve(), allowed):
                    return True
        listing = store / "info" / "alternates"
        if not listing.exists():
            continue
        if not listing.is_file() or listing.stat().st_size > MAX_ALTERNATES_BYTES:
            return True
        for line in listing.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
            if line.startswith('"'):
                return True
            if line and not line.startswith("#"):
                pending.append(store / line)
    return False


@dataclass(frozen=True, slots=True)
class Worktree:
    run_id: str
    home: Path
    base: str
    branch: str
    git: Git

    @property
    def repo(self) -> Path:
        return self.home / "repo"

    @property
    def tree(self) -> Path:
        return self.home / "tree"

    @property
    def scratch(self) -> Path:
        return self.home / "tmp"

    def _in_tree(self) -> list[str]:
        # Explicit, so that nothing the agent left in the tree decides which repository is used.
        return ["--git-dir", str(self.repo / "worktrees" / "tree"), "--work-tree", str(self.tree)]

    def _in_repo(self) -> list[str]:
        return ["--git-dir", str(self.repo)]

    def snapshot(self, message: str) -> str:
        """Record the tree as it is now on the task branch. Returns the commit."""
        self.git.run([*self._in_tree(), "add", "--all", "--", "."], cwd=self.tree)
        self.git.run(
            [*self._in_tree(), "commit", "--quiet", "--allow-empty", "--no-verify", "-m", message],
            cwd=self.tree,
        )
        return self.git.text([*self._in_tree(), "rev-parse", "--verify", "HEAD"])

    def changes(self, old: str, new: str) -> list[Change]:
        options = ["--name-status", "-z", "--no-renames", "--no-ext-diff"]
        done = self.git.run([*self._in_repo(), "diff", *options, old, new])
        fields = _records(done.stdout)
        return [Change(fields[i], fields[i + 1]) for i in range(0, len(fields) - 1, 2)]

    def manifest(self, commit: str) -> dict[str, tuple[str, str]]:
        """path -> (mode, object) for every file in a commit."""
        done = self.git.run([*self._in_repo(), "ls-tree", "-r", "-z", "--full-tree", commit])
        found: dict[str, tuple[str, str]] = {}
        for record in _records(done.stdout):
            meta, path = record.split("\t", 1)
            mode, _, blob = meta.split(" ")
            found[path] = (mode, blob)
        return found

    def escaping_chains(self, commit: str) -> dict[str, tuple[str, ...]]:
        """Each link that leads out of the tree, with every link it goes through."""
        links = [
            (path, blob) for path, (mode, blob) in self.manifest(commit).items() if mode == SYMLINK
        ]
        if not links:
            return {}
        done = self.git.run(
            [*self._in_repo(), "cat-file", "--batch"],
            stdin="".join(f"{blob}\n" for _, blob in links).encode(),
        )
        targets: dict[str, str] = {}
        offset = 0
        for path, _ in links:
            line_end = done.stdout.index(b"\n", offset)
            size = int(done.stdout[offset:line_end].split()[2])
            data = done.stdout[line_end + 1 : line_end + 1 + size]
            targets[path] = data.decode("utf-8", "surrogateescape")
            offset = line_end + 2 + size
        chains = {path: way_out(path, targets) for path in targets}
        return {path: chain for path, chain in chains.items() if chain is not None}

    def escaping_links(self, commit: str) -> list[str]:
        return sorted(self.escaping_chains(commit))

    def restore(self, existing: list[str], added: list[str]) -> None:
        """Put paths back to the base: rewrite those it has, remove those it never had."""
        options = ["--pathspec-from-file=-", "--pathspec-file-nul"]
        if existing:
            self.git.run(
                [*self._in_tree(), "checkout", "--quiet", self.base, *options],
                cwd=self.tree,
                stdin=_encode(existing),
            )
        if added:
            self.git.run(
                [*self._in_tree(), "rm", "--quiet", "--force", *options],
                cwd=self.tree,
                stdin=_encode(added),
            )

    def diff(self, commit: str) -> bytes:
        """A patch from the base to ``commit`` that ``git apply`` accepts, binary files included."""
        target = self.home / "candidate.patch"
        options = ["--binary", "--full-index", "--find-renames", "--no-ext-diff"]
        options += ["--no-textconv", "--no-color", f"--output={target}"]
        self.git.run([*self._in_repo(), "diff", *options, self.base, commit])
        try:
            return target.read_bytes()
        finally:
            target.unlink(missing_ok=True)

    def summary(self, commit: str) -> list[dict[str, object]]:
        """Per file: lines added and deleted (None for binary) and the old name of a rename."""
        options = ["--numstat", "-z", "--find-renames", "--no-ext-diff"]
        done = self.git.run([*self._in_repo(), "diff", *options, self.base, commit])
        fields = done.stdout.split(b"\0")
        rows: list[dict[str, object]] = []
        index = 0
        while index < len(fields) and fields[index]:
            added, deleted, path = fields[index].decode("utf-8", "surrogateescape").split("\t", 2)
            row: dict[str, object] = {
                "added": int(added) if added.isdigit() else None,
                "deleted": int(deleted) if deleted.isdigit() else None,
            }
            if path:
                row["path"] = path
                index += 1
            else:
                row["renamed_from"] = fields[index + 1].decode("utf-8", "surrogateescape")
                row["path"] = fields[index + 2].decode("utf-8", "surrogateescape")
                index += 3
            rows.append(row)
        return rows

    def export(self, commit: str, destination: Path) -> list[str]:
        """Write a commit's files to a new directory. Returns members that were not written."""
        archive = self.home / f"export-{destination.name}.tar"
        self.git.run([*self._in_repo(), "archive", "--format=tar", f"--output={archive}", commit])
        destination.mkdir(mode=0o700, parents=True)
        skipped: list[str] = []
        try:
            with tarfile.open(archive) as bundle:
                for member in bundle:
                    try:
                        bundle.extract(member, destination, filter="data")
                    except tarfile.FilterError:
                        # A link out of the tree, or a device: not something a test may follow.
                        skipped.append(member.name)
        finally:
            archive.unlink(missing_ok=True)
        return skipped

    def measure(self, max_files: int, max_bytes: int) -> str | None:
        """Why the tree is too large to record, or None. Stops counting at the limit."""
        files = size = 0
        pending = [self.tree]
        while pending:
            with os.scandir(pending.pop()) as listing:
                for item in listing:
                    if item.is_dir(follow_symlinks=False):
                        pending.append(Path(item.path))
                        continue
                    files += 1
                    size += item.stat(follow_symlinks=False).st_size
                    if files > max_files:
                        return f"more than {max_files} files"
                    if size > max_bytes:
                        return f"more than {max_bytes} bytes"
        return None


class Worktrees:
    def __init__(self, paths: AppPaths, *, max_files: int, max_bytes: int) -> None:
        self._paths = paths
        self._max_files = max_files
        self._max_bytes = max_bytes
        self._scans: OrderedDict[str, tuple[tuple[tuple[str, str], ...], bool, int]] = OrderedDict()

    @property
    def root(self) -> Path:
        return self._paths.root / "worktrees"

    def _reader(self) -> Git:
        """git that can write nowhere but an empty directory of SUAR's."""
        scratch = self.root / ".read"
        scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
        return Git(self._paths, scratch.resolve())

    def home(self, run_id: str) -> Path:
        if not RUN_ID.match(run_id):
            raise ToolFailure("not a delegation run id")
        return self.root.resolve() / run_id

    # -- reading the owner's repository --------------------------------------------------------

    def status(self, repo: Path) -> Status:
        git = self._reader()
        head = git.text(["-C", str(repo), "rev-parse", "--verify", "HEAD^{commit}"])
        # A submodule has a configuration of its own, with commands of its own: not looked into.
        options = ["--porcelain=v1", "-z", "--untracked-files=normal", "--ignore-submodules=all"]
        done = git.run(["-C", str(repo), "status", *options])
        records = _records(done.stdout)
        untracked = sum(record.startswith("??") for record in records)
        digest = hashlib.sha256(head.encode() + b"\0" + done.stdout).hexdigest()
        return Status(head, digest, len(records) - untracked, untracked)

    def inspect(self, repo: Path, base_ref: str, *, within: tuple[str, ...] = ()) -> RepoFacts:
        """``within``: the authorized roots. Git data must lie in them or in ``repo`` itself."""
        if not BASE_REF.match(base_ref):
            raise ToolFailure("base_ref must be a branch, tag or commit name")
        if re.search(r"[\x00-\x1f\"]", str(repo)):
            raise ToolFailure("the repository path contains control characters or quotes")
        git = self._reader()
        at = ["-C", str(repo)]
        top = git.run([*at, "rev-parse", "--show-toplevel"], check=False)
        if not top.ok or Path(top.text().strip()).resolve() != repo:
            raise ToolFailure(
                "repo must be the top directory of a git repository", reason="NOT_A_REPOSITORY"
            )
        if not git.run([*at, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"], check=False).ok:
            raise ToolFailure("the repository has no commit yet", reason="BASE_NOT_FOUND")
        branch = git.run([*at, "symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
        if base_ref == "HEAD" and not branch.ok:
            raise ToolFailure(
                "HEAD is detached; name the branch or commit to start from as base_ref",
                reason="DETACHED_HEAD",
            )
        found = git.run(
            [*at, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{base_ref}^{{commit}}"],
            check=False,
        )
        if not found.ok:
            raise ToolFailure(f"no commit named {base_ref!r}", reason="BASE_NOT_FOUND")
        commit = found.text().strip()
        tree = git.text([*at, "rev-parse", "--verify", f"{commit}^{{tree}}"])
        # A ``.git`` that is a file, a link or borrows objects can name any repository on disk.
        allowed = (str(repo), *within)
        private = Path(git.text([*at, "rev-parse", "--absolute-git-dir"])).resolve()
        common = (repo / git.text([*at, "rev-parse", "--git-common-dir"])).resolve()
        objects = (common / "objects").resolve()
        if not (is_within(private, allowed) and is_within(common, allowed)) or _outside_stores(
            objects, allowed
        ):
            raise ToolFailure(
                "the repository's git data is outside the authorized roots", reason="OUTSIDE_SCOPE"
            )
        entries, submodules = self._entries(git, at, commit)
        withheld, lfs, unscanned = self._scan(git, at, repo, tree, entries)
        kept = {path for path, _ in withheld}
        remotes = git.run(
            [*at, "config", "--local", "--get-regexp", r"^remote\..*\.url$"], check=False
        )
        return RepoFacts(
            root=repo,
            objects=objects,
            branch=branch.text().strip() if branch.ok else None,
            base_ref=base_ref,
            base_commit=commit,
            base_tree=tree,
            entries=tuple(entry for entry in entries if entry.path not in kept),
            withheld=withheld,
            submodules=submodules,
            lfs=lfs,
            unscanned=unscanned,
            status=self.status(repo),
            remotes=tuple(redact(line) for line in remotes.text().splitlines()[:20]),
        )

    def _entries(self, git: Git, at: list[str], commit: str) -> tuple[list[Entry], tuple[str, ...]]:
        done = git.run([*at, "ls-tree", "-r", "-z", "-l", "--full-tree", commit], cap=64 * 1024**2)
        entries: list[Entry] = []
        submodules: list[str] = []
        for record in _records(done.stdout):
            meta, path = record.split("\t", 1)
            mode, kind, blob, size = meta.split()
            if kind == "commit" or mode == SUBMODULE:
                submodules.append(path)
            else:
                entries.append(Entry(path, mode, blob, int(size)))
        if len(entries) > self._max_files:
            raise ToolFailure(
                f"the repository has more than {self._max_files} files", reason="TOO_LARGE"
            )
        if sum(entry.size for entry in entries) > self._max_bytes:
            raise ToolFailure(
                f"the repository is larger than {self._max_bytes} bytes", reason="TOO_LARGE"
            )
        return entries, tuple(submodules)

    def _scan(
        self, git: Git, at: list[str], repo: Path, tree: str, entries: list[Entry]
    ) -> tuple[tuple[tuple[str, str], ...], bool, int]:
        """Tracked files that must not be handed over: credential files and files holding one.

        The result depends only on the tree, which a commit id fixes, so it is kept.
        """
        if tree in self._scans:
            self._scans.move_to_end(tree)
            return self._scans[tree]
        withheld = [
            (entry.path, "credential file name")
            for entry in entries
            if is_sensitive(repo / entry.path)
        ]
        named = {path for path, _ in withheld}
        chosen: list[Entry] = []
        budget, unscanned = SCAN_TOTAL_BYTES, 0
        for entry in entries:
            if entry.path in named or entry.mode == SYMLINK:
                continue
            if entry.size > SCAN_FILE_BYTES or entry.size > budget:
                unscanned += 1
                continue
            budget -= entry.size
            chosen.append(entry)
        lfs = False
        if chosen:
            done = git.run(
                [*at, "cat-file", "--batch"],
                stdin="".join(f"{entry.blob}\n" for entry in chosen).encode(),
                cap=SCAN_TOTAL_BYTES + 256 * len(chosen),
            )
            offset = 0
            for entry in chosen:
                line_end = done.stdout.index(b"\n", offset)
                size = int(done.stdout[offset:line_end].split()[2])
                data = done.stdout[line_end + 1 : line_end + 1 + size]
                offset = line_end + 2 + size
                if b"\0" in data[:BINARY_PROBE]:
                    continue
                text = data.decode("utf-8", "replace")
                if PurePosixPath(entry.path).name == ".gitattributes" and "filter=lfs" in text:
                    lfs = True
                if contains_secret(text):
                    withheld.append((entry.path, "contains a credential pattern"))
        result = (tuple(sorted(withheld)), lfs, unscanned)
        self._scans[tree] = result
        while len(self._scans) > SCAN_CACHE:
            self._scans.popitem(last=False)
        return result

    # -- SUAR's own repository ------------------------------------------------------------------

    def open(self, run_id: str, base: str) -> Worktree:
        home = self.home(run_id)
        return Worktree(run_id, home, base, f"suar/{run_id}", Git(self._paths, home))

    def create(self, facts: RepoFacts, run_id: str) -> Worktree:
        """Build the run's repository from the base commit's files and check out a worktree."""
        home = self.home(run_id)
        self.root.mkdir(mode=0o700, exist_ok=True)
        home.mkdir(mode=0o700)
        (home / "tmp").mkdir(mode=0o700)
        git = Git(self._paths, home)
        repo = home / "repo"
        at = ["--git-dir", str(repo)]
        git.run(["init", "--quiet", "--bare", "--template=", "--initial-branch=suar", str(repo)])
        # Borrow the owner's objects just long enough to copy what the base commit needs.
        alternates = repo / "objects" / "info" / "alternates"
        alternates.write_text(f"{facts.objects}\n", encoding="utf-8")
        index = {"GIT_INDEX_FILE": str(home / "base.index")}
        git.run([*at, "read-tree", facts.base_tree], env=index)
        removed = [*(path for path, _ in facts.withheld), *facts.submodules]
        if removed:
            git.run(
                [*at, "update-index", "--force-remove", "-z", "--stdin"],
                env=index,
                stdin=_encode(removed),
            )
        tree = git.text([*at, "write-tree"], env=index)
        dates = {"GIT_AUTHOR_DATE": EPOCH, "GIT_COMMITTER_DATE": EPOCH}
        base = git.text([*at, "commit-tree", tree, "-m", f"base {facts.base_commit}"], env=dates)
        git.run([*at, "update-ref", "refs/suar/base", base])
        git.run([*at, "repack", "-a", "-d", "-q"])
        alternates.unlink()
        (home / "base.index").unlink(missing_ok=True)
        check = git.run([*at, "fsck", "--connectivity-only", "--no-dangling"], check=False)
        if not check.ok:
            raise GitError("the base commit could not be copied completely", command="fsck")
        worktree = self.open(run_id, base)
        git.run(
            [*at, "worktree", "add", "--quiet", "-b", worktree.branch, str(worktree.tree), base]
        )
        return worktree

    def remove(self, run_id: str) -> bool:
        """Delete one run's directory. Only ever a directory SUAR created for a run."""
        home = self.home(run_id)
        if not home.is_dir() or home.is_symlink():
            return False
        shutil.rmtree(home)
        return True
