"""P0 target-device benchmark (manual H09). Writes a raw JSON trace; run it on the owner's Mac.

Usage: .venv/bin/python scripts/benchmark.py OUTPUT.json [--prompts 10]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import platform
import statistics
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from suar.config import Config
from suar.errors import SuarError
from suar.inference.client import Generation, MlxClient
from suar.orchestration.planner import FINISH_TOOL, Finish, parse_decision
from suar.paths import AppPaths
from suar.resources.governor import sample, sysctl_int, sysctl_text

COLD_CYCLES = 3
COLD_PROMPT_LINES = 9
ANSWER_TOKENS = 120
PROMPT_SIZES = (2000, 7900)
FIRST_GUESS_LINES = 60


def messages(lines: int, wanted: int, salt: int) -> list[dict[str, str]]:
    table = "\n".join(
        f"service svc{salt}-{index} listens on port {20000 + (index * 7919 + salt * 131) % 9999}"
        for index in range(lines)
    )
    return [
        {"role": "system", "content": "Answer from the data. Call exactly one function."},
        {
            "role": "user",
            "content": f"{table}\n\nWhich port does svc{salt}-{wanted} listen on?"
            " Call finish with the port in summary and evidence [1].",
        },
    ]


async def ask(client: MlxClient, lines: int, salt: int) -> dict[str, object]:
    wanted = (salt * 37 + 5) % lines
    result: Generation = await client.generate(
        messages(lines, wanted, salt),
        tools=[FINISH_TOOL],
        thinking=False,
        max_tokens=ANSWER_TOKENS,
        think_tokens=0,
        cancel=asyncio.Event(),
    )
    valid = correct = False
    try:
        decision = parse_decision(result.text, result.metrics["finish_reason"])
        valid = isinstance(decision, Finish)
        expected = str(20000 + (wanted * 7919 + salt * 131) % 9999)
        correct = isinstance(decision, Finish) and expected in decision.summary
    except SuarError:
        pass
    return {
        "prompt_tokens": result.prompt_tokens,
        "generated_tokens": result.generated_tokens,
        **{k: result.metrics[k] for k in ("first_token_ms", "total_ms", "decode_tps")},
        "peak_memory_bytes": result.metrics["peak_memory_bytes"],
        "schema_valid": valid,
        "answer_correct": correct,
    }


def spread(rows: list[dict[str, object]], key: str) -> dict[str, float]:
    values = [float(str(row[key])) for row in rows]
    return {"median": statistics.median(values), "min": min(values), "max": max(values)}


def power_source() -> str:
    output = subprocess.run(
        ["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=5, check=False
    ).stdout
    return "AC" if "AC Power" in output else "battery"


async def measure(count: int, root: Path) -> dict[str, object]:
    paths = AppPaths(root, root / "logs")
    paths.ensure()
    config = Config(schema_version=1)
    client = MlxClient(config, paths)
    report: dict[str, object] = {
        "started_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "machine": {
            "chip": sysctl_text("machdep.cpu.brand_string"),
            "memory_bytes": sysctl_int("hw.memsize"),
            "macos": platform.mac_ver()[0],
            "build": sysctl_text("kern.osversion"),
            "power": power_source(),
        },
        "pressure_before": vars_of(sample(root)),
    }
    try:
        cold = []
        for cycle in range(COLD_CYCLES):
            await client.unload()
            started = time.monotonic()
            await client.warm()
            loaded = time.monotonic()
            row = await ask(client, COLD_PROMPT_LINES, cycle)
            row["load_ms"] = int((loaded - started) * 1000)
            row["load_to_answer_ms"] = int((time.monotonic() - started) * 1000)
            cold.append(row)
        report["runtime"] = {k: v for k, v in client.info.items() if k not in ("event", "pid")}
        report["cold"] = {
            "rows": cold,
            "load_ms": spread(cold, "load_ms"),
            "load_to_answer_ms": spread(cold, "load_to_answer_ms"),
        }
        probe = await ask(client, FIRST_GUESS_LINES, 99)
        per_line = float(str(probe["prompt_tokens"])) / FIRST_GUESS_LINES
        for size in PROMPT_SIZES:
            rows = [await ask(client, int(size / per_line), salt) for salt in range(1, count + 1)]
            report[f"warm_{size}"] = {
                "rows": rows,
                "schema_valid": sum(bool(row["schema_valid"]) for row in rows),
                "answer_correct": sum(bool(row["answer_correct"]) for row in rows),
                **{key: spread(rows, key) for key in ("first_token_ms", "decode_tps")},
                "peak_memory_bytes": spread(rows, "peak_memory_bytes"),
            }
    finally:
        await client.unload()
    report["pressure_after"] = vars_of(sample(root))
    return report


def vars_of(pressure: object) -> dict[str, object]:
    return {name: getattr(pressure, name) for name in pressure.__dataclass_fields__}  # type: ignore[attr-defined]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--prompts", type=int, default=10)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        report = asyncio.run(measure(options.prompts, Path(root).resolve()))
    options.output.write_text(json.dumps(report, indent=1) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
