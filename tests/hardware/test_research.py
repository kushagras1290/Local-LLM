"""Real model, real internet. Select with ``-m hardware``; needs a network connection."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest

from conftest import Harness
from suar.config import Config
from suar.inference.client import MlxClient
from suar.paths import AppPaths
from suar.supervisor.service import Supervisor

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not Config(schema_version=1).model_directory().is_dir(),
        reason="the pinned model is not installed; run scripts/fetch_model.sh",
    ),
]


def test_real_model_answers_a_current_question_with_a_citation(
    config: Config, paths: AppPaths, work: Path
) -> None:
    async def scenario() -> None:
        client = MlxClient(config, paths)
        h = Harness(config, paths, "unused")
        h.sup = Supervisor(config, paths, inference=client)
        async with h:
            await h.grant(work, network={"enabled": True})
            task = await h.submit(
                program=[],
                mode="thinking",
                objective="What is the current version of the ruff package on PyPI?",
            )
            state = await h.settle(task, 240)
            report = await h.report(task)
            if state == "PARTIAL" and not report["sources"]:
                pytest.skip("no registry could be reached from this network")
            assert state == "SUCCEEDED", report
            (version,) = set(re.findall(r"\d+\.\d+\.\d+", report["summary"]))
            sources = {source["url"]: source for source in report["sources"]}
            pypi = sources["https://pypi.org/rss/project/ruff/releases.xml"]
            assert version in pypi["title"], "the stated version is the one the registry gave"
            assert all(a["effect"] == "READ" for a in report["actions"])
            await client.unload()

    asyncio.run(scenario())
