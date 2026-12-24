from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from hubcore.cron import calendar_entries, every_minute, parse, two_slots_ago


def test_lists_ranges_steps_and_weekday_names_expand_into_launchd_entries() -> None:
    entries = calendar_entries(parse("3-59/10 5,21 * * mon-fri"))
    assert len(entries) == 60
    assert entries[0] == {"Minute": 3, "Hour": 5, "Weekday": 1}
    assert entries[-1] == {"Minute": 53, "Hour": 21, "Weekday": 5}


@pytest.mark.parametrize("expression", ["* * * * *", "0-59 0-23 * */1 *", "* * 1,2 * 0-7"])
def test_any_equivalent_every_minute_schedule_is_recognized(expression: str) -> None:
    assert every_minute(parse(expression))


def test_restricted_day_fields_mean_day_of_month_or_day_of_week() -> None:
    assert calendar_entries(parse("20 4 15 jan 7")) == [
        {"Minute": 20, "Hour": 4, "Day": 15, "Month": 1},
        {"Minute": 20, "Hour": 4, "Month": 1, "Weekday": 0},
    ]


@pytest.mark.parametrize(
    "expression", ["@daily", "0 0 31 2 *", "60 0 * * *", "*/0 * * * *", "0 0 * * Monday", "0 0 * * 0fri"]
)
def test_invalid_cron_is_refused(expression: str) -> None:
    with pytest.raises(ValueError):
        parse(expression)


def test_missed_occurrences_respect_weekends_and_the_local_calendar() -> None:
    schedule = parse("30 9 * * mon-fri")
    zone = ZoneInfo("America/New_York")
    monday = datetime(2026, 12, 7, 14, 31, tzinfo=UTC)
    assert two_slots_ago(schedule, monday, zone) == datetime(2026, 12, 4, 14, 30, tzinfo=UTC)


def test_a_skipped_wall_clock_hour_does_not_count_as_a_run_slot() -> None:
    schedule = parse("30 2 * * *")
    zone = ZoneInfo("America/New_York")
    after_spring_forward = datetime(2026, 3, 8, 9, tzinfo=UTC)
    assert two_slots_ago(schedule, after_spring_forward, zone) == datetime(2026, 3, 6, 7, 30, tzinfo=UTC)
