"""Per-user application directories. Everything SUAR owns lives under these roots."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from suar.errors import ConfigError

HOME_ENV = "SUAR_HOME"
# sockaddr_un.sun_path is 104 bytes on Darwin including the terminating NUL.
MAX_SOCKET_PATH_BYTES = 103


@dataclass(frozen=True, slots=True)
class AppPaths:
    root: Path
    logs: Path

    @classmethod
    def default(cls) -> AppPaths:
        override = os.environ.get(HOME_ENV)
        if override:
            root = Path(override).expanduser()
            if not root.is_absolute():
                raise ConfigError(f"{HOME_ENV} must be an absolute path")
            return cls(root=root, logs=root / "logs")
        library = Path.home() / "Library"
        return cls(root=library / "Application Support" / "SUAR", logs=library / "Logs" / "SUAR")

    @property
    def config_file(self) -> Path:
        return self.root / "config.toml"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def database(self) -> Path:
        return self.data / "suar.db"

    @property
    def artifacts(self) -> Path:
        return self.data / "artifacts"

    @property
    def staging(self) -> Path:
        return self.root / "staging"

    @property
    def run(self) -> Path:
        return self.root / "run"

    @property
    def socket(self) -> Path:
        return self.run / "suar.sock"

    @property
    def token(self) -> Path:
        return self.run / "token"

    @property
    def lock(self) -> Path:
        return self.run / "supervisor.lock"

    @property
    def crash_log(self) -> Path:
        return self.run / "starts.json"

    @property
    def backups(self) -> Path:
        return self.root / "backups"

    def ensure(self) -> None:
        for directory in (
            self.root,
            self.logs,
            self.data,
            self.artifacts,
            self.staging,
            self.run,
            self.backups,
        ):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                raise ConfigError(f"{directory} must be a directory owned by the current user")
            if stat.S_IMODE(info.st_mode) & 0o077:
                directory.chmod(0o700)
        if len(os.fsencode(self.socket)) > MAX_SOCKET_PATH_BYTES:
            raise ConfigError(f"socket path is too long for macOS: {self.socket}")


def write_private(path: Path, data: bytes) -> None:
    """Atomically create or replace an owner-only file."""
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
