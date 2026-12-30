"""P6-01: applications, Accessibility and one-shot capture, against a recorded desktop.

The real ``suar-desktop`` binary runs in every test; ``SUAR_DESKTOP_FIXTURE`` swaps macOS for a
fixture file, and the fixture's journal shows what the helper did and did not do.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from desktop_support import (
    DESKTOP_TOOLS,
    FRAMES,
    NOTES,
    ROOT,
    SECRET,
    SETTINGS,
    VAULT,
    Node,
    World,
    node,
    observation,
    receipt,
    refs,
)
from suar import features
from suar.clock import system_clock
from suar.config import Config
from suar.desktop import protected
from suar.desktop.errors import DesktopFailure
from suar.desktop.geometry import to_pixels, to_points
from suar.desktop.refs import Handle, reidentify
from suar.desktop.wire import Tree
from suar.errors import ConfigError, NotFound
from suar.paths import AppPaths

Run = Callable[[Any], Any]
Desk = Callable[..., Harness]
SOURCES = ROOT / "apps/helpers/desktop"
WINDOW = {"title": "Draft", "role": "AXWindow", "subrole": "AXStandardWindow", "identifier": ""}
NOTES_APP = {"bundle_id": NOTES, "pid": 4101, "started_ms": 1_700_000_004_101}


@pytest.fixture
def world(base: Path) -> World:
    return World(base)


@pytest.fixture
def desk(harness: Callable[..., Harness], world: World) -> Desk:
    def build(*replies: Any, **options: Any) -> Harness:
        return harness(*replies, features=[world.builder()], **options)

    return build


def with_settings(config: Config, **settings: object) -> Config:
    return config.model_copy(update={"features": {"desktop": settings}})


def element(tree: Node, title: str, index: int = 0) -> Node:
    found: Node = [item for item in tree["elements"] if item.get("title") == title][index]
    return found


def act_request(tree: Node, title: str, index: int = 0, **changes: Any) -> Node:
    target = element(tree, title, index)
    return {
        "op": "press",
        "app": NOTES_APP,
        "window": WINDOW,
        "path": target["path"],
        "fingerprint": target["fingerprint"],
        "chain": target["chain"],
        "expected_revision": tree["revision"],
        "settle_ms": 0,
    } | changes


# -- the helper's contract ---------------------------------------------------------------------


def test_tree_is_pruned_bounded_and_never_reads_a_password(world: World) -> None:
    code, tree = world.helper("tree", {"bundle_id": NOTES})
    assert code == 0 and tree["part"] == "window" and tree["window"]["title"] == "Draft"
    roles = [item["role"] for item in tree["elements"]]
    assert "AXGroup" not in roles, "containers that say nothing are dropped"
    assert element(tree, "Delete", 1)["path"] == "2.1", "paths keep the real child positions"
    password = element(tree, "Password")
    assert password["secure"] and "value" not in password and not password["settable"]
    assert SECRET not in json.dumps(tree)
    assert world.events("secure_value_read") == [], "the value of a secure field is never asked for"
    assert element(tree, "Subject")["value"] == "Hello"

    _, few = world.helper("tree", {"bundle_id": NOTES, "max_elements": 3})
    assert len(few["elements"]) == 3 and few["truncated"]
    _, shallow = world.helper("tree", {"bundle_id": NOTES, "max_depth": 1})
    assert {item["depth"] for item in shallow["elements"]} == {1} and shallow["truncated"]
    _, small = world.helper("tree", {"bundle_id": NOTES, "max_nodes": 4})
    assert small["visited"] == 4 and small["truncated"] and not small["timed_out"]
    _, clipped = world.helper("tree", {"bundle_id": NOTES, "max_text": 5})
    assert clipped["elements"][0]["value"] == "Draft"


def test_revision_follows_what_the_window_means_not_what_is_typed(world: World) -> None:
    def revision() -> str:
        world.write()
        return str(world.helper("tree", {"bundle_id": NOTES})[1]["revision"])

    first = revision()
    assert revision() == first
    world.find("Subject")["value"] = "typed by the owner meanwhile"
    assert revision() == first
    world.notes["children"][1]["children"][0]["value"] = "Gamma"
    second = revision()
    assert second != first, "the name beside a button is part of what the button means"
    world.find("Save")["enabled"] = False
    assert revision() not in (first, second)


@pytest.mark.parametrize(
    "request_",
    [
        {"bundle_id": 5},
        {"bundle_id": NOTES, "max_depth": True},
        {"bundle_id": NOTES, "max_nodes": 0},
        {"bundle_id": NOTES, "window": "Draft"},
        {"bundle_id": NOTES, "protected": "x"},
    ],
)
def test_helper_rejects_a_malformed_request(world: World, request_: Node) -> None:
    code, error = world.helper("tree", request_)
    assert code == 2 and error["error"] == "INVALID_REQUEST" and error["performed"] == "no"


def test_helper_rejects_unknown_commands_and_arguments(world: World) -> None:
    assert world.helper("eval")[0] == 2
    assert world.helper("tree")[0] == 2, "a command that needs a request refuses to run bare"
    world.folder.joinpath("request.json").write_text("[1]")
    binary = str(features.helper("desktop"))
    import subprocess

    env = {"PATH": "/usr/bin:/bin", "SUAR_DESKTOP_FIXTURE": str(world.file)}
    for argv in (
        [binary, "tree", "--request", str(world.folder / "request.json")],
        [binary, "tree", "--request", str(world.folder / "missing.json")],
        [binary, "status", "extra"],
        [binary, "request", "full_disk_access"],
        [binary],
    ):
        done = subprocess.run(argv, capture_output=True, timeout=30, env=env)
        assert done.returncode == 2 and done.stdout == b""
        assert json.loads(done.stderr)["error"] in ("USAGE", "INVALID_REQUEST")


REFUSALS: list[tuple[str, Callable[[World, Node], Node], str]] = [
    ("stale generation", lambda w, r: r | {"expected_revision": "0" * 32}, "STALE_REVISION"),
    ("locked session", lambda w, r: (w.state.update(locked=True), r)[1], "SESSION_LOCKED"),
    (
        "unrelated bundle",
        lambda w, r: r | {"app": NOTES_APP | {"bundle_id": "com.x"}},
        "APP_CHANGED",
    ),
    ("recycled pid", lambda w, r: r | {"app": NOTES_APP | {"started_ms": 1}}, "APP_CHANGED"),
    (
        "password manager",
        lambda w, r: (
            r | {"app": {"bundle_id": VAULT, "pid": 4200, "started_ms": 1_700_000_004_200}}
        ),
        "PROTECTED_APP",
    ),
    (
        "system settings",
        lambda w, r: (
            r | {"app": {"bundle_id": SETTINGS, "pid": 4300, "started_ms": 1_700_000_004_300}}
        ),
        "PROTECTED_APP",
    ),
    ("owner's own list", lambda w, r: r | {"protected": [NOTES]}, "PROTECTED_APP"),
    ("not allowed", lambda w, r: r | {"allowed": ["com.other"]}, "APP_NOT_ALLOWED"),
    ("moved element", lambda w, r: r | {"path": "4"}, "ELEMENT_CHANGED"),
    ("other fingerprint", lambda w, r: r | {"fingerprint": "ab" * 12}, "ELEMENT_CHANGED"),
    ("window gone", lambda w, r: r | {"window": WINDOW | {"title": "Other"}}, "WINDOW_CHANGED"),
    (
        "two windows alike",
        lambda w, r: (w.state["apps"][0]["windows"].append(w.notes), r)[1],
        "AMBIGUOUS_WINDOW",
    ),
    (
        "system dialog",
        lambda w, r: (
            (w.notes.update(subrole="AXSystemDialog"), r)[1]
            | {"window": WINDOW | {"subrole": "AXSystemDialog"}}
        ),
        "PROTECTED_WINDOW",
    ),
    (
        "no accessibility",
        lambda w, r: (w.state["permissions"].update(accessibility=False), r)[1],
        "PERMISSION_REQUIRED",
    ),
    (
        "this application not allowed",
        lambda w, r: (w.state["permissions"].update(denied_targets=[NOTES]), r)[1],
        "PERMISSION_REQUIRED",
    ),
]


@pytest.mark.parametrize(
    ("change", "expected"), [(c, e) for _, c, e in REFUSALS], ids=[n for n, *_ in REFUSALS]
)
def test_helper_refuses_to_act_on_anything_but_the_approved_target(
    world: World, change: Callable[[World, Node], Node], expected: str
) -> None:
    _, tree = world.helper("tree", {"bundle_id": NOTES})
    request = change(world, act_request(tree, "Save"))
    world.write()
    code, error = world.helper("act", request)
    assert (code, error["error"], error["performed"]) == (3, expected, "no")
    assert world.events("press") == [] and world.events("set_value") == []
    assert world.events("prompt") == [], "a refusal never raises the system prompt"


def test_helper_refuses_secure_disabled_and_unsupported_targets(world: World) -> None:
    _, tree = world.helper("tree", {"bundle_id": NOTES})
    typed = {"op": "set_value", "value": "x"}
    for title, extra, expected in (
        ("Password", typed, "SECURE_FIELD"),
        ("Password", {}, "SECURE_FIELD"),
        ("Send", {}, "ELEMENT_DISABLED"),
        ("Save", typed, "NOT_SETTABLE"),
        ("Broken", {}, "ACTION_REFUSED"),
    ):
        code, error = world.helper("act", act_request(tree, title, **extra))
        assert (code, error["error"], error["performed"]) == (3, expected, "no"), title
    assert [item["title"] for item in world.events("press")] == ["Broken"]
    assert world.events("set_value") == []
    code, error = world.helper("act", act_request(tree, "Save", op="eval"))
    assert code == 2


def test_helper_acts_once_and_observes_again(world: World) -> None:
    _, tree = world.helper("tree", {"bundle_id": NOTES})
    code, done = world.helper("act", act_request(tree, "Pinned"))
    assert code == 0 and done["outcome"] == "done"
    assert done["before"]["element"]["value"] == "0" and done["after"]["element"]["value"] == "1"
    assert done["after"]["revision"] == done["before"]["revision"]
    code, typed = world.helper("act", act_request(tree, "Subject", op="set_value", value="New"))
    assert code == 0 and typed["value_confirmed"] and typed["after"]["element"]["value"] == "New"
    code, off = world.helper("act", act_request(tree, "Amount", op="set_value", value="2"))
    assert code == 0 and off["value_confirmed"] is False
    code, stuck = world.helper("act", act_request(tree, "Stuck"))
    assert code == 0 and stuck["outcome"] == "uncertain"
    assert [item["event"] for item in world.events() if item["event"] != "command"] == [
        "press",
        "set_value",
        "set_value",
        "press",
    ]


def test_helper_menu_rules(world: World) -> None:
    def choose(*titles: str) -> tuple[int, Node]:
        return world.helper(
            "act", {"op": "menu", "app": NOTES_APP, "menu_path": list(titles), "settle_ms": 0}
        )

    assert choose("File", "Save")[1]["outcome"] == "done"
    assert choose("File", "Export", "PDF")[0] == 0
    for titles, expected in (
        (("Apple", "Log Out"), "SYSTEM_MENU"),
        (("Edit", "Copy"), "AMBIGUOUS_MENU_ITEM"),
        (("File", "Print"), "ELEMENT_DISABLED"),
        (("File", "Quit"), "MENU_ITEM_NOT_FOUND"),
        (("File", "Export"), "ACTION_UNSUPPORTED"),
        (("File",), "ACTION_UNSUPPORTED"),
        (("File", "Save", "As"), "MENU_ITEM_NOT_FOUND"),
    ):
        code, error = choose(*titles)
        assert (code, error["error"]) == (3, expected), titles
    assert [item["title"] for item in world.events("press")] == ["Save", "PDF"]


def test_without_permission_every_command_refuses_and_names_the_pane(world: World) -> None:
    world.state["permissions"] = {"accessibility": False, "screen_recording": False}
    world.write()
    _, status = world.helper("status")
    assert not status["permissions"]["accessibility"]["granted"]
    assert not status["permissions"]["screen_recording"]["granted"]
    capture = {"target": {"kind": "display"}, "out": str(world.folder / "f.png")}
    for command, request, pane in (
        ("tree", {"bundle_id": NOTES}, "Privacy & Security > Accessibility"),
        ("act", {"op": "menu", "app": NOTES_APP, "menu_path": ["File", "Save"]}, "Accessibility"),
        ("capture", capture, "Privacy & Security > Screen & System Audio Recording"),
    ):
        code, error = world.helper(command, request)
        assert (code, error["error"], error["performed"]) == (3, "PERMISSION_REQUIRED", "no")
        assert pane in error["details"]["pane"]
        assert error["details"]["settings_url"].startswith("x-apple.systempreferences:")
    assert not (world.folder / "f.png").exists()
    assert world.events("prompt") == [] and world.events("capture") == []
    assert world.helper("apps")[0] == 0, "listing applications needs no permission"


def test_ocr_reads_a_still_frame_and_admits_an_empty_one(world: World) -> None:
    code, text = world.helper("ocr", {"image": str(FRAMES / "frame.png")})
    assert code == 0 and (text["width"], text["height"]) == (800, 300)
    lines = [block["text"] for block in text["blocks"]]
    assert lines == ["Quarterly report ready", "Invoice total 4821"]
    top = text["blocks"][0]["box"]
    assert 0 < top[0] < 0.2 and 0.1 < top[1] < 0.4, "boxes are fractions from the top left"
    assert all(block["confidence"] > 0.5 for block in text["blocks"])
    assert world.helper("ocr", {"image": str(FRAMES / "blank.png")})[1]["blocks"] == []
    assert world.helper("ocr", {"image": str(world.file)})[1]["error"] == "IMAGE_UNREADABLE"


def test_only_one_file_can_capture_and_it_has_no_stream() -> None:
    sources = {path.name: path.read_text() for path in SOURCES.glob("*.swift")}
    users = sorted(name for name, text in sources.items() if "import ScreenCaptureKit" in text)
    assert users == ["Capture.swift"]
    everything = "\n".join(sources.values())
    for banned in (
        "SCStream(",
        "startCapture",
        "SCStreamOutput",
        "Timer",
        "DispatchSource",
        "CGEvent",
    ):
        assert banned not in everything, banned
    assert everything.count("captureFrame(") == 2, "one definition, one caller"
    assert everything.count("desktop.capture(") == 1, "reached from the capture command only"
    assert "SCShareableContent" not in everything.replace(sources["Capture.swift"], "")


def test_protected_lists_match_in_swift_and_python() -> None:
    text = (SOURCES / "Desktop.swift").read_text()

    def swift_set(name: str) -> set[str]:
        body = text.split(f"let {name}: Set<String> = [", 1)[1].split("]", 1)[0]
        return set(re.findall(r'"([^"]+)"', body))

    assert swift_set("protectedApps") == protected.PROTECTED_APPS
    assert swift_set("untouchableApps") == protected.UNTOUCHABLE_APPS
    assert swift_set("commandApps") == protected.RUNS_COMMANDS


# -- finding the same element again (pure) -----------------------------------------------------


def snapshot(world: World) -> Tree:
    world.write()
    return Tree.model_validate(world.helper("tree", {"bundle_id": NOTES})[1])


def handle_for(tree: Tree, title: str, index: int = 0) -> Handle:
    chosen = [item for item in tree.elements if item.title == title][index]
    assert tree.window is not None
    return Handle(
        ref="u1.1",
        bundle_id=tree.app.bundle_id,
        app_name=tree.app.name,
        pid=tree.app.pid,
        started_ms=tree.app.started_ms,
        window=tree.window.identity(),
        revision=tree.revision,
        unstable=tree.timed_out,
        element=chosen,
        twins=tuple(
            item.path
            for item in tree.elements
            if (item.fingerprint, item.chain) == (chosen.fingerprint, chosen.chain)
        ),
    )


def reason(handle: Handle, tree: Tree, match: str) -> str:
    with pytest.raises(DesktopFailure) as caught:
        reidentify(handle, tree, match)  # type: ignore[arg-type]
    return str(caught.value.details["reason"])


def test_an_unchanged_window_gives_back_the_same_element(world: World) -> None:
    before = snapshot(world)
    for title, index in (("Save", 0), ("Delete", 0), ("Delete", 1)):
        handle = handle_for(before, title, index)
        for match in ("window", "element"):
            assert reidentify(handle, snapshot(world), match).path == handle.element.path  # type: ignore[arg-type]


def test_a_changed_window_is_refused_in_window_mode(world: World) -> None:
    save = handle_for(snapshot(world), "Save")
    world.notes["children"].insert(0, node("AXStaticText", value="1 new message"))
    assert reason(save, snapshot(world), "window") == "STALE_REVISION"


def test_element_mode_follows_a_unique_element_and_refuses_look_alikes(world: World) -> None:
    before = snapshot(world)
    save, delete_beta = handle_for(before, "Save"), handle_for(before, "Delete", 1)
    world.notes["children"].insert(0, node("AXStaticText", value="1 new message"))
    moved = snapshot(world)
    assert reidentify(save, moved, "element").path == "4", "the one Save button, wherever it is"
    assert reason(delete_beta, moved, "element") == "AMBIGUOUS_ELEMENT"

    del world.notes["children"][0]
    del world.notes["children"][1]
    one_left = snapshot(world)
    assert [item.title for item in one_left.elements].count("Delete") == 1
    assert reason(delete_beta, one_left, "element") == "AMBIGUOUS_ELEMENT", (
        "the only Delete left belongs to another row"
    )

    world.notes["children"] = [
        item for item in world.notes["children"] if item.get("title") != "Save"
    ]
    assert reason(save, snapshot(world), "element") == "ELEMENT_GONE"


def test_identity_changes_are_refused_in_both_modes(world: World) -> None:
    before = snapshot(world)
    save, subject = handle_for(before, "Save"), handle_for(before, "Subject")
    changes: list[tuple[Callable[[], object], Handle, str]] = [
        (lambda: world.state["apps"][0].update(started_ms=5), save, "APP_CHANGED"),
        (lambda: world.find("Save").update(enabled=False), save, "ELEMENT_DISABLED"),
        (lambda: world.find("Subject").update(subrole="AXSecureTextField"), subject, "ELEMENT"),
    ]
    for change, handle, expected in changes:
        saved = json.dumps(world.state)
        change()
        for match in ("window", "element"):
            found = reason(handle, snapshot(world), match)
            assert found.startswith(expected) or found == "STALE_REVISION", (expected, match, found)
        world.state = json.loads(saved)
    renamed = snapshot(world).model_copy(
        update={"window": before.window.model_copy(update={"title": "Other"})}  # type: ignore[union-attr]
    )
    assert reason(save, renamed, "element") == "WINDOW_CHANGED"
    unstable = snapshot(world).model_copy(update={"timed_out": True})
    assert reason(save, unstable, "element") == "TREE_UNSTABLE"


def test_text_boxes_map_to_pixels_and_points_on_a_retina_frame() -> None:
    box = (0.05, 0.2, 0.5, 0.1)
    assert to_pixels(box, 800, 300) == (40, 60, 400, 30)
    window = (100, 50, 400, 150)
    assert to_points(box, window) == (120, 80, 200, 15), "half the pixels, offset by the window"
    assert to_points(box, window, current=window) == (120, 80, 200, 15)
    with pytest.raises(DesktopFailure, match="moved or resized"):
        to_points(box, window, current=(100, 60, 400, 150))


# -- through the supervisor --------------------------------------------------------------------


def test_observe_lists_controls_with_handles_and_no_password(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            registry = h.sup.broker.registry
            assert set(DESKTOP_TOOLS) <= set(registry.names())
            assert {registry.resolve(name).output for name in DESKTOP_TOOLS} == {"private"}
            task = await h.submit(("desktop.apps", {}), ("desktop.observe", {"bundle_id": NOTES}))
            assert await h.settle(task) == "SUCCEEDED"
            running = observation(h, task, 1)
            assert running["frontmost"] == NOTES
            assert {"bundle_id": VAULT, "name": "1Password", "off_limits": True} in running["apps"]
            seen = observation(h, task, 2)
            assert seen["window"] == "Draft" and seen["application"]["bundle_id"] == NOTES
            names = [control.get("name") for control in seen["controls"]]
            assert names.count("Delete") == 2 and "Save" in names
            assert all(re.fullmatch(r"u1\.\d+", control["ref"]) for control in seen["controls"])
            password = next(c for c in seen["controls"] if c.get("name") == "Password")
            assert "never read" in password["secure"] and "value" not in password
            assert SECRET not in json.dumps(receipt(h, task, 2))
            assert world.events("secure_value_read") == []

            task = await h.submit(("desktop.observe", {"bundle_id": NOTES, "query": "save"}))
            await h.settle(task)
            assert [c["name"] for c in observation(h, task)["controls"]] == ["Save"]

            task = await h.submit(("desktop.observe", {"bundle_id": NOTES, "part": "menu"}))
            await h.settle(task)
            commands = [item["path"] for item in observation(h, task)["menu_commands"]]
            assert ["File", "Save"] in commands and ["File", "Export", "PDF"] in commands
            assert not any(path[0] == "Apple" for path in commands)

            task = await h.submit(("desktop.observe", {}))
            await h.settle(task)
            assert observation(h, task)["application"]["bundle_id"] == NOTES, "frontmost by default"

    run(scenario())


def test_a_press_needs_approval_and_then_presses_exactly_that(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            found = await refs(h)
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Save"][0]}),
                ("desktop.press", {"ref": found["Pinned"][0]}),
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert world.events("press") == [], "nothing is pressed before the owner agrees"
            item = await h.decide()
            assert item["preview"]["summary"] == "Press Button “Save” in Notes"
            assert (
                item["preview"]["window"] == "Draft"
                and "EFFECT_UNKNOWN" in item["preview"]["reasons"]
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            item = await h.decide()
            assert "EFFECT_EXTERNAL" in item["preview"]["reasons"], "a checkbox toggles itself"
            assert await h.settle(task) == "SUCCEEDED"
            assert [event["title"] for event in world.events("press")] == ["Save", "Pinned"]
            pressed = observation(h, task, 3)
            assert pressed["control_now"]["value"] == "1" and not pressed["window_changed"]
            effects = [row["effect"] for row in h.sup.broker.actions(task)]
            assert effects == ["READ", "UNKNOWN", "EXTERNAL"]
            assert list(h.sup.paths.staging.iterdir()) == [], "request files do not outlive the run"

    run(scenario())


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (lambda w: w.notes["children"][1]["children"][0].update(value="Gamma"), "STALE_REVISION"),
        (lambda w: w.notes.update(title="Another document"), "WINDOW_NOT_FOUND"),
        (lambda w: w.state["apps"][0].update(started_ms=7), "APP_CHANGED"),
        (lambda w: w.state["apps"].pop(0), "APP_CHANGED"),
        (lambda w: w.state.update(locked=True), "SESSION_LOCKED"),
    ],
    ids=["neighbour changed", "window replaced", "app restarted", "app quit", "screen locked"],
)
def test_a_change_after_approval_fails_instead_of_pressing(
    desk: Desk, run: Run, work: Path, world: World, change: Callable[[World], object], error: str
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            found = await refs(h)
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Delete"][0]}),
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            change(world)
            world.write()
            await h.decide()
            await h.settle(task)
            result = receipt(h, task, 2)
            assert (result["state"], result["error_class"]) == ("FAILED", error)
            assert world.events("press") == []

    run(scenario())


def test_element_mode_presses_a_unique_control_in_a_changed_window(
    desk: Desk, run: Run, work: Path, world: World, config: Config
) -> None:
    async def scenario() -> None:
        async with desk(config=with_settings(config, match="element")) as h:
            await h.grant(work)
            found = await refs(h)
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Save"][0]}),
                ("desktop.press", {"ref": found["Delete"][1]}),
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            world.notes["children"].insert(0, node("AXStaticText", value="1 new message"))
            world.write()
            await h.decide()
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert [event["title"] for event in world.events("press")] == ["Save"]
            await h.decide()
            await h.settle(task)
            assert receipt(h, task, 3)["error_class"] == "AMBIGUOUS_ELEMENT"
            assert len(world.events("press")) == 1

    run(scenario())


def test_an_unconfirmed_press_is_unknown_and_a_rejected_one_failed(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            found = await refs(h)
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Stuck"][0]}),
            )
            await h.settle(task)
            await h.decide()
            assert await h.settle(task) == "WAITING_USER", "the owner says what happened"
            result = receipt(h, task, 2)
            assert (result["state"], result["error_class"]) == ("UNKNOWN", "OUTCOME_UNKNOWN")
            assert len(world.events("press")) == 1, "an unknown outcome is not retried"

            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Broken"][0]}),
                ("desktop.press", {"ref": found["Send"][0]}),
            )
            await h.settle(task)
            await h.decide()
            await h.settle(task)
            result = receipt(h, task, 2)
            assert (result["state"], result["error_class"]) == ("FAILED", "ACTION_REFUSED")

    run(scenario())


def test_typing_replaces_text_confirms_it_and_never_touches_a_password(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            found = await refs(h)
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.set_value", {"ref": found["Subject"][0], "text": "Quarterly"}),
                ("desktop.set_value", {"ref": found["Amount"][0], "text": "2"}),
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            item = await h.decide()
            assert (
                item["preview"]["text"] == "Quarterly"
                and "EFFECT_EXTERNAL" in item["preview"]["reasons"]
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert observation(h, task, 2)["control_now"]["value"] == "Quarterly"
            await h.decide()
            await h.settle(task)
            result = receipt(h, task, 3)
            assert (result["state"], result["error_class"]) == ("UNKNOWN", "VALUE_NOT_CONFIRMED")

            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.set_value", {"ref": found["Password"][0], "text": "letmein"}),
            )
            await h.settle(task)
            refused = receipt(h, task, 2)
            assert refused["error_class"] == "POLICY_DENIED" and refused["reasons"] == [
                "SECURE_FIELD"
            ]
            assert (await h.rpc("approval.list"))["approvals"] == [], (
                "not even offered for approval"
            )
            task = await h.submit(
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.press", {"ref": found["Password"][0]}),
            )
            await h.settle(task)
            assert receipt(h, task, 2)["reasons"] == ["SECURE_FIELD"]
            assert [event["secure"] for event in world.events("set_value")] == [False, False]

    run(scenario())


def test_menu_commands_need_approval_and_the_apple_menu_is_out(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.menu", {"bundle_id": NOTES, "path": ["File", "Save"]}))
            assert await h.settle(task) == "WAITING_APPROVAL"
            item = await h.decide()
            assert item["preview"]["summary"] == f"Choose File > Save in {NOTES}"
            assert await h.settle(task) == "SUCCEEDED"
            assert world.events("press") == [
                {"event": "press", "role": "AXMenuItem", "title": "Save"}
            ]

            for path, bundle in (
                (["Apple", "Log Out"], NOTES),
                (["File", "Save"], SETTINGS),
                (["File", "Save"], VAULT),
            ):
                task = await h.submit(("desktop.menu", {"bundle_id": bundle, "path": path}))
                await h.settle(task)
                assert receipt(h, task)["error_class"] == "POLICY_DENIED", (path, bundle)

            task = await h.submit(("desktop.menu", {"bundle_id": NOTES, "path": ["Edit", "Copy"]}))
            await h.settle(task)
            await h.decide()
            await h.settle(task)
            assert receipt(h, task)["error_class"] == "AMBIGUOUS_MENU_ITEM"
            assert len(world.events("press")) == 1

    run(scenario())


def test_opening_an_application_is_an_external_change_the_owner_approves(
    desk: Desk, run: Run, work: Path, world: World, base: Path
) -> None:
    async def scenario() -> None:
        document = work / "report.txt"
        document.write_text("v1")
        outside = base / "elsewhere.txt"
        outside.write_text("x")
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.open", {"bundle_id": NOTES}))
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert world.events("open") == []
            item = await h.decide()
            assert item["preview"]["summary"] == "Open Notes"
            assert item["preview"]["application"] == "/Applications/Notes.app"
            assert item["preview"]["reasons"] == ["EFFECT_EXTERNAL"]
            assert await h.settle(task) == "SUCCEEDED"
            assert observation(h, task)["was_running"] is True

            task = await h.submit(("desktop.open", {"bundle_id": NOTES, "files": [str(document)]}))
            assert await h.settle(task) == "WAITING_APPROVAL"
            item = await h.decide()
            assert item["preview"]["reasons"] == ["EFFECT_UNKNOWN"]
            assert await h.settle(task) == "SUCCEEDED"
            shown = observation(h, task)
            assert shown["documents"] == [{"path": str(document), "observed": "no"}]
            assert "only confirmed where observed is yes" in shown["note"]
            assert world.events("open")[-1]["urls"] == [document.as_uri()]

            task = await h.submit(("desktop.open", {"bundle_id": NOTES, "files": [str(outside)]}))
            await h.settle(task)
            reasons = (await h.rpc("approval.list"))["approvals"][0]["preview"]["reasons"]
            assert "OUTSIDE_SCOPE" in reasons
            await h.decide("DENY")
            await h.settle(task)

            task = await h.submit(("desktop.open", {"bundle_id": NOTES, "files": [str(document)]}))
            await h.settle(task)
            document.write_text("swapped after the owner looked")
            first = await h.decide()
            assert await h.settle(task) == "WAITING_APPROVAL", "a changed file is asked about again"
            assert (await h.rpc("approval.list"))["approvals"][0]["approval_id"] != first[
                "approval_id"
            ]
            assert len(world.events("open")) == 2

    run(scenario())


def test_open_refuses_what_would_run_code_leak_or_touch_protected_apps(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        script = work / "run.command"
        script.write_text("#!/bin/sh\n")
        async with desk() as h:
            await h.grant(work, network={"enabled": True, "hosts": ["example.com"]})
            for arguments, expected in (
                ({"bundle_id": "com.apple.Terminal", "files": [str(script)]}, ["WOULD_EXECUTE"]),
                ({"bundle_id": VAULT}, ["PROTECTED_APP"]),
                ({"bundle_id": NOTES, "url": "https://other.test/x"}, ["HOST_NOT_ALLOWED"]),
                (
                    {"bundle_id": NOTES, "url": "http://127.0.0.1:8080/"},
                    ["HOST_NOT_ALLOWED", "PRIVATE_ADDRESS"],
                ),
            ):
                task = await h.submit(("desktop.open", arguments))
                await h.settle(task)
                assert receipt(h, task)["reasons"] == expected, arguments
            for arguments in (
                {"bundle_id": NOTES, "url": "file:///etc/passwd"},
                {
                    "bundle_id": NOTES,
                    "url": "x-apple.systempreferences:com.apple.preference.security",
                },
                {"bundle_id": NOTES, "files": ["relative.txt"]},
                {"bundle_id": NOTES, "files": [str(work / "missing.txt")]},
                {"bundle_id": NOTES, "files": [str(script)], "url": "https://example.com/"},
                {"bundle_id": "com.example.not-installed"},
                {"bundle_id": "../../bin/sh"},
            ):
                task = await h.submit(("desktop.open", arguments))
                assert await h.settle(task) == "FAILED", arguments
                assert h.sup.broker.actions(task) == [], "rejected before anything was recorded"

            task = await h.submit(
                ("desktop.open", {"bundle_id": NOTES, "url": "https://example.com/a"})
            )
            assert await h.settle(task) == "WAITING_APPROVAL"
            await h.decide()
            assert await h.settle(task) == "SUCCEEDED"
            assert world.events("open") == [
                {"event": "open", "bundle_id": NOTES, "urls": ["https://example.com/a"]}
            ]

        async with desk() as h:
            await h.grant(work, scope_id="offline")
            task = await h.submit(
                ("desktop.open", {"bundle_id": NOTES, "url": "https://example.com/"}),
                scope_id="offline",
            )
            await h.settle(task)
            assert receipt(h, task)["reasons"] == ["DATA_EGRESS_DENIED"]

    run(scenario())


def test_a_launch_that_cannot_be_confirmed_is_unknown(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.open", {"bundle_id": "com.example.ghost"}))
            await h.settle(task)
            await h.decide()
            assert await h.settle(task) == "WAITING_USER"
            result = receipt(h, task)
            assert (result["state"], result["error_class"]) == ("UNKNOWN", "LAUNCH_UNCONFIRMED")
            assert len(world.events("open")) == 1

    run(scenario())


def captures(h: Harness) -> list[Node]:
    rows = h.sup.database.all("SELECT * FROM events WHERE kind='desktop.capture' ORDER BY seq")
    return [json.loads(row["payload_json"]) | {"task_id": row["task_id"]} for row in rows]


def test_a_screenshot_is_one_recorded_frame_with_its_text(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES, "window": "Draft"}))
            assert await h.settle(task) == "SUCCEEDED", "a single window is a read"
            shot = observation(h, task)
            assert shot["pixels"] == [800, 300] and shot["scale"] == 2.0
            assert shot["source"]["bundle_id"] == NOTES and shot["source"]["kind"] == "window"
            assert [line["text"] for line in shot["text"]] == [
                "Quarterly report ready",
                "Invoice total 4821",
            ]
            first = shot["text"][0]
            assert first["at"][0] == round(100 + first["box"][0] * 400), "points on the screen"
            image = h.sup.artifacts.read(shot["artifact_id"], task_id=task, limit=1 << 20)
            assert image == (FRAMES / "frame.png").read_bytes() or image.startswith(b"\x89PNG")
            assert h.sup.artifacts.describe(shot["artifact_id"])["mime"] == "image/png"
            assert len(receipt(h, task)["artifacts"]) == 2, "the frame and the text read from it"
            assert world.events("capture") == [
                {
                    "event": "capture",
                    "excluded": [],
                    "source": {
                        "bundle_id": NOTES,
                        "kind": "window",
                        "pid": 4101,
                        "title": "Draft",
                        "window_id": 1,
                    },
                }
            ]
            records = captures(h)
            assert len(records) == 1 and records[0]["status"] == "CAPTURED"
            assert (
                records[0]["task_id"] == task and records[0]["artifact_id"] == shot["artifact_id"]
            )
            listed = (await h.rpc("desktop.captures"))["captures"]
            assert [item["artifact_id"] for item in listed] == [shot["artifact_id"]]
            assert listed[0]["expires_utc"] == shot["deleted_after_utc"]

            world.state["frame_image"] = str(FRAMES / "blank.png")
            world.write()
            task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES}))
            await h.settle(task)
            blank = observation(h, task)
            assert blank["text"] == [] and "Do not guess" in blank["limitation"]

            task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES, "ocr": False}))
            await h.settle(task)
            assert "text" not in observation(h, task)

    run(scenario())


def test_a_whole_display_asks_first_and_protected_windows_are_never_captured(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.screenshot", {"target": "display"}))
            assert await h.settle(task) == "WAITING_APPROVAL"
            assert world.events("capture") == []
            item = await h.decide()
            assert item["preview"]["reasons"] == ["CAPTURES_WHOLE_DISPLAY"]
            assert await h.settle(task) == "SUCCEEDED"
            assert observation(h, task)["left_out"] == [VAULT]
            assert world.events("capture")[0]["excluded"] == [VAULT]

            task = await h.submit(("desktop.screenshot", {"bundle_id": VAULT}))
            await h.settle(task)
            assert receipt(h, task)["reasons"] == ["PROTECTED_APP"]
            for arguments in ({}, {"target": "display", "bundle_id": NOTES}):
                task = await h.submit(("desktop.screenshot", arguments))
                assert await h.settle(task) == "FAILED"
            assert len(world.events("capture")) == 1 and len(captures(h)) == 1

    run(scenario())


def test_nothing_looks_at_the_screen_unless_a_tool_call_asked(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        async with desk() as h:
            feature = next(item for item in h.sup.features if item.name == "desktop")
            assert feature.jobs == () and feature.on_event is None and feature.context is None
            await h.grant(work)
            await asyncio.sleep(0.5)
            assert world.events() == [], "dormant: the helper has not run at all"
            await h.rpc("system.status")
            await h.rpc("system.doctor")
            await h.rpc("desktop.status")
            await h.rpc("desktop.captures")
            assert feature.daily is not None
            feature.daily()
            found = await refs(h)
            task = await h.submit(
                ("desktop.apps", {}),
                ("desktop.observe", {"bundle_id": NOTES}),
                ("desktop.observe", {"bundle_id": NOTES, "part": "menu"}),
                ("desktop.press", {"ref": found["Save"][0]}),
            )
            await h.settle(task)
            await h.decide()
            assert await h.settle(task) == "SUCCEEDED"
            assert "capture" not in world.commands() and world.events("capture") == []
            assert captures(h) == []
            assert (await h.rpc("system.status"))["features"]["desktop"]["captures"] == 0

            for _ in range(2):
                task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES}))
                await h.settle(task)
            assert world.commands().count("capture") == 2 and len(world.events("capture")) == 2
            assert [item["status"] for item in captures(h)] == ["CAPTURED", "CAPTURED"]
            status = (await h.rpc("system.status"))["features"]["desktop"]
            assert status["captures"] == 2 and status["background_capture"] is False
            await asyncio.sleep(0.5)
            assert world.commands().count("capture") == 2
        assert world.commands().count("capture") == 2, "stopping the supervisor captures nothing"

    run(scenario())


def test_frames_are_deleted_after_their_time(
    desk: Desk, run: Run, work: Path, world: World, config: Config
) -> None:
    async def scenario() -> None:
        async with desk(config=with_settings(config, frame_ttl_seconds=3600)) as h:
            await h.grant(work)
            task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES}))
            assert await h.settle(task) == "SUCCEEDED"
            kept = receipt(h, task)["artifacts"]
            files = [
                h.sup.paths.artifacts / h.sup.artifacts.describe(item)["storage_path"]
                for item in kept
            ]
            feature = next(item for item in h.sup.features if item.name == "desktop")
            assert feature.daily is not None
            feature.daily()
            assert all(file.is_file() for file in files), "kept until its time is up"

            h.sup.database.clock = lambda: system_clock() + timedelta(hours=2)
            old = time.time() - 2 * 86400
            for file in files:
                os.utime(file, (old, old))
            feature.daily()
            assert not any(file.exists() for file in files)
            for item in kept:
                with pytest.raises(NotFound):
                    h.sup.artifacts.describe(item)
            listed = (await h.rpc("desktop.captures"))["captures"]
            assert listed[0]["removed_utc"] is not None, "the record of the capture stays"
            assert captures(h)[0]["status"] == "CAPTURED"

    run(scenario())


def test_a_missing_permission_is_explained_once_and_never_prompted(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        world.state["permissions"] = {"accessibility": False, "screen_recording": False}
        world.write()
        async with desk() as h:
            await h.grant(work)
            task = await h.submit(("desktop.observe", {"bundle_id": NOTES}))
            assert await h.settle(task) == "FAILED"
            result = receipt(h, task)
            assert result["error_class"] == "PERMISSION_REQUIRED"
            seen = result["observation"]
            assert seen["pane"] == "System Settings > Privacy & Security > Accessibility"
            assert seen["settings_url"].endswith("Privacy_Accessibility")
            assert "Only the owner can allow it" in seen["error"] and "do not retry" in seen["next"]
            assert world.commands() == ["tree"]

            for step in (
                ("desktop.observe", {}),
                ("desktop.menu", {"bundle_id": NOTES, "path": ["File", "Save"]}),
            ):
                task = await h.submit(step)
                assert await h.settle(task) == "FAILED"
            assert world.commands() == ["tree"], "a standing refusal is not probed again"

            task = await h.submit(("desktop.screenshot", {"bundle_id": NOTES}))
            assert await h.settle(task) == "FAILED"
            assert "Screen & System Audio Recording" in receipt(h, task)["observation"]["pane"]
            assert [item["status"] for item in captures(h)] == ["REFUSED"]
            assert world.events("capture") == [] and world.events("prompt") == []

            described = await h.rpc("desktop.status")
            assert len(described["todo"]) == 2 and "Accessibility" in described["todo"][0]
            status = (await h.rpc("system.status"))["features"]["desktop"]
            assert (status["accessibility"], status["screen_recording"]) == ("denied", "denied")

            world.state["permissions"] = {"accessibility": True, "screen_recording": True}
            world.write()
            assert (await h.rpc("desktop.status"))["todo"] == []
            task = await h.submit(("desktop.observe", {"bundle_id": NOTES}))
            assert await h.settle(task) == "SUCCEEDED", "the owner's probe lifts the refusal"

    run(scenario())


def test_doctor_reports_and_the_prompt_is_raised_once(
    desk: Desk, run: Run, work: Path, world: World
) -> None:
    async def scenario() -> None:
        world.state["permissions"] = {"accessibility": False, "screen_recording": True}
        world.write()
        async with desk() as h:
            assert (await h.rpc("system.status"))["features"]["desktop"][
                "accessibility"
            ] == "unknown"
            checks = {row["check"]: row for row in (await h.rpc("system.doctor"))["checks"]}
            assert checks["desktop.helper"]["status"] == "OK"
            assert checks["desktop.accessibility"]["status"] == "PROBLEM"
            assert "Privacy & Security > Accessibility" in checks["desktop.accessibility"]["detail"]
            assert checks["desktop.screen_recording"] == {
                "check": "desktop.screen_recording",
                "status": "OK",
                "detail": "granted",
            }
            assert world.events("prompt") == [], "the doctor only looks"

            ready = await h.rpc("desktop.grant", permission="screen_recording")
            assert ready == {"permission": "screen_recording", "granted": True, "prompted": False}
            first = await h.rpc("desktop.grant", permission="accessibility")
            assert first["prompted"] and not first["granted"] and "Only the owner" in first["todo"]
            second = await h.rpc("desktop.grant", permission="accessibility")
            assert not second["prompted"] and "already asked" in second["reason"]
            assert world.events("prompt") == [{"event": "prompt", "permission": "accessibility"}]
            third = await h.rpc("desktop.grant", permission="accessibility", again=True)
            assert third["prompted"] and len(world.events("prompt")) == 2
        async with desk() as h:
            again = await h.rpc("desktop.grant", permission="accessibility")
            assert not again["prompted"], "remembered across a restart"

    run(scenario())


def test_settings_are_checked_at_startup_and_can_narrow_the_applications(
    desk: Desk, run: Run, work: Path, world: World, config: Config, paths: AppPaths
) -> None:
    for wrong, where in (
        ({"match": "fuzzy"}, "match"),
        ({"frame_ttl_seconds": 1}, "frame_ttl_seconds"),
        ({"apps": ["not a bundle id"]}, "apps"),
        ({"continuous_capture": True}, "continuous_capture"),
    ):
        with pytest.raises(ConfigError, match=rf"features\.desktop\.{where}"):
            desk(config=with_settings(config, **wrong))

    async def scenario() -> None:
        chosen = with_settings(config, apps=["com.other.app"], protected_apps=[NOTES])
        async with desk(config=chosen) as h:
            await h.grant(work)
            task = await h.submit(("desktop.observe", {"bundle_id": NOTES}))
            await h.settle(task)
            assert receipt(h, task)["reasons"] == ["PROTECTED_APP", "APP_NOT_ALLOWED"]
            task = await h.submit(("desktop.observe", {}))
            assert await h.settle(task) == "FAILED"
            assert receipt(h, task)["error_class"] == "PROTECTED_APP", (
                "the helper checks the frontmost app"
            )
            assert world.events("secure_value_read") == []

    run(scenario())
