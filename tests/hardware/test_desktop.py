"""The real desktop on this Mac. Select with ``-m hardware``.

Only a window that this test creates is ever touched. Checks that need Accessibility or Screen
Recording skip with the exact prerequisite when macOS has not granted it; nothing here raises a
permission prompt.
"""

from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from desktop_support import FRAMES, ROOT
from suar import features

pytestmark = pytest.mark.hardware
BUNDLE = "com.suar.test.fixture"
PLIST = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>{BUNDLE}</string>
<key>CFBundleName</key><string>SuarFixture</string>
<key>CFBundleExecutable</key><string>SuarFixture</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
</dict></plist>
"""
Node = dict[str, Any]


def helper(
    command: str, request: Node | None = None, folder: Path | None = None
) -> tuple[int, Node]:
    argv = [str(features.helper("desktop")), command]
    if request is not None:
        assert folder is not None
        file = folder / "request.json"
        file.write_text(json.dumps(request))
        argv += ["--request", str(file)]
    env = {"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"]}
    done = subprocess.run(argv, capture_output=True, timeout=60, env=env)
    return done.returncode, json.loads(done.stdout if done.returncode == 0 else done.stderr)


def granted(permission: str) -> bool:
    return bool(helper("status")[1]["permissions"][permission]["granted"])


def blocked(permission: str) -> str:
    grant = helper("status")[1]["permissions"][permission]
    return (
        f"Blocked: needs {permission} for the app that runs this test, granted in {grant['pane']}"
    )


@pytest.fixture(scope="module")
def window(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Node, Path]]:
    """Our own application with one window, started without taking the focus."""
    folder = tmp_path_factory.mktemp("fixture-app")
    bundle = folder / "SuarFixture.app/Contents"
    (bundle / "MacOS").mkdir(parents=True)
    (bundle / "Info.plist").write_text(PLIST)
    binary = bundle / "MacOS/SuarFixture"
    subprocess.run(
        [
            "/usr/bin/xcrun",
            "swiftc",
            "-O",
            "-swift-version",
            "6",
            "-o",
            str(binary),
            str(FRAMES / "FixtureApp.swift"),
        ],
        check=True,
        timeout=300,
    )
    log = folder / "presses.log"
    process = subprocess.Popen([str(binary), str(log)])
    try:
        deadline = time.monotonic() + 20
        found: Node | None = None
        while found is None and time.monotonic() < deadline:
            running = helper("apps")[1]["apps"]
            found = next((item for item in running if item["bundle_id"] == BUNDLE), None)
            time.sleep(0.2)
        assert found is not None, "the fixture application did not appear"
        assert found["pid"] == process.pid
        yield found, folder
    finally:
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=10)


def test_status_and_running_applications_need_no_permission() -> None:
    code, status = helper("status")
    assert code == 0 and status["contract"] == 1 and status["fixture"] is False
    assert status["os_version"].split(".")[:2] == platform.mac_ver()[0].split(".")[:2]
    assert status["session"] == {"gui": True, "locked": False}
    assert status["helper"]["path"] == str(features.helper("desktop"))
    code, running = helper("apps")
    assert code == 0 and "com.apple.finder" in {item["bundle_id"] for item in running["apps"]}


def test_the_helper_sources_build_without_warnings(tmp_path: Path) -> None:
    done = subprocess.run(
        ["/bin/sh", str(ROOT / "scripts/build_helper.sh"), "desktop"],
        capture_output=True,
        timeout=600,
    )
    assert done.returncode == 0, done.stderr.decode()


def test_our_window_is_listed_with_a_stable_identity(window: tuple[Node, Path]) -> None:
    found, _ = window
    assert found["name"] == "SuarFixture" and found["policy"] == "regular"
    assert found["started_ms"] > 0, "launch time guards against a reused pid"


def test_without_accessibility_reading_and_acting_are_refused(window: tuple[Node, Path]) -> None:
    if granted("accessibility"):
        pytest.skip(
            "Accessibility is granted here; the denied path is covered by the fixture tests"
        )
    found, folder = window
    code, error = helper("tree", {"bundle_id": BUNDLE}, folder)
    assert (code, error["error"], error["performed"]) == (3, "PERMISSION_REQUIRED", "no")
    request = {
        "op": "menu",
        "app": {key: found[key] for key in ("bundle_id", "pid", "started_ms")},
        "menu_path": ["File", "Close"],
    }
    code, error = helper("act", request, folder)
    assert (code, error["error"]) == (3, "PERMISSION_REQUIRED")
    assert not (folder / "presses.log").exists()


def test_without_screen_recording_capture_is_refused(window: tuple[Node, Path]) -> None:
    if granted("screen_recording"):
        pytest.skip(
            "Screen Recording is granted here; the denied path is covered by the fixture tests"
        )
    _, folder = window
    out = folder / "frame.png"
    request = {"target": {"kind": "window", "bundle_id": BUNDLE}, "out": str(out), "ocr": True}
    code, error = helper("capture", request, folder)
    assert (code, error["error"]) == (3, "PERMISSION_REQUIRED") and not out.exists()


def test_reads_and_presses_our_own_window(window: tuple[Node, Path]) -> None:
    if not granted("accessibility"):
        pytest.skip(blocked("accessibility"))
    found, folder = window
    code, tree = helper("tree", {"bundle_id": BUNDLE}, folder)
    assert code == 0 and tree["window"]["title"] == "SUAR fixture"
    by_title = {item.get("title") or item.get("description", ""): item for item in tree["elements"]}
    assert "do-not-read-me" not in json.dumps(tree)
    assert by_title["Passphrase"]["secure"] and "value" not in by_title["Passphrase"]
    base = {
        "app": {key: found[key] for key in ("bundle_id", "pid", "started_ms")},
        "window": {key: tree["window"][key] for key in ("title", "role", "subrole", "identifier")},
        "expected_revision": tree["revision"],
    }

    def target(name: str) -> Node:
        chosen = by_title[name]
        return base | {key: chosen[key] for key in ("path", "fingerprint", "chain")}

    code, refused = helper("act", target("Passphrase") | {"op": "set_value", "value": "x"}, folder)
    assert (code, refused["error"]) == (3, "SECURE_FIELD")
    code, stale = helper(
        "act", target("Press me") | {"op": "press", "expected_revision": "0" * 32}, folder
    )
    assert (code, stale["error"]) == (3, "STALE_REVISION")
    assert not (folder / "presses.log").exists()
    code, pressed = helper("act", target("Press me") | {"op": "press"}, folder)
    assert code == 0 and pressed["outcome"] == "done"
    assert (folder / "presses.log").read_text() == "pressed\n"
    code, typed = helper(
        "act", target("Note") | {"op": "set_value", "value": "typed by SUAR"}, folder
    )
    assert code == 0 and typed["value_confirmed"] is True


def test_captures_our_own_window_once(window: tuple[Node, Path]) -> None:
    if not granted("screen_recording"):
        pytest.skip(blocked("screen_recording"))
    _, folder = window
    out = folder / "frame.png"
    request = {"target": {"kind": "window", "bundle_id": BUNDLE}, "out": str(out), "ocr": True}
    code, capture = helper("capture", request, folder)
    assert code == 0 and out.read_bytes().startswith(b"\x89PNG")
    assert capture["frame"]["source"]["title"] == "SUAR fixture"
    assert capture["frame"]["width"] == round(380 * capture["frame"]["scale"])
    assert any("SUAR fixture window" in block["text"] for block in capture["ocr"]["blocks"])


def test_activating_our_own_application_is_confirmed(window: tuple[Node, Path]) -> None:
    found, folder = window
    code, _ = helper("locate", {"bundle_id": BUNDLE}, folder)
    if code != 0:
        pytest.skip("LaunchServices does not know the fixture application; this test never adds it")
    code, launch = helper("open", {"bundle_id": BUNDLE}, folder)
    assert code == 0 and launch["was_running"] is True and launch["app"]["pid"] == found["pid"]
