"""When a schedule is due (B35). Pure functions of a rule, an IANA zone and an instant.

Daylight saving policy, the same for every calendar rule and for a one-time local time:
- a local time that does not exist that day (clocks jump forward) runs later by the length of
  the jump, so 02:30 becomes 03:30;
- a local time that happens twice (clocks fall back) runs at its first occurrence only.
An interval counts elapsed time and is not affected by either.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from suar.clock import from_iso, to_iso
from suar.errors import InvalidRequest

# A leap day is the rarest date a rule can name: at most eight years apart.
MAX_SEARCH_DAYS: Final = 366 * 9
MAX_INTERVAL_SECONDS: Final = 366 * 24 * 3600
MAX_CRON_CHARS: Final = 100
DAY: Final = timedelta(days=1)
WEEKDAYS: Final = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
MONTHS: Final = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
LOCALTIME: Final = "/etc/localtime"
UNITS: Final = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}

Weekday = Literal["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
ClockTime = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]

_ZONE = re.compile(r"^[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}$")
_DURATION = re.compile(r"(\d{1,9})([smhdw])")
_FRACTION = re.compile(r"\.\d+")
_WALL = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2})?$")
_CLOCK = re.compile(r"^(?:(today|tomorrow)\s+)?(?:at\s+)?(\d{1,2}):(\d{2})$")


class RuleError(InvalidRequest):
    """A rule, time or zone that cannot be scheduled."""


# -- zones ---------------------------------------------------------------------------------------


def zone(name: str) -> ZoneInfo:
    if len(name) > 64 or not _ZONE.match(name):
        raise RuleError(f"not a time zone name: {name[:64]!r}; use one such as Asia/Kolkata")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise RuleError(f"unknown time zone {name!r}; use one such as Asia/Kolkata") from error


def local_zone_name() -> str:
    """This Mac's zone. macOS keeps /etc/localtime as a link into the zone database."""
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    try:
        candidates.append(os.readlink(LOCALTIME).partition("zoneinfo/")[2])
    except OSError:
        candidates.append("")
    for name in candidates:
        if name and _ZONE.match(name):
            try:
                zone(name)
            except RuleError:
                continue
            return name
    raise RuleError("cannot tell this Mac's time zone; name one, such as Asia/Kolkata")


def local_text(moment: datetime, where: ZoneInfo) -> str:
    return moment.astimezone(where).isoformat(timespec="seconds")


# -- calendar fields -----------------------------------------------------------------------------


def _number(text: str, low: int, high: int, names: tuple[str, ...], first: int) -> int:
    lowered = text.lower()
    if lowered in names:
        return names.index(lowered) + first
    if not text.isdigit() or len(text) > 2:
        raise RuleError(f"{text!r} is not a number between {low} and {high}")
    return int(text)


def _field(text: str, low: int, high: int, names: tuple[str, ...] = (), first: int = 0) -> set[int]:
    values: set[int] = set()
    for part in text.split(","):
        base, slash, step_text = part.partition("/")
        if slash and (not step_text.isdigit() or len(step_text) > 2 or int(step_text) < 1):
            raise RuleError(f"{part!r} has an invalid step")
        step = int(step_text) if slash else 1
        if base == "*":
            start, end = low, high
        elif "-" in base:
            left, _, right = base.partition("-")
            start, end = (
                _number(left, low, high, names, first),
                _number(right, low, high, names, first),
            )
        else:
            start = _number(base, low, high, names, first)
            end = high if slash else start
        if not low <= start <= end <= high:
            raise RuleError(f"{part!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


@dataclass(frozen=True, slots=True)
class Calendar:
    """A parsed five-field rule: minute, hour, day of month, month, day of week."""

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    any_day: bool
    any_weekday: bool

    def matches(self, day: date) -> bool:
        """As in cron: when both day fields are restricted, either one is enough."""
        if day.month not in self.months:
            return False
        on_day = day.day in self.days
        on_weekday = day.isoweekday() % 7 in self.weekdays
        if self.any_day or self.any_weekday:
            return (on_day or self.any_day) and (on_weekday or self.any_weekday)
        return on_day or on_weekday

    def instants(self, day: date, where: ZoneInfo) -> list[datetime]:
        """Every occurrence written for this local date, as sorted UTC instants.

        ``fold=0`` is the whole daylight saving policy: a missing time takes the offset from
        before the jump (so it lands after it), a repeated time takes its first occurrence.
        """
        found = {
            datetime(day.year, day.month, day.day, hour, minute, tzinfo=where).astimezone(UTC)
            for hour in self.hours
            for minute in self.minutes
        }
        return sorted(found)

    def next_after(self, moment: datetime, where: ZoneInfo) -> datetime | None:
        day = moment.astimezone(where).date() - DAY
        found: datetime | None = None
        hit: date | None = None
        try:
            for _ in range(MAX_SEARCH_DAYS):
                # A missing time can land past midnight, so the day after the first hit counts.
                if hit is not None and day > hit + DAY:
                    break
                if self.matches(day):
                    later = next((at for at in self.instants(day, where) if at > moment), None)
                    if later is not None:
                        hit = hit or day
                        found = later if found is None else min(found, later)
                day += DAY
        except OverflowError:
            return found
        return found

    def last_at_or_before(
        self, moment: datetime, where: ZoneInfo, floor: datetime
    ) -> datetime | None:
        day = moment.astimezone(where).date() + DAY
        stop = floor.astimezone(where).date() - DAY
        found: datetime | None = None
        hit: date | None = None
        while day >= stop:
            if hit is not None and day < hit - DAY:
                break
            if self.matches(day):
                earlier = [at for at in self.instants(day, where) if at <= moment]
                if earlier:
                    hit = hit or day
                    found = earlier[-1] if found is None else max(found, earlier[-1])
            day -= DAY
        return found

    def count_between(self, start: datetime, end: datetime, where: ZoneInfo, cap: int) -> int:
        """Occurrences in [start, end), counted no further than ``cap``."""
        day = start.astimezone(where).date() - DAY
        last = end.astimezone(where).date() + DAY
        seen: set[datetime] = set()
        total = 0
        while day <= last and total < cap:
            if self.matches(day):
                today = {at for at in self.instants(day, where) if start <= at < end}
                total += len(today - seen)
                seen = today
            else:
                seen = set()
            day += DAY
        return min(total, cap)


@lru_cache(maxsize=256)
def parse_cron(expression: str) -> Calendar:
    """The practical subset: numbers, names, lists, ranges, steps and ``*``. No macros."""
    if len(expression) > MAX_CRON_CHARS:
        raise RuleError("the cron rule is too long")
    fields = expression.split()
    if len(fields) != 5:
        raise RuleError("a cron rule has five fields: minute hour day-of-month month day-of-week")
    minute, hour, day, month, weekday = fields
    weekdays = {value % 7 for value in _field(weekday, 0, 7, WEEKDAYS)}
    return Calendar(
        minutes=tuple(sorted(_field(minute, 0, 59))),
        hours=tuple(sorted(_field(hour, 0, 23))),
        days=frozenset(_field(day, 1, 31)),
        months=frozenset(_field(month, 1, 12, MONTHS, 1)),
        weekdays=frozenset(weekdays),
        any_day=day == "*",
        any_weekday=weekday == "*",
    )


# -- rules ---------------------------------------------------------------------------------------


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class Once(_Rule):
    """One moment: a local wall time in the schedule's zone, or an instant with an offset."""

    kind: Literal["once"] = "once"
    at: Annotated[str, Field(min_length=16, max_length=40)]

    @field_validator("at")
    @classmethod
    def _is_a_time(cls, value: str) -> str:
        try:
            datetime.fromisoformat(value)
        except ValueError as error:
            raise ValueError("at must look like 2026-12-29T09:00:00") from error
        return value

    def moment(self, where: ZoneInfo) -> datetime:
        parsed = datetime.fromisoformat(self.at)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=where)
        try:
            return parsed.astimezone(UTC)
        except OverflowError as error:
            raise RuleError("that date is out of range") from error

    def next_after(self, moment: datetime, where: ZoneInfo) -> datetime | None:
        at = self.moment(where)
        return at if at > moment else None

    def last_at_or_before(
        self, moment: datetime, where: ZoneInfo, floor: datetime
    ) -> datetime | None:
        at = self.moment(where)
        return at if at <= moment else None

    def count_between(self, start: datetime, end: datetime, where: ZoneInfo, cap: int) -> int:
        return min(cap, int(start <= self.moment(where) < end))

    def describe(self) -> str:
        return f"once at {_FRACTION.sub('', self.at).replace('T', ' ')}"


class Interval(_Rule):
    """Every N seconds of elapsed time, on a fixed grid so that a restart never moves a key."""

    kind: Literal["interval"] = "interval"
    seconds: Annotated[int, Field(ge=1, le=MAX_INTERVAL_SECONDS)]
    anchor_utc: str | None = None

    @field_validator("anchor_utc")
    @classmethod
    def _is_utc(cls, value: str | None) -> str | None:
        if value is not None:
            from_iso(value)
        return value

    def anchored(self, first: datetime) -> Interval:
        return Interval(seconds=self.seconds, anchor_utc=to_iso(first))

    def _grid(self) -> tuple[datetime, timedelta]:
        if self.anchor_utc is None:
            raise RuleError("the interval has no starting point yet")
        return from_iso(self.anchor_utc), timedelta(seconds=self.seconds)

    def next_after(self, moment: datetime, where: ZoneInfo) -> datetime | None:
        anchor, step = self._grid()
        if moment < anchor:
            return anchor
        return anchor + ((moment - anchor) // step + 1) * step

    def last_at_or_before(
        self, moment: datetime, where: ZoneInfo, floor: datetime
    ) -> datetime | None:
        anchor, step = self._grid()
        if moment < anchor:
            return None
        return anchor + ((moment - anchor) // step) * step

    def count_between(self, start: datetime, end: datetime, where: ZoneInfo, cap: int) -> int:
        anchor, step = self._grid()

        def index(moment: datetime) -> int:
            """The first grid point at or after ``moment``."""
            return max(0, -((anchor - moment) // step))

        return min(cap, max(0, index(end) - index(start)))

    def describe(self) -> str:
        return f"every {duration_text(self.seconds)}"


class _CalendarRule(_Rule):
    def expression(self) -> str:
        raise RuleError("not a calendar rule")

    def calendar(self) -> Calendar:
        return parse_cron(self.expression())

    def next_after(self, moment: datetime, where: ZoneInfo) -> datetime | None:
        return self.calendar().next_after(moment, where)

    def last_at_or_before(
        self, moment: datetime, where: ZoneInfo, floor: datetime
    ) -> datetime | None:
        return self.calendar().last_at_or_before(moment, where, floor)

    def count_between(self, start: datetime, end: datetime, where: ZoneInfo, cap: int) -> int:
        return self.calendar().count_between(start, end, where, cap)


class Daily(_CalendarRule):
    kind: Literal["daily"] = "daily"
    time: ClockTime

    def expression(self) -> str:
        hour, minute = self.time.split(":")
        return f"{int(minute)} {int(hour)} * * *"

    def describe(self) -> str:
        return f"every day at {self.time}"


class Weekly(_CalendarRule):
    kind: Literal["weekly"] = "weekly"
    time: ClockTime
    days: Annotated[tuple[Weekday, ...], Field(min_length=1, max_length=7)]

    def expression(self) -> str:
        hour, minute = self.time.split(":")
        return f"{int(minute)} {int(hour)} * * {','.join(dict.fromkeys(self.days))}"

    def describe(self) -> str:
        return f"every {', '.join(dict.fromkeys(self.days))} at {self.time}"


class Cron(_CalendarRule):
    kind: Literal["cron"] = "cron"
    expr: Annotated[str, Field(min_length=9, max_length=MAX_CRON_CHARS)]

    @field_validator("expr")
    @classmethod
    def _parses(cls, value: str) -> str:
        try:
            parse_cron(value)
        except RuleError as error:
            raise ValueError(error.message) from error
        return " ".join(value.split())

    def expression(self) -> str:
        return self.expr

    def describe(self) -> str:
        return f"cron {self.expr}"


Rule = Once | Interval | Daily | Weekly | Cron
_RULES: TypeAdapter[Rule] = TypeAdapter(Annotated[Rule, Field(discriminator="kind")])


def parse_rule(raw: object) -> Rule:
    try:
        # JSON mode, so that a list validates as a tuple while every type stays strict.
        return _RULES.validate_json(json.dumps(raw))
    except (ValidationError, TypeError, ValueError) as error:
        if not isinstance(error, ValidationError):
            raise RuleError("the rule is not valid JSON") from error
        first = error.errors(include_input=False, include_url=False)[0]
        where = ".".join(str(part) for part in first["loc"]) or "rule"
        raise RuleError(f"invalid rule {where}: {first['msg']}") from error


def rule_json(rule: Rule) -> str:
    return json.dumps(rule.model_dump(mode="json", exclude_none=True), sort_keys=True)


# -- what an owner or a model types --------------------------------------------------------------


def parse_duration(text: str) -> int:
    """``90s``, ``15m``, ``2h``, ``1d``, ``1h30m`` as seconds."""
    compact = "".join(text.lower().split())
    if not compact or not re.fullmatch(r"(\d{1,9}[smhdw])+", compact):
        raise RuleError(f"not a duration: {text[:40]!r}; write it like 15m, 2h or 1d")
    seconds = sum(int(amount) * UNITS[unit] for amount, unit in _DURATION.findall(compact))
    if not 0 < seconds <= MAX_INTERVAL_SECONDS:
        raise RuleError("a duration must be between one second and 366 days")
    return seconds


def duration_text(seconds: int) -> str:
    parts: list[str] = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        amount, seconds = divmod(seconds, size)
        if amount:
            parts.append(f"{amount}{unit}")
    return "".join(parts) or "0s"


def parse_when(text: str, base: datetime, where: ZoneInfo) -> str:
    """A one-time moment as ``Once.at``. Relative forms count from ``base``.

    Accepts ``2026-12-29 09:00``, an ISO time with an offset, ``09:00`` (the next one),
    ``today 09:00``, ``tomorrow 09:00`` and ``in 2h``.
    """
    cleaned = " ".join(text.strip().split())
    lowered = cleaned.lower()
    if lowered.startswith("in "):
        return to_iso(base + timedelta(seconds=parse_duration(lowered[3:])))
    if wall := _WALL.match(cleaned):
        return _checked(f"{wall.group(1)}T{wall.group(2)}{wall.group(3) or ':00'}")
    if clock := _CLOCK.match(lowered):
        day_word, hour, minute = clock.group(1), int(clock.group(2)), int(clock.group(3))
        if hour > 23 or minute > 59:
            raise RuleError(f"not a time of day: {cleaned[:40]!r}")
        day = base.astimezone(where).date() + (DAY if day_word == "tomorrow" else timedelta())
        at = f"{day.isoformat()}T{hour:02d}:{minute:02d}:00"
        if day_word is None and Once(at=at).moment(where) <= base:
            at = f"{(day + DAY).isoformat()}T{hour:02d}:{minute:02d}:00"
        return at
    try:
        parsed = datetime.fromisoformat(cleaned.replace(" ", "T", 1))
    except ValueError as error:
        raise RuleError(
            f"not a time: {cleaned[:40]!r}; write it like 2026-12-29 09:00, tomorrow 09:00 or in 2h"
        ) from error
    if parsed.tzinfo is None:
        return _checked(parsed.isoformat(timespec="seconds"))
    return to_iso(parsed)


def _checked(at: str) -> str:
    try:
        datetime.fromisoformat(at)
    except ValueError as error:
        raise RuleError(f"not a real date and time: {at!r}") from error
    return at
