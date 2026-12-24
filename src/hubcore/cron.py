"""Five-field cron schedules shared by launchd rendering and missed-run checks."""

from __future__ import annotations

import re
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from itertools import product
from pathlib import Path
from zoneinfo import ZoneInfo

Field = tuple[int, ...] | None
Calendar = dict[str, int]
FIELDS = ("Minute", "Hour", "Day", "Month", "Weekday")
BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
WEEKDAYS = ["sun", "mon", "tue", "wed", "thu", "fri", "sat"]
Cron = tuple[Field, Field, Field, Field, Field]


def _field(text: str, field: str, low: int, high: int) -> Field:
    if field in {"Month", "Weekday"}:
        names = MONTHS if field == "Month" else WEEKDAYS
        text = re.sub(r"\b[a-z]+\b", lambda match: str(names.index(match[0]) + low), text.lower())
    if text in {"*", "*/1"}:
        return None
    values = set()
    for part in text.split(","):
        match = re.fullmatch(r"(\*|[0-9]+(?:-[0-9]+)?)(?:/([0-9]+))?", part)
        if match is None:
            raise ValueError
        span, step_text = match.groups()
        step = int(step_text or 1)
        if span == "*":
            first, last = low, high
        else:
            head, _, tail = span.partition("-")
            first, last = int(head), int(tail or (str(high) if step_text else head))
        if not (low <= first <= last <= high and step > 0):
            raise ValueError
        values.update(range(first, last + 1, step))
    if field == "Weekday":
        values = {value % 7 for value in values}
    return tuple(sorted(values))


def parse(expression: str) -> Cron:
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("expected five cron fields")
    parsed = []
    for part, field, (low, high) in zip(parts, FIELDS, BOUNDS, strict=True):
        try:
            parsed.append(_field(part, field, low, high))
        except ValueError:
            raise ValueError(f"invalid {field.lower()} field {part!r}") from None
    minute, hour, day, month, weekday = parsed
    if day and month and weekday is None and min(day) > max(monthrange(2000, m)[1] for m in month):
        raise ValueError("schedule has no possible date")
    # A restriction selecting every value is a wildcard. If either of two restricted day
    # fields selects every value, their union selects every day.
    if day and weekday and (len(day) == 31 or len(weekday) == 7):
        day, weekday = None, None
    return (
        None if minute and len(minute) == 60 else minute,
        None if hour and len(hour) == 24 else hour,
        None if day and len(day) == 31 else day,
        None if month and len(month) == 12 else month,
        None if weekday and len(weekday) == 7 else weekday,
    )


def calendar_entries(cron: Cron) -> list[Calendar]:
    minute, hour, day, month, weekday = cron
    # Restricted day fields are alternatives. Use a wildcard for the other day field in each entry.
    days = ((day, None), (None, weekday)) if day and weekday else ((day, weekday),)
    return [
        {key: value for key, value in zip(FIELDS, values, strict=True) if value is not None}
        for dom, dow in days
        for values in product(*(field or (None,) for field in (minute, hour, dom, month, dow)))
    ]


def every_minute(cron: Cron) -> bool:
    return cron == (None, None, None, None, None)


def machine_timezone() -> ZoneInfo:
    """The system clock's rules, independent of a process's TZ override."""
    try:
        with Path("/etc/localtime").open("rb") as stream:
            return ZoneInfo.from_file(stream)
    except FileNotFoundError:
        return ZoneInfo("UTC")


def _matches_day(cron: Cron, current: date) -> bool:
    _, _, day, month, weekday = cron
    if month and current.month not in month:
        return False
    return (not day and not weekday) or bool(
        (day and current.day in day) or (weekday and (current.weekday() + 1) % 7 in weekday)
    )


def two_slots_ago(cron: Cron, now: datetime, zone: ZoneInfo) -> datetime:
    """The second latest scheduled instant at or before now, in UTC."""
    return nth_latest_slot(cron, now, zone, 2)


def nth_latest_slot(cron: Cron, now: datetime, zone: ZoneInfo, count: int) -> datetime:
    """Count scheduled instants back from now, including a slot at now."""
    if count < 1:
        raise ValueError("count must be positive")
    now = now.astimezone(UTC)
    minute, hour, _, _, _ = cron
    current = now.astimezone(zone).date()
    found = 0
    while True:
        if _matches_day(cron, current):
            slots = set()
            for h, m in product(hour or range(24), minute or range(60)):
                wall = datetime(current.year, current.month, current.day, h, m, tzinfo=zone)
                for fold in (0, 1):
                    instant = wall.replace(fold=fold).astimezone(UTC)
                    # An hour skipped when the clocks advance has no scheduled instants.
                    if instant <= now and instant.astimezone(zone) == wall:
                        slots.add(instant)
            for instant in sorted(slots, reverse=True):
                found += 1
                if found == count:
                    return instant
        current -= timedelta(days=1)
