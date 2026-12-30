"""A small labeled retrieval benchmark (B28, P5-02): fixed records, fixed queries, known answers.

Three scopes hold unrelated notes. Each query names the records that answer it. Query classes:
``exact`` repeats a keyword or file name, ``variant`` uses another form of a stored word,
``paraphrase`` shares few or no words with the answer, and ``negative`` asks one scope about
something only another scope knows, so the right answer is nothing.

The corpus is synthetic and small. It can show whether a ranking change helps on this kind of
note; it cannot predict quality on the owner's real memory.
"""

from __future__ import annotations

import asyncio
import json
import statistics
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any, Final

from suar.config import Config
from suar.memory.embeddings import HelperEmbedder
from suar.memory.records import MemorySettings
from suar.memory.retrieval import Retrieval
from suar.memory.store import MemoryStore
from suar.paths import AppPaths
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TaskStore

K: Final = 5
RRF_K0: Final = 60
CANDIDATES: Final = 20

_CORPUS: Final = json.loads(
    (resources.files("suar.memory") / "benchmark_corpus.json").read_text(encoding="utf-8")
)
# (key, scope, kind, text)
RECORDS: Final[tuple[tuple[str, str, str, str], ...]] = tuple(
    (str(key), str(scope), str(kind), str(text)) for key, scope, kind, text in _CORPUS["records"]
)
# (class, scope, query, keys of the records that answer it)
QUERIES: Final[tuple[tuple[str, str, str, tuple[str, ...]], ...]] = tuple(
    (str(kind), str(scope), str(query), tuple(str(key) for key in relevant))
    for kind, scope, query, relevant in _CORPUS["queries"]
)
SCOPES: Final = ("atlas", "home", "ledger")
# (scope, query, k) -> keys of the records returned, best first.
Ranker = Callable[[str, str, int], list[str]]


@dataclass(frozen=True, slots=True)
class Bench:
    """A real store holding the corpus, and the id of every record by its key."""

    store: MemoryStore
    retrieval: Retrieval
    key_of: dict[str, str]
    scope_of: dict[str, str]
    embedder: HelperEmbedder

    def lexical(self, *, prefixes: bool) -> Ranker:
        def rank(scope: str, query: str, k: int) -> list[str]:
            hits = self.retrieval.search(scope, query, k, prefixes=prefixes)
            return [self.key_of[hit.row["id"]] for hit in hits]

        return rank

    def hybrid(self) -> Ranker:
        """The shipped path with embeddings on: words first, then nearest by meaning."""

        def rank(scope: str, query: str, k: int) -> list[str]:
            hits = asyncio.run(self.retrieval.hybrid(scope, query, k, asyncio.Event()))
            return [self.key_of[hit.row["id"]] for hit in hits]

        return rank


@contextmanager
def bench(*, embeddings: bool = False, semantic_floor_pct: int = 30) -> Iterator[Bench]:
    with tempfile.TemporaryDirectory(prefix="suar-mb-") as folder:
        root = Path(folder).resolve()
        paths = AppPaths(root / "h", root / "h" / "logs")
        paths.ensure()
        database = Database(paths.database)
        try:
            database.migrate()
            scopes = ScopeStore(database)
            for scope in SCOPES:
                scopes.create({"scope_id": scope})
            settings = MemorySettings(embeddings=embeddings, semantic_floor_pct=semantic_floor_pct)
            config = Config(schema_version=1)
            tasks = TaskStore(database, config)
            store = MemoryStore(database, tasks, paths, settings)
            key_of = {
                str(store.add(scope, text, kind)["id"]): key for key, scope, kind, text in RECORDS
            }
            scope_of = {key: scope for key, scope, _, _ in RECORDS}
            embedder = HelperEmbedder(config, paths)
            retrieval = Retrieval(database, settings, embedder)
            yield Bench(store, retrieval, key_of, scope_of, embedder)
        finally:
            database.close()


def fuse(rankings: list[list[str]], k: int) -> list[str]:
    """Reciprocal rank fusion (B28): each list votes 1/(k0+rank) for what it returned."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] = scores.get(key, 0.0) + 1 / (RRF_K0 + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))[:k]


def evaluate(rank: Ranker, scope_of: dict[str, str], repeats: int = 3) -> dict[str, Any]:
    """Recall@K, mean reciprocal rank, precision@K and latency, per query class."""
    classes: dict[str, dict[str, list[float]]] = {}
    latencies: list[float] = []
    leaks = 0
    for kind, scope, query, relevant in QUERIES:
        started = time.perf_counter()
        for _ in range(repeats):
            returned = rank(scope, query, K)
        latencies.append((time.perf_counter() - started) * 1000 / repeats)
        leaks += sum(scope_of[key] != scope for key in returned)
        bucket = classes.setdefault(kind, {"recall": [], "rr": [], "precision": [], "returned": []})
        bucket["returned"].append(len(returned))
        if not relevant:
            continue
        found = [key for key in returned if key in relevant]
        bucket["recall"].append(len(found) / len(relevant))
        first = next((index for index, key in enumerate(returned, 1) if key in relevant), 0)
        bucket["rr"].append(1 / first if first else 0.0)
        if returned:
            bucket["precision"].append(len(found) / len(returned))
    report: dict[str, Any] = {
        "cross_scope_results": leaks,
        "latency_ms_median": round(statistics.median(latencies), 3),
        "latency_ms_p95": round(sorted(latencies)[int(len(latencies) * 0.95) - 1], 3),
    }
    for kind, bucket in classes.items():
        entry: dict[str, object] = {
            "queries": len(bucket["returned"]),
            "mean_results_returned": round(statistics.mean(bucket["returned"]), 2),
        }
        if bucket["recall"]:
            entry |= {
                f"recall_at_{K}": round(statistics.mean(bucket["recall"]), 3),
                "mrr": round(statistics.mean(bucket["rr"]), 3),
                f"precision_at_{K}": round(statistics.mean(bucket["precision"]), 3)
                if bucket["precision"]
                else None,
            }
        report[kind] = entry
    answered = [value for kind, b in classes.items() if kind != "negative" for value in b["recall"]]
    report[f"overall_recall_at_{K}"] = round(statistics.mean(answered), 3)
    return report
