"""Local adaptation (P9): owner-chosen examples, managed LoRA training, gated activation.

It adds no tool: nothing here can be caused by the model. Every method is an owner command.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from suar.adapt.service import Adapt
from suar.adapt.settings import Settings
from suar.client import Client
from suar.errors import InvalidRequest
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params
from suar.tools.registry import Registry, builtin_registry

NAME = "adapt"
POLL_SECONDS = 2.0
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Note = Annotated[str, Field(max_length=500)] | None


class Empty(Params):
    pass


class MarkParams(Params):
    task_id: Identifier
    with_content: bool = False
    note: Note = None


class CorrectParams(Params):
    task_id: Identifier
    step: Annotated[int, Field(ge=1, le=10000)] | None = None
    tool: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    arguments: dict[str, object] | None = None
    summary: Annotated[str, Field(min_length=1, max_length=4000)] | None = None
    evidence: Annotated[list[int], Field(max_length=200)] | None = None
    with_content: bool = False
    note: Note = None


class ExampleId(Params):
    example_id: Identifier


class RemoveParams(Params):
    example_id: Identifier | None = None
    task_id: Identifier | None = None


class ExportParams(Params):
    cursor: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=200)] = 50


class StartParams(Params):
    iterations: Annotated[int, Field(ge=1, le=5000)] | None = None


class JobId(Params):
    job_id: Identifier


class OptionalJob(Params):
    job_id: Identifier | None = None


class AdapterId(Params):
    adapter_id: Identifier


class OptionalAdapter(Params):
    adapter_id: Identifier | None = None


class OptionalEvaluation(Params):
    evaluation_id: Identifier | None = None


def methods(adapt: Adapt) -> dict[str, Method]:
    async def mark(params: Any) -> dict[str, object]:
        return adapt.dataset.mark(
            params.task_id, with_content=params.with_content, note=params.note
        )

    async def correct(params: Any) -> dict[str, object]:
        return adapt.dataset.correct(
            params.task_id,
            step=params.step,
            tool=params.tool,
            arguments=params.arguments,
            summary=params.summary,
            evidence=params.evidence,
            with_content=params.with_content,
            note=params.note,
        )

    async def dataset_list(_: Any) -> dict[str, object]:
        return adapt.dataset.list()

    async def dataset_show(params: Any) -> dict[str, object]:
        return adapt.dataset.show(params.example_id)

    async def dataset_remove(params: Any) -> dict[str, object]:
        return adapt.remove_examples(params.example_id, params.task_id)

    async def dataset_export(params: Any) -> dict[str, object]:
        return adapt.dataset.export(params.cursor, params.limit)

    async def train_start(params: Any) -> dict[str, object]:
        return await adapt.jobs.start(params.iterations)

    async def train_resume(params: Any) -> dict[str, object]:
        return await adapt.jobs.resume(params.job_id)

    async def train_status(params: Any) -> dict[str, object]:
        return adapt.jobs.status(params.job_id)

    async def train_cancel(_: Any) -> dict[str, object]:
        return adapt.jobs.cancel()

    async def evaluate(params: Any) -> dict[str, object]:
        return await adapt.evaluate(params.adapter_id)

    async def evaluation(params: Any) -> dict[str, object]:
        return adapt.evaluation(params.evaluation_id)

    async def evaluate_cancel(_: Any) -> dict[str, object]:
        return adapt.cancel_evaluation()

    async def activate(params: Any) -> dict[str, object]:
        return await adapt.activate(params.adapter_id)

    async def rollback(_: Any) -> dict[str, object]:
        return await adapt.rollback()

    async def adapters(_: Any) -> dict[str, object]:
        return {"active": adapt.adapters.active_id(), "adapters": adapt.adapters.list()}

    async def show(params: Any) -> dict[str, object]:
        return adapt.show(params.adapter_id)

    async def archive(params: Any) -> dict[str, object]:
        return adapt.adapters.archive(params.adapter_id)

    async def status(_: Any) -> dict[str, object]:
        return adapt.status()

    return {
        "adapt.mark": Method(MarkParams, mark),
        "adapt.correct": Method(CorrectParams, correct),
        "adapt.dataset.list": Method(Empty, dataset_list),
        "adapt.dataset.show": Method(ExampleId, dataset_show),
        "adapt.dataset.remove": Method(RemoveParams, dataset_remove),
        "adapt.dataset.export": Method(ExportParams, dataset_export),
        "adapt.train.start": Method(StartParams, train_start),
        "adapt.train.resume": Method(JobId, train_resume),
        "adapt.train.status": Method(OptionalJob, train_status),
        "adapt.train.cancel": Method(Empty, train_cancel),
        "adapt.evaluate": Method(OptionalAdapter, evaluate),
        "adapt.evaluation": Method(OptionalEvaluation, evaluation),
        "adapt.evaluate.cancel": Method(Empty, evaluate_cancel),
        "adapt.activate": Method(AdapterId, activate),
        "adapt.rollback": Method(Empty, rollback),
        "adapt.list": Method(Empty, adapters),
        "adapt.show": Method(AdapterId, show),
        "adapt.archive": Method(AdapterId, archive),
        "adapt.status": Method(Empty, status),
    }


def assemble(services: Services, registry: Registry | None = None, **options: Any) -> Adapt:
    """``options`` replace the trainer process, the evaluation workers or the host for tests."""
    return Adapt(
        config=services.config,
        paths=services.paths,
        database=services.database,
        tasks=services.tasks,
        scopes=services.scopes,
        artifacts=services.artifacts,
        inference=services.inference,
        # Features are not given the supervisor's registry, so examples describe built-in tools.
        registry=registry or builtin_registry(services.research),
        settings=services.settings(NAME, Settings),
        **options,
    )


# Deletions by other features that can take examples with them.
ERASURES = (
    "memory.deleted",
    "memory.purged",
    "memory.expired",
    "memory.purge_reapplied",
)


def _erasure_watch(adapt: Adapt, services: Services) -> Callable[[], None]:
    seen = 0

    def changed() -> None:
        nonlocal seen
        latest = services.tasks.latest_seq()
        erased = services.database.one(
            "SELECT 1 FROM events WHERE seq>? AND seq<=? AND kind IN (?,?,?,?)",
            seen,
            latest,
            *ERASURES,
        )
        seen = latest
        if erased is not None:
            adapt.jobs.revoke_erased()

    return changed


def feature(adapt: Adapt, services: Services | None = None) -> Feature:
    return Feature(
        NAME,
        methods=methods(adapt),
        on_event=None if services is None else _erasure_watch(adapt, services),
        daily=adapt.jobs.revoke_erased,
        stop=adapt.stop,
        status=adapt.status,
        doctor=adapt.doctor,
    )


def build(services: Services) -> Feature:
    return feature(assemble(services), services)


# -- command line ---------------------------------------------------------------------------


def _say(text: str, *, progress: bool = False) -> None:
    """One line for the terminal, with control characters made visible."""
    clean = "".join(c if c in "\n\t" or c.isprintable() else f"\\x{ord(c):02x}" for c in text)
    stream = sys.stderr if progress else sys.stdout
    stream.write(clean + "\n")
    stream.flush()


def _show(value: object) -> None:
    _say(json.dumps(value, indent=2, ensure_ascii=False))


def _call(paths: AppPaths, method: str, **params: object) -> dict[str, Any]:
    with Client(paths) as client:
        return client.call(
            method, **{key: value for key, value in params.items() if value is not None}
        )


def cmd_mark(options: Any, paths: AppPaths) -> int:
    _show(
        _call(
            paths,
            "adapt.mark",
            task_id=options.task,
            with_content=options.with_content,
            note=options.note,
        )
    )
    return 0


def cmd_correct(options: Any, paths: AppPaths) -> int:
    arguments = None
    if options.args is not None:
        try:
            arguments = json.loads(options.args)
        except ValueError as error:
            raise InvalidRequest("--args is not valid JSON") from error
        if not isinstance(arguments, dict):
            raise InvalidRequest("--args must be a JSON object")
    evidence = None
    if options.evidence:
        try:
            evidence = [int(item) for item in options.evidence.split(",")]
        except ValueError as error:
            raise InvalidRequest("--evidence is a comma-separated list of step numbers") from error
    _show(
        _call(
            paths,
            "adapt.correct",
            task_id=options.task,
            step=options.step,
            tool=options.tool,
            arguments=arguments,
            summary=options.summary,
            evidence=evidence,
            with_content=options.with_content,
            note=options.note,
        )
    )
    return 0


def cmd_dataset_list(options: Any, paths: AppPaths) -> int:
    listing = _call(paths, "adapt.dataset.list")
    if options.json:
        _show(listing)
        return 0
    for item in listing["examples"]:
        content = "content" if item["with_content"] else "owner-text"
        _say(
            f"{item['id']}  {item['split']:<7} {item['kind']:<9} {item['decision']:<14}"
            f" {content:<10} {item['task_id']} step {item['step']}"
        )
    _say(
        f"{listing['train']} training, {listing['heldout']} held out,"
        f" {listing['families']} task families. sha256 {listing['dataset_sha256']}"
    )
    return 0


def cmd_dataset_show(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.dataset.show", example_id=options.example))
    return 0


def cmd_dataset_remove(options: Any, paths: AppPaths) -> int:
    if (options.example is None) == (options.task is None):
        raise InvalidRequest("name one example, or one task with --task")
    _show(_call(paths, "adapt.dataset.remove", example_id=options.example, task_id=options.task))
    return 0


def cmd_dataset_export(options: Any, paths: AppPaths) -> int:
    """Write train.jsonl, heldout.jsonl and manifest.json into a new directory the owner names."""
    target = Path(options.directory).absolute()
    target.mkdir(mode=0o700, parents=True, exist_ok=False)
    counts = {"TRAIN": 0, "HELDOUT": 0}
    names = {"TRAIN": "train.jsonl", "HELDOUT": "heldout.jsonl"}
    cursor: int | None = 0
    digest = ""
    with Client(paths) as client:
        streams = {
            split: (target / name).open("w", encoding="utf-8") for split, name in names.items()
        }
        try:
            while cursor is not None:
                page = client.call("adapt.dataset.export", cursor=cursor)
                for item in page["lines"]:
                    streams[item["split"]].write(item["line"] + "\n")
                    counts[item["split"]] += 1
                cursor, digest = page["next_cursor"], page["dataset_sha256"]
        finally:
            for stream in streams.values():
                stream.close()
    manifest = {"dataset_sha256": digest, "train": counts["TRAIN"], "heldout": counts["HELDOUT"]}
    (target / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    for name in (*names.values(), "manifest.json"):
        (target / name).chmod(0o600)
    _say(
        f"Exported {counts['TRAIN']} training and {counts['HELDOUT']} held-out examples to {target}"
    )
    return 0


def _job_line(job: dict[str, Any]) -> str:
    progress = job["progress"]
    loss = f", loss {progress['train_loss']}" if "train_loss" in progress else ""
    at = progress.get("iteration", job["iterations_done"])
    reason = f" ({job['reason']})" if job["reason"] else ""
    adapter = f" -> {job['adapter_id']}" if job["adapter_id"] else ""
    head = f"{job['job_id']}  {job['state']}{reason}"
    return f"{head}  iteration {at}/{job['iterations']}{loss}{adapter}"


def _follow_job(paths: AppPaths, job_id: str) -> int:
    while True:
        job = _call(paths, "adapt.train.status", job_id=job_id)
        _say(_job_line(job), progress=True)
        if job["state"] != "RUNNING":
            _show(job)
            return 0 if job["state"] == "SUCCEEDED" else 1
        time.sleep(POLL_SECONDS)


def cmd_train_start(options: Any, paths: AppPaths) -> int:
    if options.resume:
        job = _call(paths, "adapt.train.resume", job_id=options.resume)
    else:
        job = _call(paths, "adapt.train.start", iterations=options.iterations)
    if options.wait:
        return _follow_job(paths, job["job_id"])
    _show(job)
    return 0


def cmd_train_status(options: Any, paths: AppPaths) -> int:
    status = _call(paths, "adapt.train.status", job_id=options.job)
    if options.job or options.json:
        _show(status)
    else:
        for job in status["jobs"]:
            _say(_job_line(job))
    return 0


def cmd_train_cancel(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.train.cancel"))
    return 0


def _gate_lines(evaluation: dict[str, Any]) -> list[str]:
    result = evaluation["result"] or {}
    lines = []
    for name, scores in result.get("scores", {}).items():
        parts = [
            f"{key} {value['passed']}/{value['cases']}"
            for key, value in scores["categories"].items()
        ]
        parts.append(f"well-formed {scores['format']['valid']}/{scores['format']['replies']}")
        parts.append(f"held-out {scores['heldout']['matched']}/{scores['heldout']['examples']}")
        lines.append(f"{name} ({scores['configuration']}): {', '.join(parts)}")
    gate = result.get("gate")
    if gate is not None:
        lines.append("PASSED: may be activated" if gate["passed"] else "REJECTED:")
        lines += [f"  - {reason}" for reason in gate["reasons"]]
    return lines


def cmd_evaluate(options: Any, paths: AppPaths) -> int:
    evaluation = _call(paths, "adapt.evaluate", adapter_id=options.adapter)
    if options.detach:
        _show(evaluation)
        return 0
    while evaluation["state"] == "RUNNING":
        progress = evaluation.get("progress") or {}
        if progress.get("total"):
            _say(
                f"... {progress['configuration']} {progress['done']}/{progress['total']}",
                progress=True,
            )
        time.sleep(POLL_SECONDS)
        evaluation = _call(paths, "adapt.evaluation", evaluation_id=evaluation["evaluation_id"])
    if options.json:
        _show(evaluation)
    else:
        _say(f"{evaluation['evaluation_id']}  {evaluation['state']}  {evaluation['reason'] or ''}")
        _say("\n".join(_gate_lines(evaluation)))
        _say(f"Full report: suar artifact {evaluation['report_artifact']}")
    if evaluation["state"] != "DONE":
        return 1
    return 0 if evaluation["passed"] in (None, True) else 3


def cmd_evaluation(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.evaluation", evaluation_id=options.evaluation))
    return 0


def cmd_evaluate_cancel(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.evaluate.cancel"))
    return 0


def cmd_activate(options: Any, paths: AppPaths) -> int:
    result = _call(paths, "adapt.activate", adapter_id=options.adapter)
    _say(f"Active: {result['active']} (was {result['previous']}). Undo with: suar adapt rollback")
    return 0


def cmd_rollback(options: Any, paths: AppPaths) -> int:
    result = _call(paths, "adapt.rollback")
    _say(f"Rolled back {result['rolled_back']}. Active: {result['active']}")
    return 0


def cmd_list(options: Any, paths: AppPaths) -> int:
    listing = _call(paths, "adapt.list")
    if options.json:
        _show(listing)
        return 0
    _say(f"Active: {listing['active']}")
    for item in listing["adapters"]:
        state = "archived" if item["archived"] else "intact" if item.get("intact") else "REFUSED"
        mark = "*" if item["active"] else " "
        problem = f"  {item['problem']}" if item.get("problem") else ""
        _say(f"{mark} {item['adapter_id']}  {state:<8} {item['created_utc']}{problem}")
    return 0


def cmd_show(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.show", adapter_id=options.adapter))
    return 0


def cmd_archive(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.archive", adapter_id=options.adapter))
    return 0


def cmd_status(options: Any, paths: AppPaths) -> int:
    _show(_call(paths, "adapt.status"))
    return 0


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested(NAME, "Adapt the local model to your corrections (LoRA)")

    def content_options(child: Any) -> None:
        child.add_argument(
            "--with-content",
            action="store_true",
            help="include the task's tool results (file, page and command output) in the example",
        )
        child.add_argument("--note", help="a note stored with the example")

    child = add(group, "mark", cmd_mark, "Use a task that went well as a training example")
    child.add_argument("task")
    content_options(child)
    child = add(group, "correct", cmd_correct, "Say what a task should have done at one step")
    child.add_argument("task")
    child.add_argument("--step", type=int, help="the step to correct (default: after the last)")
    child.add_argument("--tool", help="the tool it should have called")
    child.add_argument("--args", help="that call's arguments, as a JSON object")
    child.add_argument("--summary", help="instead: the answer it should have finished with")
    child.add_argument("--evidence", help="step numbers the corrected answer rests on: 1,2")
    content_options(child)

    dataset = group.add_parser("dataset", help="Inspect, remove or export examples")
    actions = dataset.add_subparsers(required=True, metavar="ACTION")
    add(actions, "list", cmd_dataset_list, "List examples").add_argument(
        "--json", action="store_true"
    )
    add(actions, "show", cmd_dataset_show, "Show one example in full").add_argument("example")
    child = add(actions, "remove", cmd_dataset_remove, "Remove one example, or a task's examples")
    child.add_argument("example", nargs="?")
    child.add_argument("--task")
    add(
        actions, "export", cmd_dataset_export, "Write the split dataset to a new directory"
    ).add_argument("directory")

    train = group.add_parser("train", help="Run or inspect a training job")
    actions = train.add_subparsers(required=True, metavar="ACTION")
    child = add(actions, "start", cmd_train_start, "Start training on the current dataset")
    child.add_argument("--iterations", type=int)
    child.add_argument("--resume", metavar="JOB", help="continue a stopped job from its checkpoint")
    child.add_argument("--wait", action="store_true", help="follow the job until it ends")
    child = add(actions, "status", cmd_train_status, "Show training jobs")
    child.add_argument("job", nargs="?")
    child.add_argument("--json", action="store_true")
    add(actions, "cancel", cmd_train_cancel, "Stop the running job, keeping a checkpoint")

    child = add(group, "evaluate", cmd_evaluate, "Score a candidate against what is active now")
    child.add_argument("adapter", nargs="?", help="omit to score only the active configuration")
    child.add_argument("--detach", action="store_true")
    child.add_argument("--json", action="store_true")
    add(group, "evaluation", cmd_evaluation, "Show an evaluation").add_argument(
        "evaluation", nargs="?"
    )
    add(group, "evaluate-cancel", cmd_evaluate_cancel, "Stop the running evaluation")
    add(
        group, "activate", cmd_activate, "Make an adapter that passed its gate active"
    ).add_argument("adapter")
    add(group, "rollback", cmd_rollback, "Undo the latest activation")
    add(group, "list", cmd_list, "List adapters").add_argument("--json", action="store_true")
    add(group, "show", cmd_show, "Show an adapter's manifest and evaluations").add_argument(
        "adapter"
    )
    add(group, "archive", cmd_archive, "Delete an inactive adapter's weights").add_argument(
        "adapter"
    )
    add(group, "status", cmd_status, "Show what is active and what is running")
