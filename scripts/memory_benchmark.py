"""Memory retrieval benchmark (manual B28, P5-02). Writes the measurements as JSON.

Usage: .venv/bin/python scripts/memory_benchmark.py OUTPUT.json

Always measures search by words alone. When the memory helper is built
(scripts/build_helper.sh memory) it also measures the optional embedding path, at several
similarity floors, and plain reciprocal rank fusion for comparison.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from suar.memory import benchmark
from suar.memory.embeddings import Vector, similarity

FLOORS = (0, 20, 30, 40)


def fusion(bench: benchmark.Bench) -> benchmark.Ranker:
    """Reciprocal rank fusion of words and meaning, with no floor: the manual's starting point."""
    words = bench.lexical(prefixes=True)
    scope_keys: dict[str, list[str]] = {}
    for key, scope in bench.scope_of.items():
        scope_keys.setdefault(scope, []).append(key)
    texts = {key: text for key, _, _, text in benchmark.RECORDS}
    cache: dict[str, Vector | None] = {}

    def vectors(items: list[str]) -> list[Vector | None]:
        missing = [item for item in items if item not in cache]
        if missing:
            _, found = asyncio.run(bench.embedder.embed(missing, asyncio.Event()))
            cache.update(zip(missing, found, strict=True))
        return [cache[item] for item in items]

    def rank(scope: str, query: str, k: int) -> list[str]:
        keys = scope_keys[scope]
        target, *rest = vectors([query, *(texts[key] for key in keys)])
        scored = sorted(
            (
                (similarity(target, vector), key)
                for key, vector in zip(keys, rest, strict=True)
                if target is not None and vector is not None
            ),
            reverse=True,
        )
        meaning = [key for _, key in scored[: benchmark.CANDIDATES]]
        return benchmark.fuse([words(scope, query, benchmark.CANDIDATES), meaning], k)

    return rank


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path)
    options = parser.parse_args()
    report: dict[str, object] = {
        "measured_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "machine": platform.machine(),
        "macos": platform.mac_ver()[0],
        "sqlite": sqlite3.sqlite_version,
        "records": len(benchmark.RECORDS),
        "queries": len(benchmark.QUERIES),
        "k": benchmark.K,
        "configurations": {},
    }
    results: dict[str, dict[str, Any]] = {}
    with benchmark.bench() as bench:
        results["words_exact"] = benchmark.evaluate(bench.lexical(prefixes=False), bench.scope_of)
        results["words_with_stems"] = benchmark.evaluate(
            bench.lexical(prefixes=True), bench.scope_of
        )
    with benchmark.bench(embeddings=True) as bench:
        ready = bench.embedder.available()
    report["embedding_helper"] = "built" if ready else "not built: embedding rows not measured"
    if ready:
        for floor in FLOORS:
            with benchmark.bench(embeddings=True, semantic_floor_pct=floor) as bench:
                # One pass first, so the timed pass measures search and not first-time indexing.
                benchmark.evaluate(bench.hybrid(), bench.scope_of, repeats=1)
                results[f"words_then_meaning_floor_{floor}"] = benchmark.evaluate(
                    bench.hybrid(), bench.scope_of, repeats=1
                )
        with benchmark.bench(embeddings=True) as bench:
            results["reciprocal_rank_fusion_no_floor"] = benchmark.evaluate(
                fusion(bench), bench.scope_of, repeats=1
            )
    report["configurations"] = results
    options.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    for name, result in results.items():
        row = {
            kind: result[kind].get(
                f"recall_at_{benchmark.K}", result[kind]["mean_results_returned"]
            )
            for kind in ("exact", "variant", "paraphrase", "negative")
        }
        print(f"{name:<36} {row} median {result['latency_ms_median']} ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
