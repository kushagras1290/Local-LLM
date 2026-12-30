"""P8-03: schedules, misfires, restarts, clock and zone changes, and the two watches.

Time is a controlled clock throughout. Nothing here waits for a due time to arrive.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from conftest import Harness, call
from schedule_support import KOLKATA, NEW_YORK, STATUS, Clock, Open, Run, World, at
from suar.clock import from_iso, system_clock, to_iso
from suar.config import Config
from suar.errors import (
    ConfigError,
    Conflict,
    Forbidden,
    InvalidRequest,
    NotFound,
    ServiceUnavailable,
    SuarError,
)
from suar.paths import AppPaths
from suar.schedule import rules
from suar.schedule.rules import RuleError, parse_cron, parse_rule
from suar.schedule.service import REMINDER_SCOPE
from suar.schedule.watch import fingerprint, retry_after_seconds, sections


@pytest.fixture
def clock() -> Clock:
    return Clock(at("2027-03-10 00:00"))


@pytest.fixture
def world(config: Config, paths: AppPaths, clock: Clock) -> Open:
    def build(*replies: Any, **options: Any) -> World:
        return World(options.get("config", config), paths, clock, *replies)

    return build


# -- rules ---------------------------------------------------------------------------------------


def occurrences(rule: rules.Rule, zone: str, start: datetime, count: int) -> list[datetime]:
    found: list[datetime] = []
    moment = start
    for _ in range(count):
        following = rule.next_after(moment, ZoneInfo(zone))
        assert following is not None and following > moment
        found.append(following)
        moment = following
    return found


def test_cron_subset_parses_and_rejects() -> None:
    weekdays = parse_cron("*/15 9-17 * * mon-fri")
    assert weekdays.minutes == (0, 15, 30, 45) and weekdays.hours == tuple(range(9, 18))
    assert weekdays.weekdays == frozenset({1, 2, 3, 4, 5}) and weekdays.any_day
    assert parse_cron("0 0 1,15 jan,JUL 7").weekdays == frozenset({0})
    assert parse_cron("5 4 10-20/5 * *").days == frozenset({10, 15, 20})
    for bad in (
        "* * * *", "* * * * * *", "60 * * * *", "* 24 * * *", "* * 0 * *", "* * * 13 *",
        "* * * * 8", "*/0 * * * *", "5-1 * * * *", "@daily", "a b c d e", "1,,2 * * * *",
        "* * * * mon-", "0 0 L * *", "0 0 ? * *", "1/x * * * *", "-1 * * * *",
    ):  # fmt: skip
        with pytest.raises(RuleError):
            parse_cron(bad)
    with pytest.raises(RuleError, match="expr"):
        parse_rule({"kind": "cron", "expr": "61 * * * *"})
    with pytest.raises(RuleError):
        parse_rule({"kind": "interval", "seconds": 0})
    with pytest.raises(RuleError):
        parse_rule({"kind": "weekly", "time": "09:00", "days": []})
    with pytest.raises(RuleError):
        parse_rule({"kind": "daily", "time": "9am"})
    with pytest.raises(RuleError):
        parse_rule({"kind": "once", "at": "2027-03-10T09:00", "extra": 1})


def test_day_fields_follow_cron_and_local_time_follows_the_zone() -> None:
    either = parse_rule({"kind": "cron", "expr": "0 12 13 * fri"})
    found = occurrences(either, "UTC", at("2027-08-01 00:00"), 6)
    assert [(m.day, m.isoweekday()) for m in found] == [
        (6, 5), (13, 5), (20, 5), (27, 5), (3, 5), (10, 5)
    ]  # fmt: skip
    assert at("2027-08-13 12:00") in found
    daily = parse_rule({"kind": "daily", "time": "08:00"})
    assert occurrences(daily, KOLKATA, at("2027-03-10 00:00"), 2) == [
        at("2027-03-10 02:30"),
        at("2027-03-11 02:30"),
    ]
    weekly = parse_rule({"kind": "weekly", "time": "07:15", "days": ["mon", "thu"]})
    found = occurrences(weekly, "UTC", at("2027-03-10 00:00"), 3)
    assert [m.strftime("%a %H:%M") for m in found] == ["Thu 07:15", "Mon 07:15", "Thu 07:15"]
    leap = parse_rule({"kind": "cron", "expr": "0 0 29 2 *"})
    assert occurrences(leap, "UTC", at("2027-03-10 00:00"), 2) == [
        at("2028-02-29 00:00"),
        at("2032-02-29 00:00"),
    ]
    never = parse_rule({"kind": "cron", "expr": "0 0 31 2 *"})
    assert never.next_after(at("2027-03-10 00:00"), ZoneInfo("UTC")) is None


def test_a_missing_local_time_runs_once_later_by_the_gap() -> None:
    """Clocks in New York jump from 02:00 to 03:00 on 14 March 2027."""
    daily = parse_rule({"kind": "daily", "time": "02:30"})
    found = occurrences(daily, NEW_YORK, at("2027-03-12 12:00", NEW_YORK), 3)
    assert found == [
        at("2027-03-13 02:30", NEW_YORK),
        at("2027-03-14 03:30", NEW_YORK),
        at("2027-03-15 02:30", NEW_YORK),
    ]
    assert [m.astimezone(ZoneInfo(NEW_YORK)).strftime("%d %H:%M") for m in found] == [
        "13 02:30", "14 03:30", "15 02:30"
    ]  # fmt: skip
    quarter = parse_rule({"kind": "cron", "expr": "*/15 * * * *"})
    dense = occurrences(quarter, NEW_YORK, at("2027-03-14 01:40", NEW_YORK), 8)
    assert len(set(dense)) == 8 and dense == sorted(dense)
    assert [m.astimezone(ZoneInfo(NEW_YORK)).strftime("%H:%M") for m in dense] == [
        "01:45", "03:00", "03:15", "03:30", "03:45", "04:00", "04:15", "04:30"
    ]  # fmt: skip
    once = parse_rule({"kind": "once", "at": "2027-03-14T02:30:00"})
    assert once.next_after(at("2027-03-10 00:00"), ZoneInfo(NEW_YORK)) == at(
        "2027-03-14 03:30", NEW_YORK
    )


def test_a_repeated_local_time_runs_at_its_first_occurrence_only() -> None:
    """Clocks in New York fall back from 02:00 to 01:00 on 7 November 2027."""
    daily = parse_rule({"kind": "daily", "time": "01:30"})
    found = occurrences(daily, NEW_YORK, at("2027-11-06 00:00", NEW_YORK), 3)
    assert found == [
        datetime(2027, 11, 6, 5, 30, tzinfo=UTC),
        datetime(2027, 11, 7, 5, 30, tzinfo=UTC),  # the first 01:30, still on summer time
        datetime(2027, 11, 8, 6, 30, tzinfo=UTC),
    ]
    half = parse_rule({"kind": "cron", "expr": "*/30 1 * * *"})
    day = [
        m
        for m in occurrences(half, NEW_YORK, at("2027-11-07 00:00", NEW_YORK), 4)
        if m < datetime(2027, 11, 8, 4, 0, tzinfo=UTC)
    ]
    assert day == [
        datetime(2027, 11, 7, 5, 0, tzinfo=UTC),
        datetime(2027, 11, 7, 5, 30, tzinfo=UTC),
    ]


@pytest.mark.parametrize(
    ("raw", "zone"),
    [
        ({"kind": "cron", "expr": "*/20 * * * *"}, NEW_YORK),
        ({"kind": "cron", "expr": "30 2 * * *"}, NEW_YORK),
        ({"kind": "cron", "expr": "0 0 * * *"}, "America/Santiago"),
        ({"kind": "weekly", "time": "23:45", "days": ["sat", "sun"]}, "Europe/Lisbon"),
        ({"kind": "interval", "seconds": 5400, "anchor_utc": "2027-03-01T00:07:00.000000Z"}, "UTC"),
        ({"kind": "daily", "time": "00:30"}, "Australia/Lord_Howe"),
    ],
)
def test_looking_back_and_counting_agree_with_stepping_forward(
    raw: dict[str, object], zone: str
) -> None:
    rule, where = parse_rule(raw), ZoneInfo(zone)
    for start in (at("2027-03-12 00:00"), at("2027-04-03 00:00"), at("2027-11-05 13:00")):
        found = occurrences(rule, zone, start, 60)
        assert found == sorted(set(found))
        for index in (0, 7, 31, 59):
            moment = found[index]
            floor = found[0]
            assert rule.last_at_or_before(moment, where, floor) == moment
            assert rule.last_at_or_before(moment + timedelta(seconds=1), where, floor) == moment
            if index:
                before = moment - timedelta(seconds=1)
                assert rule.last_at_or_before(before, where, floor) == found[index - 1]
            assert rule.count_between(found[0], moment, where, 1000) == index
        assert rule.count_between(found[0], found[59], where, 10) == 10


def test_what_people_type_becomes_a_time_or_is_refused() -> None:
    zone = ZoneInfo(KOLKATA)
    base = at("2027-03-10 12:00", KOLKATA)
    when = rules.parse_when
    assert when("2027-03-12 09:00", base, zone) == "2027-03-12T09:00:00"
    assert when("tomorrow 09:00", base, zone) == "2027-03-11T09:00:00"
    assert when("Tomorrow at 9:05", base, zone) == "2027-03-11T09:05:00"
    assert when("09:00", base, zone) == "2027-03-11T09:00:00"
    assert when("18:30", base, zone) == "2027-03-10T18:30:00"
    assert when("today 18:30", base, zone) == "2027-03-10T18:30:00"
    assert when("in 2h", base, zone) == to_iso(base + timedelta(hours=2))
    assert from_iso(when("2027-03-12T09:00:00+05:30", base, zone)) == at("2027-03-12 03:30")
    for bad in ("soon", "25:00", "2027-02-30 09:00", "in a while", "tomorrow", ""):
        with pytest.raises(RuleError):
            when(bad, base, zone)
    assert rules.parse_duration("1h30m") == 5400 and rules.parse_duration("2 d") == 172800
    assert rules.duration_text(5400) == "1h30m"
    for bad in ("", "h", "10", "5 parsecs", "0m", "9999999d"):
        with pytest.raises(RuleError):
            rules.parse_duration(bad)
    for bad in (
        "../../etc/passwd",
        "/etc/localtime",
        "Nowhere/Land",
        "",
        "x" * 80,
        "Asia/Kol kata",
    ):
        with pytest.raises(RuleError):
            rules.zone(bad)
    assert rules.zone(rules.local_zone_name()) is not None


def test_this_macs_zone_is_read_or_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Europe/Paris")
    assert rules.local_zone_name() == "Europe/Paris"
    monkeypatch.setenv("TZ", "not a zone")
    monkeypatch.setattr(rules, "LOCALTIME", "/nonexistent/localtime")
    with pytest.raises(RuleError, match="time zone"):
        rules.local_zone_name()


# -- firing exactly once -------------------------------------------------------------------------


def test_a_reminder_is_delivered_once_without_the_model(world: Open, run: Run) -> None:
    """F13: one occurrence, a clear zone, a next-run preview, and no model to deliver it."""

    async def scenario() -> None:
        async with world() as w:
            made = await w.create(
                kind="REMINDER",
                objective="call the dentist",
                timezone=KOLKATA,
                rule={"kind": "once", "at": "2027-03-11T09:00:00"},
            )
            assert made["created"] and made["scope_id"] == REMINDER_SCOPE
            assert made["next_local"] == "2027-03-11T09:00:00+05:30"
            assert made["next_utc"] == to_iso(at("2027-03-11 03:30"))
            assert await w.tick(at("2027-03-11 03:29")) == pytest.approx(60)
            assert w.tasks() == []
            await w.tick(at("2027-03-11 03:30"))
            await w.tick()  # a second wake-up at the same moment
            await w.tick(at("2027-03-12 03:30"))
            (task,) = w.tasks()
            report = await w.h.report(task["id"])
            assert report["status"] == "SUCCEEDED" and report["objective"].startswith("Reminder:")
            result = report["actions"][0]["result"]
            assert result["text"] == "call the dentist"
            assert result["due_utc"] == to_iso(at("2027-03-11 03:30"))
            assert w.h.model.seen == [] and not w.h.model.loaded
            view = await w.view(made["schedule_id"])
            assert view["status"] == "DONE" and view["next_utc"] is None
            assert view["last_run"]["outcome"] == "COMPLETE"
            assert (await w.h.rpc("system.status"))["state"] == "DORMANT"
            assert "schedule.launched" in w.h.kinds(task["id"])

    run(scenario())


def test_one_occurrence_survives_restarts_and_repeated_wake_ups(
    world: Open, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"})
            schedule_id = made["schedule_id"]
            assert made["next_utc"] == to_iso(at("2027-03-10 09:00"))
        async with world() as w:  # restarted before the run was due
            assert (await w.view(schedule_id))["next_utc"] == to_iso(at("2027-03-10 09:00"))
            await w.tick(at("2027-03-10 09:00:01"))
            await asyncio.gather(w.scheduler.tick(), w.scheduler.tick(), w.scheduler.tick())
            assert len(w.tasks()) == 1
        async with world() as w:  # restarted after it ran
            await w.tick()
            await w.tick(at("2027-03-10 23:00"))
            assert len(w.tasks()) == 1
            await w.tick(at("2027-03-11 09:00"))
            runs = await w.runs(schedule_id)
            assert [r["occurrence_utc"] for r in runs] == [
                to_iso(at("2027-03-10 09:00")),
                to_iso(at("2027-03-11 09:00")),
            ]
            assert [r["outcome"] for r in runs] == ["COMPLETE", "COMPLETE"]
            keys = [task["client_key"] for task in w.tasks()]
            assert keys == [f"sched:{schedule_id}:{r['occurrence_utc']}" for r in runs]

    run(scenario())


@pytest.mark.parametrize("dies", ["before the task is queued", "after the task is queued"])
def test_a_crash_between_deciding_and_queueing_gives_one_task(
    world: Open, run: Run, work: Path, dies: str
) -> None:
    async def scenario() -> None:
        first = world()
        await first.h.sup.start()
        await first.h.grant(work)
        schedule_id = (await first.create(rule={"kind": "daily", "time": "09:00"}))["schedule_id"]

        def die(*_: object, **__: object) -> None:
            raise RuntimeError("power cut")

        if dies == "before the task is queued":
            first.scheduler._submit = die  # type: ignore[assignment]
        else:
            first.scheduler.store.settle = die  # type: ignore[method-assign]
        first.clock.set(at("2027-03-10 09:00:02"))
        with pytest.raises(RuntimeError):
            await first.scheduler.tick()
        claimed = first.h.sup.database.all("SELECT state,task_id FROM schedule_runs")
        assert [(row["state"], row["task_id"]) for row in claimed] == [("CLAIMED", None)]
        assert len(first.tasks()) == (0 if dies == "before the task is queued" else 1)
        first.h.crash()
        async with world() as second:
            await second.tick()
            await second.tick()
            (task,) = second.tasks()
            (ran,) = await second.runs(schedule_id)
            assert ran["task_id"] == task["id"] and ran["outcome"] == "COMPLETE"
            assert (await second.view(schedule_id))["next_utc"] == to_iso(at("2027-03-11 09:00"))

    run(scenario())


def test_a_claim_found_too_late_is_recorded_as_missed(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        first = world()
        await first.h.sup.start()
        await first.h.grant(work)
        made = await first.create(rule={"kind": "daily", "time": "09:00"}, grace_seconds=3600)

        def die(**_: object) -> None:
            raise RuntimeError("power cut")

        first.scheduler._submit = die  # type: ignore[assignment]
        first.clock.set(at("2027-03-10 09:00"))
        with pytest.raises(RuntimeError):
            await first.scheduler.tick()
        first.h.crash()
        first.clock.set(at("2027-03-10 15:00"))
        async with world() as second:
            await second.tick()
            assert second.tasks() == []
            (ran,) = await second.runs(made["schedule_id"])
            assert ran["outcome"] == "MISSED"

    run(scenario())


def test_closed_intake_holds_the_claim_until_it_opens(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"})
            w.h.sup.broker.dispatch_enabled = False
            delay = await w.tick(at("2027-03-10 09:00"))
            assert w.tasks() == [] and delay == w.scheduler.settings.max_sleep_seconds
            assert (await w.runs(made["schedule_id"]))[0]["outcome"] == "CLAIMED"
            assert (await w.h.rpc("system.status"))["features"]["schedule"]["unqueued_claims"] == 1
            other = await w.create(rule={"kind": "daily", "time": "21:00"})
            with pytest.raises(ServiceUnavailable):
                await w.h.rpc("schedule.run_now", schedule=other["schedule_id"])
            (refused,) = await w.runs(other["schedule_id"])
            assert (refused["outcome"], refused["reason"]) == ("SKIPPED", "UNAVAILABLE")
            w.h.sup.broker.dispatch_enabled = True
            await w.tick(at("2027-03-10 09:05"))
            assert len(w.tasks()) == 1
            assert [r["outcome"] for r in await w.runs(made["schedule_id"])] == ["COMPLETE"]

    run(scenario())


# -- misfires ------------------------------------------------------------------------------------


def test_ten_missed_runs_become_one_late_run(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "cron", "expr": "0 * * * *"})
            await w.tick(at("2027-03-10 01:00"))
            await w.tick(at("2027-03-10 11:20"))  # asleep through 02:00 .. 11:00
            runs = await w.runs(made["schedule_id"])
            assert [(r["origin"], r["outcome"], r["missed_before"]) for r in runs] == [
                ("DUE", "COMPLETE", 0),
                ("LATE", "COMPLETE", 9),
            ]
            assert runs[1]["occurrence_utc"] == to_iso(at("2027-03-10 11:00"))
            assert len(w.tasks()) == 2
            assert (await w.view(made["schedule_id"]))["next_utc"] == to_iso(at("2027-03-10 12:00"))

    run(scenario())


def test_a_month_asleep_does_not_cause_a_burst(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            minute = await w.create(rule={"kind": "interval", "seconds": 60})
            hourly = await w.create(rule={"kind": "cron", "expr": "*/5 * * * *"}, misfire="SKIP")
            await w.tick(at("2027-04-10 00:00:30"))
            runs = await w.runs(minute["schedule_id"])
            assert [(r["outcome"], r["missed_before"]) for r in runs] == [("COMPLETE", 1000)]
            skipped = await w.runs(hourly["schedule_id"])
            assert [(r["outcome"], r["missed_before"]) for r in skipped] == [("COMPLETE", 1000)]
            assert len(w.tasks()) == 2
            delay = await w.tick()
            assert delay is not None and 0 < delay <= 60 and len(w.tasks()) == 2

    run(scenario())


def test_grace_decides_between_running_late_and_missing(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            rule = {"kind": "daily", "time": "08:00"}
            patient = (await w.create(rule=rule, grace_seconds=3600))["schedule_id"]
            strict = (await w.create(rule=rule, misfire="SKIP"))["schedule_id"]
            await w.tick(at("2027-03-10 08:40"))  # 40 minutes late
            assert [r["outcome"] for r in await w.runs(patient)] == ["COMPLETE"]
            assert [(r["outcome"], r["reason"]) for r in await w.runs(strict)] == [
                ("MISSED", "MISSED")
            ]
            await w.tick(at("2027-03-11 13:00"))  # five hours late
            assert [r["outcome"] for r in await w.runs(patient)] == ["COMPLETE", "MISSED"]
            await w.tick(at("2027-03-12 08:01"))  # on time
            assert [r["outcome"] for r in await w.runs(strict)] == ["MISSED", "MISSED", "COMPLETE"]
            assert [r["outcome"] for r in await w.runs(patient)] == [
                "COMPLETE",
                "MISSED",
                "COMPLETE",
            ]
            assert len(w.tasks()) == 3
            assert "schedule.skipped" in [
                row["kind"] for row in w.h.sup.tasks.events_after(None, 0, 1000)
            ]

    run(scenario())


def test_a_missed_one_time_schedule_is_finished_not_left_waiting(world: Open, run: Run) -> None:
    async def scenario() -> None:
        async with world() as w:
            made = await w.create(
                kind="REMINDER",
                objective="stand-up",
                rule={"kind": "once", "at": "2027-03-10T09:00:00"},
                grace_seconds=600,
            )
            await w.tick(at("2027-03-10 12:00"))
            view = await w.view(made["schedule_id"])
            assert view["status"] == "DONE" and "missed" in view["reason"]
            assert view["last_run"]["outcome"] == "MISSED" and w.tasks() == []

    run(scenario())


# -- daylight saving, clock and zone changes -----------------------------------------------------


def test_daylight_saving_forward_and_back_fire_once_a_day(
    world: Open, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            moment = at("2027-03-12 12:00", NEW_YORK)
            w.clock.set(moment)
            spring = await w.create(timezone=NEW_YORK, rule={"kind": "daily", "time": "02:30"})
            while moment < at("2027-03-15 12:00", NEW_YORK):
                await w.tick(moment)
                moment += timedelta(minutes=30)
            runs = await w.runs(spring["schedule_id"])
            assert [r["occurrence_local"] for r in runs] == [
                "2027-03-13T02:30:00-05:00",
                "2027-03-14T03:30:00-04:00",
                "2027-03-15T02:30:00-04:00",
            ]
            assert all(r["outcome"] == "COMPLETE" and r["origin"] == "DUE" for r in runs)
            await w.h.rpc("schedule.delete", schedule=spring["schedule_id"])
            moment = at("2027-11-06 00:00", NEW_YORK)
            w.clock.set(moment)
            autumn = await w.create(timezone=NEW_YORK, rule={"kind": "daily", "time": "01:30"})
            while moment < datetime(2027, 11, 8, 12, 0, tzinfo=UTC):
                await w.tick(moment)
                moment += timedelta(minutes=30)
            runs = await w.runs(autumn["schedule_id"])
            assert [r["occurrence_local"] for r in runs] == [
                "2027-11-06T01:30:00-04:00",
                "2027-11-07T01:30:00-04:00",
                "2027-11-08T01:30:00-05:00",
            ]
            assert len(w.tasks()) == 6

    run(scenario())


def test_a_clock_set_back_neither_fires_twice_nor_stalls(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            daily = (await w.create(rule={"kind": "daily", "time": "09:00"}))["schedule_id"]
            hourly = (await w.create(rule={"kind": "interval", "seconds": 3600}))["schedule_id"]
            moment = at("2027-03-10 00:30")
            while moment <= at("2027-03-10 10:30"):
                await w.tick(moment)
                moment += timedelta(minutes=30)
            assert len(await w.runs(daily)) == 1 and len(await w.runs(hourly)) == 10
            await w.tick(at("2027-03-10 06:00:10"))  # the clock is set back 4.5 hours
            assert (await w.view(daily))["next_utc"] == to_iso(at("2027-03-10 09:00"))
            again = from_iso((await w.view(hourly))["next_utc"])
            assert again == at("2027-03-10 07:00:10")  # a new grid, not five hours of waiting
            moment = at("2027-03-10 06:30")
            while moment <= at("2027-03-10 10:30"):
                await w.tick(moment)
                moment += timedelta(minutes=30)
            assert [r["occurrence_utc"] for r in await w.runs(daily)] == [
                to_iso(at("2027-03-10 09:00"))
            ]
            assert (await w.view(daily))["next_utc"] == to_iso(at("2027-03-11 09:00"))
            assert len(await w.runs(hourly)) == 14
            keys = [task["client_key"] for task in w.tasks()]
            assert len(keys) == len(set(keys)) == 15
            events = [row["kind"] for row in w.h.sup.tasks.events_after(None, 0, 2000)]
            assert events.count("schedule.clock_changed") == 1

    run(scenario())


def test_a_small_step_back_between_saved_times_is_still_noticed(
    world: Open, run: Run, work: Path
) -> None:
    """The time is saved only now and then; what the job saw last decides while it runs."""

    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "interval", "seconds": 3600})
            await w.tick(at("2027-03-10 01:00"))
            assert len(w.tasks()) == 1
            seen = at("2027-03-10 01:10")  # the sleeping job looks at the clock, saving nothing
            w.clock.set(seen)
            due = at("2027-03-10 02:00")
            assert not w.scheduler.needs_tick(seen, due)
            w.scheduler._checkpoint(seen)
            saved = w.h.sup.database.get_meta("schedule.checked_utc")
            assert saved == to_iso(at("2027-03-10 01:00"))
            back = at("2027-03-10 01:04")  # six minutes back, yet later than the saved time
            w.clock.set(back)
            assert w.scheduler.needs_tick(back, due)
            await w.scheduler.tick()
            events = [row["kind"] for row in w.h.sup.tasks.events_after(None, 0, 1000)]
            assert events.count("schedule.clock_changed") == 1
            # Under an hour to wait, so the grid stays; nothing ran twice and nothing is stuck.
            assert (await w.view(made["schedule_id"]))["next_utc"] == to_iso(due)
            await w.tick(due)
            assert len(w.tasks()) == 2

    run(scenario())


def test_a_clock_set_back_while_stopped_is_noticed_at_start(
    world: Open, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "interval", "seconds": 600})
            await w.tick(at("2027-06-01 00:00"))
            assert len(w.tasks()) == 1
        w.clock.set(at("2027-03-10 00:00"))  # set back by months while nothing was running
        async with world() as w:
            await w.tick()
            assert from_iso((await w.view(made["schedule_id"]))["next_utc"]) == at(
                "2027-03-10 00:10"
            )
            await w.tick(at("2027-03-10 00:10"))
            assert len(w.tasks()) == 2

    run(scenario())


def test_a_clock_set_forward_runs_once(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"}, grace_seconds=86400)
            await w.tick(at("2027-03-13 10:00"))  # three days forward in one step
            (ran,) = await w.runs(made["schedule_id"])
            assert ran["occurrence_utc"] == to_iso(at("2027-03-13 09:00"))
            assert (ran["origin"], ran["missed_before"]) == ("LATE", 3)
            assert len(w.tasks()) == 1

    run(scenario())


def test_changing_the_macs_zone_moves_nothing(
    world: Open, run: Run, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F13: a schedule keeps the zone it was made in."""

    async def scenario() -> None:
        monkeypatch.setattr(rules, "local_zone_name", lambda: KOLKATA)
        async with world() as w:
            await w.h.grant(work)
            made = await w.h.rpc(
                "schedule.create",
                objective="morning check",
                scope_id="s",
                program=STATUS,
                rule={"kind": "daily", "time": "09:00"},
            )
            assert made["timezone"] == KOLKATA
            assert made["next_utc"] == to_iso(at("2027-03-10 03:30"))
            await w.tick(at("2027-03-10 03:30"))
            monkeypatch.setattr(rules, "local_zone_name", lambda: NEW_YORK)  # the owner travels
            assert (await w.view(made["schedule_id"]))["next_utc"] == to_iso(at("2027-03-11 03:30"))
            moment = at("2027-03-10 04:00")
            while moment <= at("2027-03-11 04:00"):
                await w.tick(moment)
                moment += timedelta(hours=1)
            runs = await w.runs(made["schedule_id"])
            assert [r["occurrence_local"] for r in runs] == [
                "2027-03-10T09:00:00+05:30",
                "2027-03-11T09:00:00+05:30",
            ]

    run(scenario())


# -- owner controls ------------------------------------------------------------------------------


def test_paused_and_deleted_schedules_do_not_run(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            rule = {"kind": "interval", "seconds": 3600}
            paused = (await w.create(rule=rule, name="hourly"))["schedule_id"]
            deleted = (await w.create(rule=rule))["schedule_id"]
            assert (await w.h.rpc("schedule.pause", schedule="hourly"))["status"] == "PAUSED"
            assert (await w.h.rpc("schedule.delete", schedule=deleted))["status"] == "DELETED"
            assert await w.tick(at("2027-03-10 05:30")) is None
            assert w.tasks() == []
            listed = (await w.h.rpc("schedule.list"))["schedules"]
            assert [(s["schedule_id"], s["status"], s["next_utc"]) for s in listed] == [
                (paused, "PAUSED", None)
            ]
            everything = (await w.h.rpc("schedule.list", include_deleted=True))["schedules"]
            assert {s["status"] for s in everything} == {"PAUSED", "DELETED"}
            resumed = await w.h.rpc("schedule.resume", schedule=paused)
            assert resumed["status"] == "ACTIVE"
            assert resumed["next_utc"] == to_iso(at("2027-03-10 06:00"))  # not a catch-up run
            await w.tick(at("2027-03-10 06:00"))
            assert len(w.tasks()) == 1 and (await w.runs(deleted)) == []
            for method in ("schedule.resume", "schedule.pause", "schedule.run_now"):
                with pytest.raises(Conflict):
                    await w.h.rpc(method, schedule=deleted)
            assert (await w.h.rpc("schedule.delete", schedule=deleted))["status"] == "DELETED"

    run(scenario())


def test_deleting_between_the_claim_and_the_queue_runs_nothing(
    world: Open, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"})
            w.h.sup.broker.dispatch_enabled = False
            await w.tick(at("2027-03-10 09:00"))
            await w.h.rpc("schedule.delete", schedule=made["schedule_id"])
            w.h.sup.broker.dispatch_enabled = True
            await w.tick(at("2027-03-10 09:01"))
            assert w.tasks() == []
            (ran,) = await w.runs(made["schedule_id"])
            assert (ran["outcome"], ran["reason"]) == ("SKIPPED", "DELETED")

    run(scenario())


def test_run_now_adds_one_run_and_leaves_the_plan_alone(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"})
            started = await w.h.rpc("schedule.run_now", schedule=made["schedule_id"])
            assert started["origin"] == "MANUAL" and started["task_id"]
            assert await w.h.settle(started["task_id"]) == "SUCCEEDED"
            view = await w.view(made["schedule_id"])
            assert view["next_utc"] == to_iso(at("2027-03-10 09:00"))
            assert view["upcoming"][:2] == [
                "2027-03-10T09:00:00+00:00",
                "2027-03-11T09:00:00+00:00",
            ]
            assert view["last_run"]["outcome"] == "COMPLETE"
            await w.tick(at("2027-03-10 09:00"))
            assert [r["origin"] for r in await w.runs(made["schedule_id"])] == ["MANUAL", "DUE"]

    run(scenario())


def test_an_open_run_holds_back_the_next_one(world: Open, run: Run, work: Path) -> None:
    """One active occurrence per schedule, and an approval waits for the owner as always."""

    async def scenario() -> None:
        target = work / "log.txt"
        async with world() as w:
            await w.h.grant(work, effects=["READ"])
            step = {"tool": "files.write", "args": {"path": str(target), "content": "x"}}
            made = await w.create(rule={"kind": "interval", "seconds": 600}, program=[step])
            w.clock.set(at("2027-03-10 00:10"))
            await w.scheduler.tick()
            (task,) = w.tasks()
            assert await w.h.settle(task["id"]) == "WAITING_APPROVAL" and not target.exists()
            w.clock.set(at("2027-03-10 00:20"))
            await w.scheduler.tick()
            with pytest.raises(Conflict, match="still open"):
                await w.h.rpc("schedule.run_now", schedule=made["schedule_id"])
            runs = await w.runs(made["schedule_id"])
            assert [(r["outcome"], r["reason"]) for r in runs] == [
                ("LAUNCHED", None),
                ("SKIPPED", "OVERLAP"),
            ]
            assert runs[1]["detail"] == {"open_task": task["id"]}
            item = await w.h.decide("ALLOW")
            assert item["preview"]["reasons"] == ["EFFECT_REVERSIBLE"]
            assert await w.h.settle(task["id"]) == "SUCCEEDED" and target.read_text() == "x"
            await w.tick(at("2027-03-10 00:30"))
            assert len(w.tasks()) == 2

    run(scenario())


def test_requests_are_validated_before_anything_is_stored(
    world: Open, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            daily = {"kind": "daily", "time": "09:00"}
            bad: list[dict[str, object]] = [
                {"rule": {"kind": "once", "at": "2027-03-09T09:00:00"}},
                {"rule": {"kind": "interval", "seconds": 5}},
                {"rule": {"kind": "cron", "expr": "0 0 31 2 *"}},
                {"rule": daily, "timezone": "Mars/Olympus"},
                {"rule": daily, "scope_id": "nobody"},
                {"rule": daily, "objective": "use token ghp_abcdefghijklmnopqrstuvwxyz0123"},
                {"rule": daily, "program": [{"tool": "no.such", "args": {}}]},
                {"rule": daily, "watch": "/tmp"},
                {"rule": daily, "kind": "REMINDER", "objective": "x" * 501},
                {"rule": daily, "kind": "REMINDER", "objective": "x", "program": STATUS},
                {"rule": daily, "kind": "FILE_WATCH", "watch": str(work)},
                {"rule": daily, "kind": "PAGE_WATCH", "watch": "https://example.org/"},
            ]
            for request in bad:
                with pytest.raises((InvalidRequest, Forbidden, NotFound)):
                    await w.create(**request)
            assert (await w.h.rpc("schedule.list", include_deleted=True))["schedules"] == []
            first = await w.create(rule=daily, key="request-0001")
            again = await w.create(rule=daily, key="request-0001")
            assert again["schedule_id"] == first["schedule_id"] and not again["created"]
            with pytest.raises(Conflict):
                await w.create(rule={"kind": "daily", "time": "10:00"}, key="request-0001")
            shown = await w.h.rpc("schedule.preview", rule=daily, timezone=KOLKATA, count=2)
            assert [o["local"] for o in shown["occurrences"]] == [
                "2027-03-10T09:00:00+05:30",
                "2027-03-11T09:00:00+05:30",
            ]

    run(scenario())


def test_wrong_settings_stop_the_supervisor_at_startup(config: Config, paths: AppPaths) -> None:
    wrong = config.model_copy(update={"features": {"schedule": {"max_sleep_seconds": 0}}})
    with pytest.raises(ConfigError, match=r"features\.schedule\.max_sleep_seconds"):
        Harness(wrong, paths)
    unknown = config.model_copy(update={"features": {"schedule": {"poll_every": 1}}})
    with pytest.raises(ConfigError, match=r"features\.schedule\.poll_every"):
        Harness(unknown, paths)


def test_a_schedule_with_unreadable_data_stops_alone(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            broken = (await w.create(rule={"kind": "daily", "time": "09:00"}))["schedule_id"]
            sound = (await w.create(rule={"kind": "daily", "time": "09:00"}))["schedule_id"]
            w.h.sup.database.connection.execute(
                'UPDATE schedules SET recurrence_json=\'{"kind":"lunar"}\' WHERE id=?', (broken,)
            )
            await w.tick(at("2027-03-10 09:00"))
            assert [r["outcome"] for r in await w.runs(sound)] == ["COMPLETE"]
            view = await w.view(broken)
            assert view["status"] == "STOPPED" and "could not be evaluated" in view["reason"]

    run(scenario())


# -- dormancy ------------------------------------------------------------------------------------


def test_the_job_sleeps_until_something_is_due(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with world() as w:
            await w.h.grant(work)
            await asyncio.sleep(0.3)
            assert w.scheduler.ticks == 1 and w.scheduler.alive  # one look at start, then asleep
            assert await w.scheduler.tick() is None  # nothing scheduled: no timer at all
            before = w.scheduler.ticks
            await w.create(rule={"kind": "daily", "time": "09:00"})
            await w.h.until(lambda: w.scheduler.ticks > before)  # a change wakes it at once
            await asyncio.sleep(0.3)
            assert w.scheduler.ticks == before + 1
            assert await w.scheduler.tick() == pytest.approx(9 * 3600)
            due = at("2027-03-10 09:00")
            assert not w.scheduler.needs_tick(at("2027-03-10 08:59"), due)
            assert w.scheduler.needs_tick(due, due)  # woke after sleeping past it
            assert w.scheduler.needs_tick(at("2027-03-09 23:00"), due)  # the clock went back
            assert not w.scheduler.needs_tick(at("2027-03-10 08:00"), None)
            status = await w.h.rpc("system.status")
            assert status["state"] == "DORMANT" and status["workers"] == {"inference": False}
            assert status["features"]["schedule"]["next_utc"] == to_iso(due)
            doctor = await w.h.rpc("system.doctor")
            checks = {c["check"]: c["status"] for c in doctor["checks"]}
            assert checks["schedule job"] == "OK" and checks["schedule zone"] == "OK"

    run(scenario())


def test_a_job_that_wakes_late_acts_on_the_clock_not_on_its_timer(
    world: Open, run: Run, work: Path, config: Config
) -> None:
    """The real background loop: the Mac "slept" past the due time, and nobody calls tick."""

    async def scenario() -> None:
        quick = config.model_copy(update={"features": {"schedule": {"max_sleep_seconds": 1}}})
        async with world(config=quick) as w:
            await w.h.grant(work)
            made = await w.create(rule={"kind": "daily", "time": "09:00"}, grace_seconds=7200)
            await asyncio.sleep(0.2)
            ticks = w.scheduler.ticks
            w.clock.set(at("2027-03-10 09:40"))  # the wall clock jumped while the timer slept
            await w.h.until(lambda: len(w.tasks()) == 1)
            await w.h.settle(w.tasks()[0]["id"])
            (ran,) = await w.runs(made["schedule_id"])
            assert (ran["origin"], ran["outcome"]) == ("LATE", "COMPLETE")
            assert w.scheduler.ticks == ticks + 1

    run(scenario())


# -- the documented examples ---------------------------------------------------------------------


def test_a_daily_briefing_runs_each_morning_in_its_scope(world: Open, run: Run, work: Path) -> None:
    """F01 with what exists today: local notes and system status. There is no calendar or mail
    connector, so the briefing has none to read and says nothing about them."""

    async def scenario() -> None:
        (work / "today.md").write_text("- send the invoice\n- book the venue\n")
        replies = (
            call("files.read", path=str(work / "today.md")),
            call("finish", summary="Two tasks today: the invoice and the venue.", evidence=[1]),
        )
        async with world(*replies) as w:
            await w.h.grant(work, scope_id="briefing", effects=["READ"])
            made = await w.create(
                program=[],
                name="briefing",
                objective="Morning briefing: read today.md and list what I planned for today.",
                scope_id="briefing",
                mode="thinking",
                timezone=KOLKATA,
                rule={
                    "kind": "weekly",
                    "time": "08:00",
                    "days": ["mon", "tue", "wed", "thu", "fri"],
                },
                grace_seconds=4 * 3600,
            )
            assert made["next_local"] == "2027-03-10T08:00:00+05:30"
            await w.tick(at("2027-03-10 09:10", KOLKATA))  # the lid opened at 09:10
            await w.tick(at("2027-03-13 12:00", KOLKATA))  # Saturday: Thursday and Friday missed
            runs = await w.runs("briefing")
            assert [(r["outcome"], r["origin"], r["missed_before"]) for r in runs] == [
                ("COMPLETE", "LATE", 0),
                ("MISSED", "LATE", 1),
            ]
            (task,) = w.tasks()
            report = await w.h.report(task["id"])
            assert report["mode"] == "thinking" and "invoice" in report["summary"]
            assert [a["tool"] for a in report["actions"]] == ["files.read"]
            assert (await w.view("briefing"))["next_local"] == "2027-03-15T08:00:00+05:30"

    run(scenario())


# -- file watch ----------------------------------------------------------------------------------


def test_a_file_change_in_the_scope_starts_one_task(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        inbox = work / "inbox"
        inbox.mkdir()
        (inbox / "a.txt").write_text("one")
        async with world() as w:
            await w.h.grant(work)
            made = await w.create(
                kind="FILE_WATCH",
                watch=str(inbox),
                objective="list the inbox",
                scope_id="s",
                program=[{"tool": "files.list", "args": {"path": str(inbox)}}],
                rule={"kind": "interval", "seconds": 60},
            )
            schedule_id = made["schedule_id"]
            assert made["watch"]["target"] == str(inbox.resolve())
            for minute in range(1, 4):
                await w.tick(at(f"2027-03-10 00:0{minute}"))
            assert w.tasks() == []
            (inbox / "b.txt").write_text("two")
            (inbox / "a.txt").write_text("one, edited")
            await w.tick(at("2027-03-10 00:04"))
            await w.tick(at("2027-03-10 00:05"))
            (task,) = w.tasks()
            (ran,) = await w.runs(schedule_id)
            assert ran["origin"] == "CHANGE" and ran["outcome"] == "COMPLETE"
            assert ran["detail"] == {"changed": ["a.txt", "b.txt"], "changed_count": 2}
            report = await w.h.report(task["id"])
            assert report["objective"] == "list the inbox"
            (inbox / "b.txt").unlink()
            await w.tick(at("2027-03-10 08:00"))  # asleep for hours: still one check, one task
            assert len(w.tasks()) == 2
            assert (await w.runs(schedule_id))[1]["detail"]["changed"] == ["b.txt"]
            assert (await w.view(schedule_id))["watch"]["failures"] == 0

    run(scenario())


def test_file_watch_reads_metadata_only_and_is_bounded(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.txt").write_text("x")
    (tmp_path / "secret").write_text("content is never opened")
    (tmp_path / "secret").chmod(0o000)
    (tmp_path / "link").symlink_to("/etc")
    found = fingerprint(tmp_path, 100)
    assert sorted(found) == ["link", "secret", "sub/", "sub/deep.txt"]
    assert found["link"].startswith("l:") and found["sub/"] == "d"
    from suar.schedule.watch import WatchFailure

    with pytest.raises(WatchFailure, match="more than 3"):
        fingerprint(tmp_path, 3)
    with pytest.raises(WatchFailure):
        fingerprint(tmp_path / "missing", 10)


# -- page watch ----------------------------------------------------------------------------------


def page(*lines: str) -> bytes:
    body = "".join(f"<p>{line}</p>" for line in lines)
    return f"<html><head><title>Releases</title></head><body>{body}</body></html>".encode()


@contextlib.asynccontextmanager
async def site(state: dict[str, Any]) -> AsyncIterator[str]:
    """One page whose answer the test changes between checks. Honours If-None-Match."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            state["requests"].append(head.lower())
            status, body = state.get("status", 200), state["body"]
            headers = {"Content-Type": "text/html", **state.get("headers", {})}
            tag = headers.get("ETag")
            if status == 200 and tag and f"if-none-match: {tag}" in head.lower():
                status, body = 304, b""
            if status >= 400:
                body = b"no"
            lines = [f"HTTP/1.1 {status} X", *(f"{k}: {v}" for k, v in headers.items())]
            lines += [f"Content-Length: {len(body)}", "Connection: close", "", ""]
            writer.write("\r\n".join(lines).encode() + body)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/releases"
    finally:
        server.close()


async def online(w: World, work: Path) -> None:
    network = {"enabled": True, "allow_private": True, "hosts": ["127.0.0.1"]}
    await w.h.grant(work, network=network)


def test_a_page_watch_reports_real_changes_once(world: Open, run: Run, work: Path) -> None:
    """F15: change, revert, a clock on the page, a transient error and a rate limit."""

    async def scenario() -> None:
        first = page("Version 1.0 is out.", "Page generated at 10:42:07")
        state: dict[str, Any] = {"requests": [], "body": first, "headers": {"ETag": '"v1"'}}
        async with site(state) as url, world() as w:
            await online(w, work)
            made = await w.create(
                kind="PAGE_WATCH",
                watch=url,
                scope_id="s",
                objective="tell me when the release page changes",
                rule={"kind": "interval", "seconds": 900},
            )
            schedule_id = made["schedule_id"]
            moment = at("2027-03-10 00:00")

            async def check() -> dict[str, Any]:
                nonlocal moment
                moment += timedelta(seconds=900)
                before = len(w.tasks())
                await w.tick(moment)
                tasks = w.tasks()
                if len(tasks) == before:
                    return {"ran": False}
                report = await w.h.report(tasks[-1]["id"])
                action = report["actions"][0]
                return {**action["result"], "ran": True, "task": report["status"]}

            one = await check()
            assert one["task"] == "SUCCEEDED" and one["first_check"] and not one["changed"]
            assert "if-none-match" not in state["requests"][0]

            two = await check()  # the site says: not modified
            assert not two["changed"] and two["confirmed_current"]
            assert 'if-none-match: "v1"' in state["requests"][1]

            state["body"] = page("Version 1.0 is out.", "Page generated at 11:05:33")
            state["headers"] = {"ETag": '"v1b"'}
            assert not (await check())["changed"]  # only the clock on the page moved

            state["body"] = page("Version 1.0 is out.", "Version 1.1 fixes the installer.")
            state["headers"] = {"ETag": '"v2"'}
            changed = await check()
            assert changed["changed"] and changed["added"] == 1 and changed["removed"] == 1
            assert changed["excerpts"] == ["Version 1.1 fixes the installer."]
            assert "Version 1.1 fixes the installer." in changed["text"]
            assert not (await check())["changed"]  # the same content is not announced twice

            state["status"] = 500
            failed = await check()
            assert failed["task"] == "FAILED" and failed["reason"] == "HTTP_ERROR"
            watch = (await w.view(schedule_id))["watch"]
            assert watch["failures"] == 1 and watch["last_error"] == "HTTP_ERROR"
            assert watch["waiting_until_utc"] is None  # one failure: try again at the next check

            state["status"] = 200
            state["body"] = first
            state["headers"] = {"ETag": '"v1"'}
            reverted = await check()  # the page went back: that is a change from the baseline
            assert reverted["changed"] and reverted["excerpts"] == ["Page generated at 10:42:07"]
            assert (await w.view(schedule_id))["watch"]["failures"] == 0

            state["status"] = 429
            state["headers"] = {"Retry-After": "3600"}
            limited = await check()
            assert limited["task"] == "FAILED" and limited["reason"] == "RATE_LIMITED"
            waiting = (await w.view(schedule_id))["watch"]["waiting_until_utc"]
            assert from_iso(waiting) == moment + timedelta(seconds=3600)
            asked = len(state["requests"])
            for _ in range(3):
                assert not (await check())["ran"]  # 15, 30 and 45 minutes later: not asked
            assert len(state["requests"]) == asked
            with pytest.raises(InvalidRequest, match="waiting until"):
                await force(w, schedule_id)
            assert len(state["requests"]) == asked

            state["status"] = 200
            state["headers"] = {"ETag": '"v1"'}
            moment += timedelta(seconds=900)
            again = await check()
            assert again["ran"] and again["task"] == "SUCCEEDED" and not again["changed"]

            history = await w.runs(schedule_id)
            flags = [
                r["detail"]["changed"] for r in history if r["detail"] and "changed" in r["detail"]
            ]
            assert flags == [False, False, False, True, False, True, False]
            events = [row["kind"] for row in w.h.sup.tasks.events_after(None, 0, 5000)]
            assert events.count("schedule.page_changed") == 2
            assert w.h.model.seen == []

    async def force(w: World, schedule_id: str) -> None:
        started = await w.h.rpc("schedule.run_now", schedule=schedule_id)
        await w.h.settle(started["task_id"])
        report = await w.h.report(started["task_id"])
        raise InvalidRequest(str(report["actions"][0]["result"]["error"]))

    run(scenario())


def test_page_comparison_ignores_clocks_and_honours_retry_after() -> None:
    first = sections("Version 1.0\nUpdated 10:42:07\nPosted 3 minutes ago\n\n2027-03-10T10:42:07Z")
    second = sections(
        "Version 1.0\nUpdated 11:05 PM\nPosted 2 hours ago\n\n2027-03-11 08:00:00+05:30"
    )
    assert [digest for digest, _ in first] == [digest for digest, _ in second]
    assert sections("Version 1.0")[0][0] != sections("Version 1.1")[0][0]
    now = at("2027-03-10 00:00")
    assert retry_after_seconds("120", now, 86400) == 120
    assert retry_after_seconds("5", now, 86400) == 60
    assert retry_after_seconds("999999999", now, 86400) == 86400
    assert retry_after_seconds("Wed, 10 Mar 2027 01:00:00 GMT", now, 86400) == 3600
    assert retry_after_seconds("soon", now, 86400) is None
    assert retry_after_seconds(None, now, 86400) is None


def test_repeated_failures_back_off(world: Open, run: Run, work: Path) -> None:
    async def scenario() -> None:
        state: dict[str, Any] = {"requests": [], "body": page("x"), "status": 503}
        async with site(state) as url, world() as w:
            await online(w, work)
            made = await w.create(
                kind="PAGE_WATCH",
                watch=url,
                scope_id="s",
                objective="watch",
                rule={"kind": "interval", "seconds": 900},
            )
            moment = at("2027-03-10 00:00")
            asked_at: list[int] = []
            for step in range(1, 17):
                moment += timedelta(seconds=900)
                before = len(state["requests"])
                await w.tick(moment)
                if len(state["requests"]) > before:
                    asked_at.append(step)
            assert asked_at == [1, 2, 4, 8, 16]  # after the first, each failure doubles the wait
            assert (await w.view(made["schedule_id"]))["watch"]["failures"] == 5

    run(scenario())


# -- the command line ----------------------------------------------------------------------------


def test_the_owner_manages_schedules_from_the_command_line(
    config: Config, paths: AppPaths, run: Run, work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from suar.cli import build_parser

    async def scenario() -> None:
        w = World(config, paths, Clock(system_clock()))

        async def suar(*argv: str) -> str:
            options = build_parser().parse_args(list(argv))
            capsys.readouterr()
            assert await asyncio.to_thread(options.handler, options, paths) == 0
            return capsys.readouterr().out

        async with w:
            await w.h.grant(work)
            out = await suar(
                "schedule", "add", "system status", "--scope", "s", "--daily", "08:00",
                "--days", "mon,fri", "--tz", KOLKATA, "--name", "check", "--grace", "2h",
            )  # fmt: skip
            assert "every mon, fri at 08:00, Asia/Kolkata" in out and "Next run: 20" in out
            assert "+05:30" in await suar("remind", "stretch", "--in", "45m", "--tz", KOLKATA)
            listed = await suar("schedule", "list")
            assert "ACTIVE" in listed and "never ran" in listed and "check" in listed
            assert "Reminder" not in listed and "stretch" in listed
            assert "Started task t-" in await suar("schedule", "run", "check")
            await w.h.until(lambda: all(t["state"] == "SUCCEEDED" for t in w.tasks()))
            assert "COMPLETE" in await suar("schedule", "history", "check")
            assert "COMPLETE" in await suar("schedule", "list")
            assert "is PAUSED" in await suar("schedule", "pause", "check")
            assert "is ACTIVE" in await suar("schedule", "resume", "check")
            assert '"grace_seconds": 7200' in await suar("schedule", "show", "check")
            assert "is DELETED" in await suar("schedule", "delete", "check")
            assert "check" not in await suar("schedule", "list")
            assert "DELETED" in await suar("schedule", "list", "--all")
            for wrong in (
                ("schedule", "add", "x", "--scope", "s", "--every", "5s"),
                ("schedule", "add", "x", "--scope", "s", "--at", "yesterday"),
                ("schedule", "add", "x", "--watch-page", "https://a.example/", "--daily", "08:00"),
                ("remind", "x", "--at", "2020-01-01 09:00"),
            ):  # fmt: skip
                with pytest.raises(SuarError):
                    await suar(*wrong)

    run(scenario())
