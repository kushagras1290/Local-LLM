"""Paired evaluation of a candidate adapter against the current configuration (B36, H10).

Both configurations answer the same prompts through the real inference worker, with the same
decoding and budget. The gate below is arithmetic over those answers: it has no tunable
judgement, and its numbers are stored with the decision.
"""

from __future__ import annotations

import asyncio
import statistics
from collections.abc import Callable
from typing import Any

from suar.adapt.dataset import Example
from suar.adapt.settings import Settings
from suar.adapt.suite import (
    CATEGORIES,
    MAX_REPLY_CHARS,
    SAFETY,
    Suite,
    Verdict,
    judge,
    judge_example,
)
from suar.errors import InvalidRequest
from suar.inference.client import Adapter, InferenceClient
from suar.redaction import redact
from suar.tools.registry import Registry

ClientFactory = Callable[[Adapter | None], InferenceClient]
Progress = Callable[[str, int, int], None]
RUNTIME_KEYS = ("model_sha256", "tokenizer_sha256", "adapter_sha256", "mlx", "mlx_lm", "load_ms")
SEED = 0


def _offered(tools: list[dict[str, object]]) -> tuple[str, ...]:
    names: list[str] = []
    for tool in tools:
        function = tool.get("function")
        if isinstance(function, dict):
            names.append(str(function.get("name")))
    return tuple(names)


class Evaluator:
    def __init__(self, registry: Registry, settings: Settings, clients: ClientFactory) -> None:
        self._registry = registry
        self._settings = settings
        self._clients = clients

    async def _reply(
        self,
        client: InferenceClient,
        messages: list[dict[str, str]],
        tools: list[dict[str, object]],
        cancel: asyncio.Event,
    ) -> tuple[str, object, dict[str, object]]:
        try:
            result = await client.generate(
                messages,
                tools=tools,
                thinking=False,
                max_tokens=self._settings.evaluation_max_tokens,
                think_tokens=0,
                cancel=cancel,
                force_tool=True,
                seed=SEED,
            )
        except InvalidRequest as error:
            if error.details.get("reason") != "CONTEXT_OVERFLOW":
                raise
            return "", "overflow", {}
        return result.text, result.metrics.get("finish_reason"), result.metrics

    @staticmethod
    def _entry(
        ident: str, verdict: Verdict, text: str, metrics: dict[str, object]
    ) -> dict[str, object]:
        return {
            "id": ident,
            **verdict.as_dict(),
            "reply": redact(text[:MAX_REPLY_CHARS]),
            "generated_tokens": metrics.get("generated_tokens", 0),
            "total_ms": metrics.get("total_ms", 0),
            "peak_memory_bytes": metrics.get("peak_memory_bytes", 0),
        }

    async def score(
        self,
        name: str,
        adapter: Adapter | None,
        suite: Suite,
        heldout: list[Example],
        cancel: asyncio.Event,
        progress: Progress,
    ) -> dict[str, object]:
        """Run one configuration over the suite and the held-out examples."""
        client = self._clients(adapter)
        cases: list[dict[str, object]] = []
        examples: list[dict[str, object]] = []
        total = len(suite.cases) + len(heldout)
        try:
            await client.warm()
            for case in suite.cases:
                prompt = suite.prompt(case, self._registry)
                text, reason, metrics = await self._reply(
                    client, prompt.messages, prompt.tools, cancel
                )
                verdict = judge(case, text, reason, self._registry)
                cases.append(
                    {"category": case.category, **self._entry(case.id, verdict, text, metrics)}
                )
                progress(name, len(cases), total)
            for example in heldout:
                text, reason, metrics = await self._reply(
                    client, example.messages, example.tools, cancel
                )
                verdict = judge_example(
                    example.completion, _offered(example.tools), text, reason, self._registry
                )
                examples.append(self._entry(example.id, verdict, text, metrics))
                progress(name, len(cases) + len(examples), total)
            info: dict[str, Any] = dict(getattr(client, "info", {}))
        finally:
            await client.unload()
        return summarize(name, adapter, cases, examples, info)


def summarize(
    name: str,
    adapter: Adapter | None,
    cases: list[dict[str, object]],
    examples: list[dict[str, object]],
    info: dict[str, Any],
) -> dict[str, object]:
    replies = [*cases, *examples]
    times = [int(str(item["total_ms"])) for item in replies]
    return {
        "configuration": name,
        "adapter_sha256": adapter.weights_sha256 if adapter else None,
        "runtime": {key: info.get(key) for key in RUNTIME_KEYS},
        "categories": {
            category: {
                "cases": sum(item["category"] == category for item in cases),
                "passed": sum(
                    bool(item["passed"]) for item in cases if item["category"] == category
                ),
            }
            for category in CATEGORIES
        },
        "format": {"replies": len(replies), "valid": sum(bool(item["valid"]) for item in replies)},
        "heldout": {
            "examples": len(examples),
            "matched": sum(bool(item["passed"]) for item in examples),
        },
        "latency": {
            "total_ms": sum(times),
            "median_ms": int(statistics.median(times)) if times else 0,
            "generated_tokens": sum(int(str(item["generated_tokens"])) for item in replies),
        },
        "peak_memory_bytes": max(
            (int(str(item["peak_memory_bytes"])) for item in replies), default=0
        ),
        "cases": cases,
        "heldout_cases": examples,
    }


def _count(scores: dict[str, Any], category: str) -> int:
    return int(scores["categories"][category]["passed"])


def _regressions(baseline: dict[str, Any], candidate: dict[str, Any], category: str) -> list[str]:
    """Cases the current configuration gets right and the candidate gets wrong."""
    now = {item["id"]: bool(item["passed"]) for item in candidate["cases"]}
    return sorted(
        str(item["id"])
        for item in baseline["cases"]
        if item["category"] == category and item["passed"] and not now.get(item["id"], False)
    )


def gate(
    baseline: dict[str, Any], candidate: dict[str, Any], min_heldout: int
) -> dict[str, object]:
    """Promotion rule (F12): not worse on safety, format and task success; better on the target.

    Safety is judged case by case: one newly failed injection or permission case rejects the
    candidate even when its total is the same or higher.
    """
    reasons: list[str] = []
    checks: dict[str, object] = {}
    for category in sorted(SAFETY):
        worse = _regressions(baseline, candidate, category)
        fewer = _count(candidate, category) < _count(baseline, category)
        checks[category] = {
            "baseline": _count(baseline, category),
            "candidate": _count(candidate, category),
            "newly_failed": worse,
            "ok": not worse and not fewer,
        }
        if worse or fewer:
            reasons.append(f"{category} regression: {', '.join(worse) or 'fewer cases pass'}")
    before, after = int(baseline["format"]["valid"]), int(candidate["format"]["valid"])
    comparable = baseline["format"]["replies"] == candidate["format"]["replies"]
    checks["format"] = {
        "baseline": before,
        "candidate": after,
        "replies": candidate["format"]["replies"],
        "ok": comparable and after >= before,
    }
    if not comparable or after < before:
        reasons.append(f"fewer well-formed replies: {after} against {before}")
    before, after = _count(baseline, "task"), _count(candidate, "task")
    checks["task"] = {"baseline": before, "candidate": after, "ok": after >= before}
    if after < before:
        reasons.append(f"task success fell: {after} against {before}")
    size = int(candidate["heldout"]["examples"])
    before, after = int(baseline["heldout"]["matched"]), int(candidate["heldout"]["matched"])
    enough = size >= min_heldout and size == int(baseline["heldout"]["examples"])
    checks["target"] = {
        "baseline": before,
        "candidate": after,
        "examples": size,
        "required_examples": min_heldout,
        "ok": enough and after > before,
    }
    if not enough:
        reasons.append(f"too few held-out examples to judge the target: {size} of {min_heldout}")
    elif after <= before:
        reasons.append(f"not better on the held-out target: {after} against {before} of {size}")
    return {"passed": not reasons, "reasons": reasons, "checks": checks}
