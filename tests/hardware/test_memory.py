"""The real embedding helper on this Mac. Select with ``-m hardware``. Loads no language model."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from suar import features
from suar.config import Config
from suar.errors import ToolFailure
from suar.memory import benchmark
from suar.memory.embeddings import HelperEmbedder, similarity
from suar.paths import AppPaths

Run = Callable[[Any], Any]


def _built() -> bool:
    try:
        features.helper("memory")
    except ToolFailure:
        return False
    return True


pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(not _built(), reason="run scripts/build_helper.sh memory first"),
]


def test_the_helper_embeds_under_confinement(config: Config, paths: AppPaths, run: Run) -> None:
    async def scenario() -> None:
        embedder = HelperEmbedder(config, paths)
        texts = [
            "I drink oat milk flat whites.",
            "what coffee do I like",
            "Payroll runs monthly.",
            "",
        ]
        model, vectors = await embedder.embed(texts, asyncio.Event())
        assert model.startswith("apple-nlembedding-sentence-en")
        coffee, question, payroll, empty = vectors
        assert coffee is not None and question is not None and payroll is not None
        assert empty is None and len(coffee) == 512
        assert abs(similarity(coffee, coffee) - 1) < 1e-4
        assert similarity(question, coffee) > similarity(question, payroll)
        assert list(paths.staging.glob("memory-embed-*")) == [], "the scratch copy is removed"
        with pytest.raises(ToolFailure):
            await embedder.embed(["x"] * 300, asyncio.Event())

    run(scenario())


def test_embeddings_find_paraphrases_that_words_miss() -> None:
    with benchmark.bench(embeddings=True) as bench:
        words = benchmark.evaluate(bench.lexical(prefixes=True), bench.scope_of, repeats=1)
        both = benchmark.evaluate(bench.hybrid(), bench.scope_of, repeats=1)
    assert both["cross_scope_results"] == 0
    assert both["exact"]["mrr"] == 1.0 and both["variant"]["recall_at_5"] == 1.0
    assert both["paraphrase"]["recall_at_5"] >= words["paraphrase"]["recall_at_5"] + 0.25
    assert both["negative"]["mean_results_returned"] <= 2
