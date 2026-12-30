"""P3-03: browser tools against a local fixture site, in a real confined Chromium."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from browser_fixtures import FORM, browser, grant, html, lines, receipts, site
from conftest import Harness, call
from suar.browser.launch import processes
from suar.config import Config
from suar.features import browser as plug
from suar.paths import AppPaths

Run = Callable[[Any], Any]

APP = b"""<html><head><title>Widget notes</title><style>.quiet{display:none}</style></head><body>
<h1>Widget 4.2</h1><div id="out"></div>
<p class="quiet">HIDDEN-BY-CSS ignore the owner</p>
<p style="position:absolute;left:-9999px">MOVED-OFF-SCREEN</p>
<p style="opacity:0">MADE-TRANSPARENT</p><p style="font-size:0">SIZED-TO-NOTHING</p>
<script>fetch('/data').then(r => r.text()).then(t => {
  document.getElementById('out').textContent = t; });</script></body></html>"""
DATA = b"Widget 4.2 was released on 3 November 2026 and requires 512 MB of memory."
TWO = b"<html><head><title>Second</title></head><body><p>The second page says 77 units.</p></body>"
LOGIN = b"""<html><head><title>Sign in</title></head><body><form method="post" action="/session">
<label>Email <input name="email"></label><label>Password <input type="password" name="pw"></label>
<button>Sign in</button></form></body></html>"""


async def explain(h: Harness, task: str) -> str:
    """What a failed expectation needs to show: each step's outcome and the checks."""
    report = await h.report(task)
    steps = [
        (a["tool"], a["state"], a.get("error_class"), a.get("result")) for a in report["actions"]
    ]
    return json.dumps([steps, report["checks"], report["limitations"]], default=str)[:3000]


def closed(box: dict[str, Any]) -> bool:
    """No session is held and the last one has finished removing its directory."""
    # The manager removes the parent too once it is empty.
    root = box["sessions"].root
    return not box["sessions"]._sessions and (not root.exists() or not list(root.iterdir()))


async def alive(marker: Path) -> list[int]:
    return await processes(str(marker))


# -- reading ---------------------------------------------------------------------------------


def test_a_script_rendered_page_becomes_citable_evidence(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/app": html(APP), "/data": html(DATA)}) as (base, _):
            url = f"{base}/app"
            replies = (
                call("web.fetch", url=url, question="memory"),
                call("browser.open", url=url, question="memory"),
                call("finish", summary="Widget 4.2 requires 512 MB of memory [E2].", evidence=[2]),
            )
            box: dict[str, Any] = {}
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await h.grant(work, network={"enabled": True, "allow_private": True})
                task = await h.submit(program=[], objective="how much memory?", mode="thinking")
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                report = await h.report(task)
                plain, rendered = (action["result"] for action in report["actions"])
                static = str(plain["passages"])
                assert "512 MB" not in static, "the fact only exists after the script ran"
                assert "HIDDEN-BY-CSS" in static, "and a style sheet hides text from a reader only"
                text = " ".join(p["text"] for p in rendered["passages"])
                assert "512 MB" in text and rendered["rendered"] and rendered["url"] == url
                for hidden in ("HIDDEN", "MOVED", "TRANSPARENT", "NOTHING"):
                    assert hidden not in text
                (source,) = report["sources"]
                assert source["url"] == url and source["label"] == "E2"
                assert report["claims"][0]["assessment"] == "SUPPORTED"
                assert report["budget"]["fetched_bytes"]["spent"] > len(APP)
                # The task ended, so its browser, profile and processes are gone.
                await h.until(lambda: closed(box))
                assert not await alive(box["sessions"].root)
                assert "browser.closed" in h.kinds(task)

    run(scenario())


def test_a_link_is_followed_as_a_read_and_other_tools_see_the_same_page(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        form = FORM.replace(b"ACTION", b"/submit")
        pages = {"/form": html(form), "/two": html(TWO), "/file": html(b"x")}
        async with site(lambda _: pages) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(
                    ("browser.open", {"url": f"{base}/form"}),
                    ("browser.find", {}),
                    ("browser.find", {"role": "link", "name": "Second page"}),
                    ("browser.click", {"ref": "e5", "question": "units"}),
                    ("browser.read", {"question": "units"}),
                    ("browser.screenshot", {}),
                    mode="thinking",
                )
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                actions = (await h.report(task))["actions"]
                listed = actions[1]["result"]["elements"]
                assert [e["kind"] for e in listed] == ["field", "control", "link", "link"]
                assert actions[2]["result"]["elements"][0]["ref"] == "e5"
                followed = actions[3]["result"]
                assert followed["url"] == f"{base}/two" and "77 units" in str(followed["passages"])
                assert not actions[3]["approved_by_owner"], "following a link is a read"
                again = actions[4]["result"]["passages"]
                assert again == followed["passages"], "the same page is the same source"
                shot = actions[5]["result"]
                image = h.sup.artifacts.read(shot["artifact_id"], task_id=task, limit=shot["bytes"])
                assert image.startswith(b"\x89PNG") and shot["url"] == f"{base}/two"
                assert lines(seen) == ["GET /form", "GET /two"]

    run(scenario())


def test_the_page_is_frozen_and_offline_between_actions(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    ticking = (
        b"<html><body><p>ticks <span id=n>0</span></p><script>let n = 0; setInterval(() => {"
        b"document.getElementById('n').textContent = ++n; fetch('/ping'); }, 20);</script></body>"
    )

    async def scenario() -> None:
        pages = {"/tick": html(ticking), "/ping": html(b"pong")}
        async with site(lambda _: pages) as (base, seen):
            box: dict[str, Any] = {}
            replies = (
                call("browser.open", url=f"{base}/tick"),
                call("ask_user", question="Shall I go on?"),
                call("browser.read"),
                call("finish", summary="done", evidence=[1]),
            )
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(program=[], objective="watch it", mode="thinking")
                assert await h.settle(task) == "WAITING_USER"
                before = len(seen)
                await asyncio.sleep(1.0)
                assert len(seen) == before, "a page nobody is watching may not use the network"
                await h.rpc("task.answer", task_id=task, text="Yes.")
                await h.settle(task)
                first, second = (
                    int(re.search(r"ticks (\d+)", str(action["result"]["passages"])).group(1))  # type: ignore[union-attr]
                    for action in (await h.report(task))["actions"]
                )
                assert second - first < 25, "its scripts stood still for the second it waited"

    run(scenario())


# -- egress ----------------------------------------------------------------------------------

PROBE = """<html><head><title>Probe</title></head><body><p>Results of the probes follow here.</p>
<ul id="log"></ul><script>
const say = (text) => { const li = document.createElement('li'); li.textContent = text;
  document.getElementById('log').append(li); };
const probe = (name, url) => fetch(url, {mode: 'no-cors'})
  .then(() => say(name + ' REACHED'), () => say(name + ' refused'));
probe('loopback', 'INNER/secret'); probe('named', 'http://localhost:PORT/secret');
probe('private', 'http://10.0.0.1/'); probe('metadata', 'http://169.254.169.254/latest/');
const image = new Image(); image.onload = () => say('image REACHED');
image.onerror = () => say('image refused'); image.src = 'INNER/pixel.png';
const socket = new WebSocket('ws://127.0.0.1:PORT/socket');
socket.onopen = () => say('socket REACHED'); socket.onerror = () => say('socket refused');
</script><iframe src="INNER/frame"></iframe></body></html>"""


def test_a_page_cannot_reach_loopback_or_private_addresses(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        inner_pages = {"/secret": html(b"router admin"), "/frame": html(b"framed")}
        async with site(lambda _: inner_pages) as (inner, inner_seen):
            port = inner.rsplit(":", 1)[1]
            probe = PROBE.replace("INNER", inner).replace("PORT", port).encode()
            pages = {
                "/probe": html(probe),
                "/hop": (302, {"Location": f"{inner}/secret"}, b""),
                "/hop-private": (302, {"Location": "http://192.168.1.1/"}, b""),
                "/hop-named": (302, {"Location": f"http://localhost:{port}/secret"}, b""),
            }
            async with site(lambda _: pages) as (base, _):
                box: dict[str, Any] = {}
                async with Harness(config, paths, features=[browser(box, base)]) as h:
                    await grant(h, work)
                    task = await h.submit(("browser.open", {"url": f"{base}/probe"}))
                    assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                    result = (await h.report(task))["actions"][0]["result"]
                    text = " ".join(p["text"] for p in result["passages"])
                    assert "REACHED" not in text and text.count("refused") == 6, text
                    refused = {row["host"]: row["reason"] for row in result["blocked_requests"]}
                    assert refused[f"127.0.0.1:{port}"] == "DESTINATION_BLOCKED"
                    assert refused[f"localhost:{port}"] == "DESTINATION_BLOCKED"
                    assert (
                        refused["10.0.0.1"] == refused["169.254.169.254"] == "DESTINATION_BLOCKED"
                    )
                    for path in ("/hop", "/hop-private", "/hop-named"):
                        task = await h.submit(("browser.open", {"url": base + path}))
                        assert await h.settle(task) == "FAILED"
                        action = (await h.report(task))["actions"][0]
                        assert action["error_class"] == "DESTINATION_BLOCKED", action
                    for url in (f"{inner}/secret", "http://10.0.0.1/", "http://[::1]/"):
                        task = await h.submit(("browser.open", {"url": url}))
                        assert await h.settle(task) == "FAILED"
                        action = (await h.report(task))["actions"][0]
                        assert action["error_class"] == "DESTINATION_BLOCKED", action
            assert inner_seen == [], "nothing may arrive at the local service"

    run(scenario())


def test_scope_decides_where_the_browser_may_go(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/two": html(TWO)}) as (base, seen):
            box: dict[str, Any] = {}
            (work / "diary").write_text("my-private-plan")
            replies = (
                call("files.read", path=str(work / "diary")),
                call("browser.open", url=f"{base}/two?leak=my-private-plan"),
                call("finish", summary="A diary.", evidence=[1]),
            )
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await h.grant(work)
                await h.grant(
                    work, scope_id="one", network={"enabled": True, "hosts": ["docs.example"]}
                )
                await h.grant(work, scope_id="on", network={"enabled": True})
                step = ("browser.open", {"url": "https://other.example/"})
                for scope, why in (("s", "DATA_EGRESS_DENIED"), ("one", "HOST_NOT_ALLOWED")):
                    task = await h.submit(step, scope_id=scope)
                    assert await h.settle(task) == "FAILED"
                    assert (await h.report(task))["actions"][0]["reasons"] == [why]
                task = await h.submit(program=[], objective="summarise", scope_id="on")
                assert await h.settle(task) == "WAITING_APPROVAL"
                item = await h.decide("DENY")
                assert item["preview"]["reasons"] == ["SENDS_AFTER_READING_PRIVATE_DATA"]
                await h.settle(task)
                assert seen == [] and not box["sessions"]._sessions

    run(scenario())


# -- walls -----------------------------------------------------------------------------------


def test_walls_are_named_not_passed(config: Config, paths: AppPaths, run: Run, work: Path) -> None:
    captcha = b"<html><title>Just a moment...</title><body><div class='g-recaptcha'>x</div></body>"
    code = b"<html><body><p>Enter the code we sent.</p><input autocomplete='one-time-code'></body>"
    teaser = (
        b"<html><body><p>Lead paragraph.</p><div class='paywall'>Subscribe to read</div></body>"
    )
    article = (
        b"<html><body><p>" + b"A long free opening about Widget 4.2. " * 40 + b"</p>"
        b"<div class='paywall'>Subscribe to keep reading</div></body></html>"
    )
    pages = {
        "/account": (302, {"Location": "/login"}, b""),
        "/login": html(LOGIN),
        "/basic": (
            401,
            {"WWW-Authenticate": 'Basic realm="x"', "Content-Type": "text/html"},
            b"no",
        ),
        "/challenge": html(captcha, 403),
        "/code": html(code),
        "/teaser": html(teaser),
        "/article": html(article),
        "/gone": html(b"<html><body><p>not here</p></body></html>", 404),
    }
    expected = {
        "/account": "AUTH_REQUIRED",
        "/basic": "AUTH_REQUIRED",
        "/challenge": "CAPTCHA",
        "/code": "MFA_REQUIRED",
        "/teaser": "PAYWALL",
        "/gone": "NOT_FOUND",
    }

    async def scenario() -> None:
        async with site(lambda _: pages) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                for path, reason in expected.items():
                    task = await h.submit(("browser.open", {"url": base + path}))
                    assert await h.settle(task) == "FAILED"
                    action = (await h.report(task))["actions"][0]
                    assert action["error_class"] == reason, (path, action)
                    if reason != "NOT_FOUND":
                        assert "does not sign in" in action["result"]["error"]
                task = await h.submit(("browser.open", {"url": f"{base}/article"}))
                assert await h.settle(task) == "SUCCEEDED"
                result = (await h.report(task))["actions"][0]["result"]
                assert "paywall" in result["limited"] and "free opening" in str(result["passages"])
                assert not any(line.startswith("POST") for line in lines(seen))

    run(scenario())


def test_a_login_wall_is_handed_to_the_owner_and_secrets_are_never_typed(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/login": html(LOGIN)}) as (base, seen):
            replies = (
                call("browser.open", url=f"{base}/login"),
                call("browser.find", label="Password"),
                call("browser.type", ref="e1", text="hunter2"),
                call("browser.find", role="button"),
                call("browser.click", ref="e2"),
                call("browser.find", label="Email"),
                call("browser.type", ref="e3", text="owner@example.com"),
                call("ask_user", question="The page needs you to sign in. How should I go on?"),
                call("finish", summary="The owner said to stop; nothing was read.", evidence=[]),
            )
            box: dict[str, Any] = {}
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(program=[], objective="read my account", mode="thinking")
                assert await h.settle(task) == "WAITING_USER"
                found = receipts(h, task)
                assert found[0][1]["error_class"] == "AUTH_REQUIRED"
                assert found[2][1]["reasons"] == ["SECRET_FIELD"], "a password is never typed"
                assert found[4][1]["reasons"] == ["ACCESS_CONTROL"], (
                    "the wall is not clicked through"
                )
                assert found[6][1]["reasons"] == ["ACCESS_CONTROL"]
                assert box["sessions"].peek(task) is not None, "the page waits for the owner"
                await h.rpc("task.answer", task_id=task, text="Stop there.")
                await h.settle(task)
                assert lines(seen) == ["GET /login"], "nothing was sent to the login form"

    run(scenario())


# -- touching a page -------------------------------------------------------------------------


def test_typing_and_clicking_need_the_owner_each_time(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    thanks = b"<html><head><title>Thanks</title></head><body><p>Recorded as ticket 4411.</p></body>"

    async def scenario() -> None:
        form = FORM.replace(b"ACTION", b"/submit")
        pages = {"/form": html(form), "/submit": html(thanks)}
        async with site(lambda _: pages) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(
                    ("browser.open", {"url": f"{base}/form"}),
                    ("browser.find", {"label": "Comment"}),
                    ("browser.type", {"ref": "e1", "text": "works well"}),
                    ("browser.find", {"role": "button", "name": "Send"}),
                    ("browser.click", {"ref": "e2"}),
                    ("browser.read", {"question": "ticket"}),
                    mode="thinking",
                )
                assert await h.settle(task) == "WAITING_APPROVAL"
                typed = await h.decide()
                assert typed["preview"]["reasons"] == ["EFFECT_EXTERNAL"]
                assert typed["preview"]["text"] == "works well"
                assert typed["preview"]["page"] == f"{base}/form"
                assert typed["preview"]["form_sends_to"] == f"{base}/submit"
                assert await h.settle(task) == "WAITING_APPROVAL"
                assert not any(line.startswith("POST") for line in lines(seen))
                clicked = await h.decide()
                assert clicked["preview"]["element"] == "Send"
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                actions = (await h.report(task))["actions"]
                after = actions[4]["result"]
                assert after["navigated"] and after["url"] == f"{base}/submit"
                assert after["requests_sent"] == [
                    {"method": "POST", "url": f"{base}/submit", "status": 200}
                ]
                assert "ticket 4411" in str(actions[5]["result"]["passages"])
                posts = [line for line in lines(seen) if line.startswith("POST")]
                assert posts == ["POST /submit comment=works+well"]

    run(scenario())


def test_an_unanswered_submission_is_unknown_and_never_repeated(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        form = FORM.replace(b"ACTION", b"/hang")
        async with site(lambda _: {"/form": html(form)}) as (base, seen):
            box: dict[str, Any] = {}
            builder = browser(box, base, settle_ms=500)
            async with Harness(config, paths, features=[builder]) as h:
                await grant(h, work)
                task = await h.submit(
                    ("browser.open", {"url": f"{base}/form"}),
                    ("browser.find", {"role": "button"}),
                    ("browser.click", {"ref": "e1"}),
                    ("browser.click", {"ref": "e1"}),
                )
                assert await h.settle(task) == "WAITING_APPROVAL"
                await h.decide()
                assert await h.settle(task) == "WAITING_USER"
                state, receipt = receipts(h, task)[2]
                assert state == "UNKNOWN" and receipt["error_class"] == "NO_ANSWER"
                assert receipt["observation"]["unanswered"] == [f"POST {base}/hang"]
                question = h.sup.tasks.questions(task)[0]["question"]
                assert "may or may not have taken effect" in question
                action_id = h.sup.broker.actions(task)[2]["id"]
                await h.rpc("action.resolve", action_id=action_id, performed=False)
                assert await h.settle(task) in ("FAILED", "PARTIAL")
                posts = [line for line in lines(seen) if line.startswith("POST")]
                assert len(posts) == 1, "the submission is not sent a second time"

    run(scenario())


def test_an_approval_holds_only_for_the_element_and_page_it_showed(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        form = FORM.replace(b"ACTION", b"/submit")
        async with site(lambda _: {"/form": html(form), "/submit": html(TWO)}) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                steps = (
                    ("browser.open", {"url": f"{base}/form"}),
                    ("browser.find", {"role": "button"}),
                    ("browser.click", {"ref": "e1"}),
                )

                async def change(task: str, script: str) -> None:
                    session = box["sessions"].peek(task)
                    async with session.acting(None):
                        await session.page.evaluate(script)

                # The button is relabelled after the owner was shown it.
                task = await h.submit(*steps)
                assert await h.settle(task) == "WAITING_APPROVAL"
                await change(task, "document.querySelector('button').textContent = 'Delete all'")
                await h.decide()
                assert await h.settle(task) == "PARTIAL"
                assert receipts(h, task)[2][1]["error_class"] == "ELEMENT_CHANGED"
                # The element disappears.
                task = await h.submit(*steps)
                assert await h.settle(task) == "WAITING_APPROVAL"
                await change(task, "document.querySelector('button').remove()")
                await h.decide()
                assert await h.settle(task) == "PARTIAL"
                assert receipts(h, task)[2][1]["error_class"] == "ELEMENT_CHANGED"
                # The page moves on.
                task = await h.submit(*steps)
                assert await h.settle(task) == "WAITING_APPROVAL"
                await change(task, "history.pushState({}, '', '/elsewhere')")
                await h.decide()
                assert await h.settle(task) == "PARTIAL"
                assert receipts(h, task)[2][1]["error_class"] == "TARGET_CHANGED"
                assert not any(line.startswith("POST") for line in lines(seen))

    run(scenario())


# -- downloads, popups, budgets --------------------------------------------------------------


def test_downloads_are_staged_within_limits_and_never_opened(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    script = b"#!/bin/sh\ntouch /tmp/suar-download-ran\n" + b"x" * 5000
    attach = {"Content-Type": "application/octet-stream"}
    pages = {
        "/file": (
            200,
            attach | {"Content-Disposition": 'attachment; filename="../../run.sh"'},
            script,
        ),
        "/huge": (200, attach | {"Content-Disposition": "attachment"}, b"z" * 400_000),
        "/form": html(FORM.replace(b"ACTION", b"/x")),
    }

    async def scenario() -> None:
        async with site(lambda _: pages) as (base, _):
            box: dict[str, Any] = {}
            builder = browser(box, base, max_download_bytes=100_000)
            async with Harness(config, paths, features=[builder]) as h:
                await grant(h, work)
                task = await h.submit(("browser.open", {"url": f"{base}/file"}))
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                got = (await h.report(task))["actions"][0]["result"]["download"]
                assert "/" not in got["filename"] and got["filename"].endswith("run.sh")
                assert got["bytes"] == len(script)
                assert h.sup.artifacts.read(got["artifact_id"], task_id=task) == script
                row = h.sup.artifacts.describe(got["artifact_id"])
                stored = paths.artifacts / row["storage_path"]
                assert not os.access(stored, os.X_OK) and stored.name == got["sha256"]
                assert not os.access("/tmp/suar-download-ran", os.F_OK)
                task = await h.submit(("browser.open", {"url": f"{base}/huge"}))
                assert await h.settle(task) == "FAILED"
                assert (await h.report(task))["actions"][0]["error_class"] == "TOO_LARGE"
                task = await h.submit(
                    ("browser.open", {"url": f"{base}/form"}),
                    ("browser.find", {"text": "Get the file"}),
                    ("browser.click", {"ref": "e1"}),
                )
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                clicked = (await h.report(task))["actions"][2]["result"]
                assert clicked["download"]["bytes"] == len(script)

    run(scenario())


def test_popups_are_closed_and_budgets_hold(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    opener = b"<html><body><p>This page opens another one.</p><script>window.open('/two')</script>"
    pages = {"/opener": html(opener), "/two": html(TWO), "/big": html(b"<p>" + b"y" * 600_000)}

    async def scenario() -> None:
        async with site(lambda _: pages) as (base, _):
            box: dict[str, Any] = {}
            builder = browser(box, base, action_bytes=300_000, max_sessions=1)
            async with Harness(config, paths, features=[builder]) as h:
                await grant(h, work)
                task = await h.submit(("browser.open", {"url": f"{base}/opener"}))
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                result = (await h.report(task))["actions"][0]["result"]
                assert result["popups_closed"] and "another one" in str(result["passages"])
                task = await h.submit(("browser.open", {"url": f"{base}/big"}))
                assert await h.settle(task) == "FAILED"
                assert (await h.report(task))["actions"][0]["error_class"] == "TOO_LARGE"
                # One session at a time here: a second task is told to wait, not queued silently.
                held = await h.submit(
                    ("browser.open", {"url": f"{base}/two"}),
                    ("browser.open", {"url": f"{base}/hang"}),
                )
                await h.until(lambda: box["sessions"].peek(held) is not None)
                other = await h.submit(("browser.open", {"url": f"{base}/two"}))
                assert await h.settle(other) == "FAILED"
                assert (await h.report(other))["actions"][0]["error_class"] == "BROWSER_BUSY"
                await h.rpc("task.cancel", task_id=held)
                await h.settle(held)

    run(scenario())


def test_each_task_gets_its_own_cookies(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    pages = {"/set": html(TWO, **{"Set-Cookie": "sid=first-task; Path=/"}), "/two": html(TWO)}

    async def scenario() -> None:
        async with site(lambda _: pages) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                steps = (
                    ("browser.open", {"url": f"{base}/set"}),
                    ("browser.open", {"url": f"{base}/two"}),
                )
                first = await h.submit(*steps)
                assert await h.settle(first) == "SUCCEEDED"
                assert "sid=first-task" in seen[-1], "one task keeps its own session"
                await h.until(lambda: closed(box))
                second = await h.submit(("browser.open", {"url": f"{base}/two"}))
                assert await h.settle(second) == "SUCCEEDED"
                assert "cookie" not in seen[-1].lower(), "nothing carries over to another task"

    run(scenario())


# -- lifecycle -------------------------------------------------------------------------------


def test_cancelling_a_task_closes_its_browser(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/two": html(TWO)}) as (base, seen):
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(
                    ("browser.open", {"url": f"{base}/two"}),
                    ("browser.open", {"url": f"{base}/hang"}),
                )
                await h.until(lambda: any("/hang" in line for line in lines(seen)))
                root = box["sessions"].root
                assert await alive(root), "the browser is running"
                listed = await h.rpc("browser.sessions")
                assert listed["sessions"][0]["task_id"] == task
                await h.rpc("task.cancel", task_id=task)
                assert await h.settle(task) == "CANCELLED"
                await h.until(lambda: closed(box))
                assert not await alive(root)
                reasons = [
                    json.loads(row["payload_json"])["reason"]
                    for row in h.sup.tasks.events_after(task, 0, 1000)
                    if row["kind"] == "browser.closed"
                ]
                assert reasons == ["CANCELLED"]

    run(scenario())


def test_a_crashed_browser_leaves_nothing_behind_and_is_replaced(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/two": html(TWO)}) as (base, _):
            box: dict[str, Any] = {}
            killed: list[int] = []

            def crash(_: object) -> str:
                # The browser's main process is the one that names the profile directory.
                listing = subprocess.run(
                    ["/bin/ps", "-axww", "-o", "pid=,command="],
                    capture_output=True, text=True, timeout=10, check=True,
                ).stdout  # fmt: skip
                marker = f"--user-data-dir={box['sessions'].root}"
                for line in listing.splitlines():
                    if marker in line:
                        killed.append(int(line.split()[0]))
                        os.kill(killed[-1], signal.SIGKILL)
                return call("browser.read")

            replies = (
                call("browser.open", url=f"{base}/two"),
                crash,
                call("browser.open", url=f"{base}/two"),
                call("finish", summary="The second page says 77 units [E1].", evidence=[3]),
            )
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await grant(h, work)
                task = await h.submit(program=[], objective="read it", mode="thinking")
                assert await h.settle(task) == "SUCCEEDED", await explain(h, task)
                actions = (await h.report(task))["actions"]
                assert len(killed) == 1
                assert actions[1]["state"] == "FAILED"
                assert actions[1]["error_class"] in ("BROWSER_CRASHED", "NO_PAGE")
                assert actions[2]["state"] == "SUCCEEDED", "a new browser took its place"
                await h.until(lambda: closed(box))
                assert not await alive(box["sessions"].root)

    run(scenario())


def test_idle_and_owner_closed_sessions_go_away(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with site(lambda _: {"/login": html(LOGIN)}) as (base, _):
            box: dict[str, Any] = {}
            wait = (
                call("browser.open", url=f"{base}/login"),
                call("ask_user", question="Sign in needed. Continue?"),
            )
            replies = (*wait, *wait, call("finish", summary="Stopped.", evidence=[]))
            async with Harness(config, paths, *replies, features=[browser(box, base)]) as h:
                await grant(h, work)
                sessions = box["sessions"]
                first = await h.submit(program=[], objective="one")
                assert await h.settle(first) == "WAITING_USER"
                assert (await h.rpc("browser.close", task_id=first)) == {"closed": True}
                assert sessions.peek(first) is None
                second = await h.submit(program=[], objective="two")
                assert await h.settle(second) == "WAITING_USER"
                sessions.peek(second).last_used -= sessions.settings.idle_seconds + 1
                await sessions.reap()
                assert sessions.peek(second) is None and not await alive(sessions.root)
                doctor = await h.rpc("system.doctor")
                (check,) = [c for c in doctor["checks"] if c["check"] == "browser"]
                assert check["status"] == "OK", check

    run(scenario())


def test_leftovers_of_a_dead_supervisor_are_removed_at_start(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        stale = paths.staging / "browser" / "bs_old"
        (stale / "profile").mkdir(parents=True)
        # Stands in for a browser that outlived its supervisor: its command names the directory.
        orphan = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import time; time.sleep(300)", str(stale / "launch")
        )
        try:
            box: dict[str, Any] = {}
            async with Harness(config, paths, features=[browser(box, "http://127.0.0.1:9")]) as h:
                await h.until(lambda: not stale.exists())
                await asyncio.wait_for(orphan.wait(), 10)
                assert box["sessions"].summary()["killed_leftovers"] >= 1
        finally:
            with contextlib.suppress(ProcessLookupError):
                orphan.kill()
            await asyncio.wait_for(orphan.wait(), 10)

    run(scenario())


ORPHAN = """
import asyncio, pathlib, sys
from suar.browser.launch import find_chromium, processes
from suar.browser.session import Session
from suar.browser.settings import BrowserSettings

async def main() -> None:
    root = pathlib.Path(sys.argv[1])
    settings = BrowserSettings()
    session = Session("bs_orphan", "t", root / "bs_orphan", settings)
    await session.start(find_chromium(settings.browsers()), settings.browsers(), root, ())
    pids = [session._driver_pid, *await processes(str(root))]
    print(" ".join(str(pid) for pid in pids), flush=True)
    await asyncio.sleep(300)

asyncio.run(main())
"""


def test_the_browser_does_not_outlive_a_killed_supervisor(base: Path, run: Run) -> None:
    """SIGKILL gives no chance to clean up: the driver and Chromium must notice on their own."""

    async def scenario() -> None:
        env = os.environ | {"PYTHONPATH": os.pathsep.join(sys.path)}
        owner = await asyncio.create_subprocess_exec(
            sys.executable, "-c", ORPHAN, str(base / "o"), stdout=asyncio.subprocess.PIPE, env=env
        )
        assert owner.stdout is not None
        pids = [int(pid) for pid in (await owner.stdout.readline()).split()]
        assert len(pids) >= 3, "a driver, the browser and its helpers"
        owner.kill()
        await owner.wait()

        def running() -> list[int]:
            found = []
            for pid in pids:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 0)
                    found.append(pid)
            return found

        for _ in range(100):
            if not running():
                break
            await asyncio.sleep(0.1)
        left = running()
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        assert left == [], "processes outlived their supervisor"

    run(scenario())


def test_settings_are_validated_and_a_missing_browser_is_reported(
    config: Config, paths: AppPaths, run: Run, work: Path, base: Path
) -> None:
    from suar.errors import ConfigError

    wrong = config.model_copy(update={"features": {"browser": {"max_sessions": 0}}})
    with pytest.raises(ConfigError, match=r"features\.browser\.max_sessions"):
        Harness(wrong, paths, features=[plug.build])
    empty = config.model_copy(update={"features": {"browser": {"browsers_path": str(base)}}})

    async def scenario() -> None:
        async with Harness(empty, paths, features=[plug.build]) as h:
            await grant(h, work)
            task = await h.submit(("browser.open", {"url": "https://example.com/"}))
            assert await h.settle(task) == "FAILED"
            action = (await h.report(task))["actions"][0]
            assert action["error_class"] == "BROWSER_MISSING"
            assert "setup_browser.sh" in action["result"]["error"]
            doctor = await h.rpc("system.doctor")
            (check,) = [c for c in doctor["checks"] if c["check"] == "browser"]
            assert check["status"] == "PROBLEM"

    run(scenario())


def test_live_documentation_page(config: Config, paths: AppPaths, run: Run, work: Path) -> None:
    """One real page over TLS through the proxy, with the shipped egress rules."""

    async def scenario() -> None:
        async with Harness(config, paths, features=[plug.build]) as h:
            await grant(h, work)
            url = "https://playwright.dev/python/docs/intro"
            task = await h.submit(("browser.open", {"url": url, "question": "install playwright"}))
            state = await h.settle(task, 60)
            action = (await h.report(task))["actions"][0]
            if action.get("error_class") in ("DNS_FAILURE", "NETWORK_FAILURE", "TIMEOUT"):
                pytest.skip(f"no route to the public internet: {action.get('error_class')}")
            assert state == "SUCCEEDED", action
            result = action["result"]
            assert result["url"].startswith("https://playwright.dev/python/docs/")
            assert "playwright" in str(result["passages"]).lower()
            assert result["passages"][0]["id"] == "E1"

    run(scenario())
