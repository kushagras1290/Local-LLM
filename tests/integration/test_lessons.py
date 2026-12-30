"""Learning from the owner, and not repeating an action nobody asked for again."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness, call
from suar.adapters import mac_apps
from suar.errors import ToolFailure
from suar.features.lessons import is_lesson
from suar.features.whatsapp import link, parse_contacts
from suar.orchestration.engine import asks_for_action
from suar.tools.broker import may_always

type Build = Callable[..., Harness]
type Run = Callable[[Any], Any]


def test_only_statements_of_preference_are_learned() -> None:
    assert is_lesson("i have the YouTube Music app installed")
    assert is_lesson("from now on answer in one line")
    assert not is_lesson("what do I have in my folder?")
    assert not is_lesson("play in the night")


def test_a_report_is_not_read_as_a_request() -> None:
    for said in (
        "i already have it open",
        "that is open",
        "i have app installed as well",
        "what can you do for me?",
    ):
        assert not asks_for_action(said), said
    for said in ("play it again", "open the calculator", "i want you to open it"):
        assert asks_for_action(said), said


def test_a_lesson_is_shown_to_later_chats_until_it_is_forgotten(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with harness(call("finish", summary="ok", evidence=[])) as h:
            await h.grant(work)
            said = "from now on answer in one line"
            assert (await h.rpc("lesson.learn", text=said))["learned"] == said
            await h.settle(await h.submit(objective="hello", chat=True))
            assert said in h.model.seen[-1][0]["content"]
            (lesson,) = (await h.rpc("lesson.list"))["lessons"]
            await h.rpc("lesson.delete", lesson_id=lesson["lesson_id"])
            await h.settle(await h.submit(objective="hello again", chat=True))
            assert said not in h.model.seen[-1][0]["content"]

    run(scenario())


def test_the_last_action_is_not_repeated_after_a_remark(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        target = str(work / "a.txt")
        write = call("files.write", path=target, content="x", expected_sha256=None)
        async with harness(
            write,
            call("finish", summary="Written.", evidence=[1]),
            write,
            call("finish", summary="Noted.", evidence=[]),
        ) as h:
            await h.grant(work)
            first = await h.submit(objective=f"write x to {target}", chat=True)
            assert await h.settle(first) == "SUCCEEDED"
            second = await h.submit(objective="that is my file", chat=True, follows=first)
            assert await h.settle(second) == "SUCCEEDED"
            assert h.sup.broker.actions(second) == []

    run(scenario())


def test_apps_are_found_by_name_and_ambiguity_is_refused(work: Path) -> None:
    for name in ("Notes.app", "Music.app", "Sub/YouTube Music.app"):
        (work / name).mkdir(parents=True)
    apps = mac_apps.installed((work,))
    assert mac_apps.match("notes", apps) == "Notes"
    assert mac_apps.match("Music", apps) == "Music"
    assert mac_apps.match("youtube", apps) == "YouTube Music"
    for wrong in ("o", "Photoshop"):
        with pytest.raises(ToolFailure):
            mac_apps.match(wrong, apps)


def test_a_whatsapp_draft_cannot_smuggle_extra_fields() -> None:
    assert link("hi & bye&phone=1", None) == "whatsapp://send?text=hi%20%26%20bye%26phone%3D1"
    assert link("x", "+91 (98) 100-000") == "whatsapp://send?phone=9198100000&text=x"


def test_contact_numbers_are_listed_once_each() -> None:
    listing = "Sam\t+91 98000 00000\nSam\t+919800000000\nSam\t\n"
    assert parse_contacts(listing) == [{"name": "Sam", "phone": "+91 98000 00000"}]


def test_sending_and_addresses_are_never_always_allowed() -> None:
    reversible = ("EFFECT_REVERSIBLE",)
    assert may_always("whatsapp.draft", reversible)
    assert may_always("apps.open", reversible)
    assert not may_always("apps.open", ("OPENS_YOUR_BROWSER",))
    assert not may_always("whatsapp.send", ("EFFECT_EXTERNAL",))
