"""Health report (B42). Inspects only; never requests permissions or repairs anything."""

from __future__ import annotations

import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from suar import __version__
from suar.config import Config
from suar.errors import SuarError
from suar.paths import AppPaths
from suar.resources.governor import host_facts, sample
from suar.storage.db import MIN_SQLITE, connect, integrity_problems, load_migrations

GIB = 1024**3


def _check(name: str, ok: bool | None, detail: str) -> dict[str, object]:
    status = "UNAVAILABLE" if ok is None else "OK" if ok else "PROBLEM"
    return {"check": name, "status": status, "detail": detail}


def run_doctor(config: Config, paths: AppPaths) -> dict[str, object]:
    facts, pressure = host_facts(), sample(paths.root if paths.root.exists() else Path.home())
    results = [
        _check("architecture", facts["arch"] == "arm64", str(facts["arch"])),
        _check("python", sys.version_info >= (3, 14), sys.version.split()[0]),
        _check("sqlite", sqlite3.sqlite_version_info >= MIN_SQLITE, sqlite3.sqlite_version),
        _check(
            "disk_reserve",
            pressure.disk_free_bytes >= config.resources.disk_reserve_gb * GIB,
            f"{pressure.disk_free_bytes // GIB} GiB free,"
            f" reserve {config.resources.disk_reserve_gb} GiB",
        ),
        _check(
            "memory_pressure",
            None if pressure.memory is None else pressure.memory == "normal",
            pressure.memory or "not reported",
        ),
        _check(
            "thermal",
            None if pressure.thermal is None else pressure.thermal in ("nominal", "moderate"),
            pressure.thermal or "not reported",
        ),
        _check(
            "sandbox", os.access("/usr/bin/sandbox-exec", os.X_OK), "/usr/bin/sandbox-exec present"
        ),
    ]
    model = config.model_directory() / "model.safetensors"
    results.append(
        _check(
            "model",
            model.is_file(),
            f"{config.model.repo}@{config.model.revision[:12]}"
            + ("" if model.is_file() else " is not installed; run scripts/fetch_model.sh"),
        )
    )
    if paths.database.exists():
        try:
            with closing(connect(paths.database, read_only=True)) as connection:
                problems = integrity_problems(connection)
                row = connection.execute("SELECT max(version) AS v FROM schema_migrations")
                version = row.fetchone()["v"]
            results.append(_check("database", not problems, "; ".join(problems) or "intact"))
            expected = len(load_migrations())
            results.append(_check("schema", version == expected, f"{version} of {expected}"))
        except (sqlite3.Error, SuarError) as error:
            results.append(_check("database", False, f"cannot open: {type(error).__name__}"))
    else:
        results.append(_check("database", None, "not created yet"))
    healthy = all(item["status"] != "PROBLEM" for item in results)
    return {
        "healthy": healthy,
        "version": __version__,
        "config_sha256": config.digest(),
        "host": facts,
        "checks": results,
    }
