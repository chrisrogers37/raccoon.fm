"""
Tests for schedule_utils module.

Covers build_cron for all frequencies, edge-case times, and error paths,
and the words a routine's operation and timing are shown in.
"""

from datetime import datetime, timedelta, timezone

import pytest
from apscheduler.triggers.cron import CronTrigger

from raccoon.enums import IntervalValue
from raccoon.services.schedule_utils import (
    DEFINITION_COLUMNS,
    TIME_CAPABLE_FREQUENCIES,
    TIME_RE,
    build_cron,
    normalize_timing,
    operation_label,
    running_days,
    schedule_revision,
    serialize_timing,
    timing_text,
)


class TestBuildCron:
    """Tests for build_cron helper."""

    def test_daily(self):
        assert build_cron("daily", "14:30") == "30 14 * * *"

    def test_every_3d(self):
        assert build_cron("every_3d", "09:00") == "00 09 */3 * *"

    def test_weekly(self):
        assert build_cron("weekly", "22:15") == "15 22 * * mon"

    def test_midnight(self):
        assert build_cron("daily", "00:00") == "00 00 * * *"

    def test_end_of_day(self):
        assert build_cron("daily", "23:59") == "59 23 * * *"

    def test_single_digit_minutes(self):
        assert build_cron("weekly", "08:05") == "05 08 * * mon"

    def test_invalid_frequency_raises(self):
        with pytest.raises(ValueError, match="Cannot build cron"):
            build_cron("every_6h", "12:00")

    def test_hourly_raises(self):
        with pytest.raises(ValueError, match="Cannot build cron"):
            build_cron("hourly", "12:00")


class TestTimeCapableFrequencies:
    """Tests for the TIME_CAPABLE_FREQUENCIES constant."""

    def test_contains_expected_values(self):
        assert TIME_CAPABLE_FREQUENCIES == {"daily", "every_3d", "weekly"}


class TestTimeRegex:
    """Tests for the TIME_RE pattern."""

    @pytest.mark.parametrize("val", ["00:00", "12:30", "23:59", "09:05"])
    def test_valid_times_match(self, val):
        assert TIME_RE.match(val)

    @pytest.mark.parametrize("val", ["0:00", "12:3", "noon", "", "12:00:00", "24:00", "12:60"])
    def test_invalid_times_no_match(self, val):
        assert not TIME_RE.match(val)


@pytest.mark.parametrize("operation, expected", [
    ("raid", "Collect"), ("raid_and_shuffle", "Collect and shuffle"), ("raid_and_drip", "Collect and add"),
    ("drip", "Add collected tracks"), ("shuffle", "Shuffle"), ("rotate", "Rotate"),
])
def test_each_job_type_has_an_operation_label(operation, expected):
    assert operation_label(operation) == expected


# Each interval's label; a new IntervalValue member needs its row here.
INTERVAL_LABELS = {
    "every_6h": "Every 6 hours",
    "every_12h": "Every 12 hours",
    "daily": "Every day",
    "every_3d": "Every 3 days",
    "weekly": "Every week",
}


@pytest.mark.parametrize("kind, value, expected", [
    *(("interval", value, INTERVAL_LABELS[value]) for value in IntervalValue),
    ("interval", "hourly", "Custom timing (hourly)"),
    ("cron", "0 9 * * *", "Every day at 09:00 UTC"),
    ("cron", "05 18 */3 * *", "Calendar day */3 at 18:05 UTC"),
    # raccoon.scheduler passes the weekday field to APScheduler 3, which counts from Monday (0).
    ("cron", "0 9 * * 0", "Every Monday at 09:00 UTC"),
    ("cron", "15 6 * * 1", "Every Tuesday at 06:15 UTC"),
    ("cron", "0 21 * * 6", "Every Sunday at 21:00 UTC"),
    ("cron", "0 9 * * 7", "Custom timing (cron 0 9 * * 7, UTC)"),
    ("cron", "0 9 * * mon", "Every Monday at 09:00 UTC"),
    ("cron", "0 9 1 * *", "Custom timing (cron 0 9 1 * *, UTC)"),
    ("cron", "0 9 */3 * 1", "Custom timing (cron 0 9 */3 * 1, UTC)"),
    ("cron", "0 9 * 2 *", "Custom timing (cron 0 9 * 2 *, UTC)"),
    ("cron", "60 9 * * *", "Custom timing (cron 60 9 * * *, UTC)"),
    ("cron", "0 24 * * *", "Custom timing (cron 0 24 * * *, UTC)"),
    ("cron", "*/5 * * * *", "Custom timing (cron */5 * * * *, UTC)"),
    ("cron", "0 9 * *", "Custom timing (cron 0 9 * *, UTC)"),
])
def test_timing_text_states_only_what_the_scheduler_runs(kind, value, expected):
    assert timing_text(kind, value) == expected


def test_the_weekday_names_match_what_apscheduler_runs():
    start = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
    for field in range(7):
        trigger = CronTrigger(minute="0", hour="9", day="*", month="*", day_of_week=str(field), timezone=timezone.utc)
        fire = trigger.get_next_fire_time(None, start)
        assert timing_text("cron", f"0 9 * * {field}") == f"Every {fire.strftime('%A')} at 09:00 UTC"


def saved_timing(value):
    """What the page and agents are told about a saved cron."""
    from types import SimpleNamespace

    return serialize_timing(SimpleNamespace(schedule_type="cron", schedule_value=value, timezone="UTC"))


def fired_weekdays(value):
    """The weekdays on which APScheduler fires this cron in one week."""
    trigger = CronTrigger.from_crontab(value, timezone=timezone.utc)
    week = [datetime(2026, 10, 12, tzinfo=timezone.utc) + timedelta(days=day) for day in range(7)]
    return [day.strftime("%A") for day in week if trigger.get_next_fire_time(None, day).date() == day.date()]


def test_a_weekly_clock_time_is_stored_as_a_named_monday():
    value = build_cron("weekly", "09:05")
    timing = saved_timing(value)
    assert (timing["kind"], timing["weekday"], timing["time"]) == ("weekly", "mon", "09:05")
    assert fired_weekdays(value) == ["Monday"]


@pytest.mark.parametrize("weekday", ["0", "1-5", "mon,2", "*/2", "mon-fri/2"])
def test_a_weekday_number_is_refused_unless_it_is_the_saved_expression(weekday):
    timing = {"kind": "advanced", "expression": f"0 9 * * {weekday}"}
    for saved in (None, f"30 9 * * {weekday}"):
        with pytest.raises(ValueError, match="^Write weekdays as names, such as mon-fri.$"):
            normalize_timing(timing, saved=saved)
    assert normalize_timing(timing, saved=timing["expression"])["schedule_value"] == timing["expression"]


@pytest.mark.parametrize("weekday, meaning", [
    ("0", "Monday"),
    ("mon,2", "Monday and Wednesday"),
    ("1-5", "Tuesday, Wednesday, Thursday, Friday and Saturday"),
    ("*/2", "Monday, Wednesday, Friday and Sunday"),
])
def test_a_saved_weekday_number_is_explained_as_it_runs(weekday, meaning):
    value = f"0 9 * * {weekday}"
    assert saved_timing(value)["explanation"] == (
        f"Weekday numbers count from Monday as 0, so {weekday} means {meaning}."
    )
    assert fired_weekdays(value) == meaning.replace(" and ", ", ").split(", ")


@pytest.mark.parametrize("value", ["0 9 * * mon-fri", "0 9 1 2 *", "0 9 * * 7", "0 9 * *"])
def test_names_other_numbers_and_unreadable_rows_get_no_weekday_explanation(value):
    timing = saved_timing(value)
    assert timing["expression"] == value and timing["explanation"] is None


EVERY_DAY = "mon tue wed thu fri sat sun"


@pytest.mark.parametrize("schedule_type, value, days, sure", [
    ("cron", "0 7 * * *", EVERY_DAY, True),
    ("cron", "0 7 * * fri", "fri", True),
    ("cron", "0 7 * * mon-fri", "mon tue wed thu fri", True),
    ("cron", "0 7 * * 4", "fri", True),
    ("cron", "0 7 */3 * *", EVERY_DAY, False),
    ("cron", "0 7 * 12 sat,sun", "sat sun", False),
    ("cron", "0 7 * * 7", EVERY_DAY, False),
    ("cron", "0 7 * *", EVERY_DAY, False),
    ("interval", "every_6h", EVERY_DAY, True),
    ("interval", "every_12h", EVERY_DAY, True),
    ("interval", "daily", EVERY_DAY, True),
    ("interval", "every_3d", EVERY_DAY, False),
    ("interval", "monthly", EVERY_DAY, False),
])
def test_a_timing_says_on_which_weekdays_it_can_run(schedule_type, value, days, sure):
    from types import SimpleNamespace

    timing = serialize_timing(SimpleNamespace(schedule_type=schedule_type, schedule_value=value, timezone="UTC"))
    assert running_days(timing) == (days.split(), sure)


def test_every_week_runs_on_the_day_of_its_next_run_in_its_own_zone():
    from types import SimpleNamespace

    timing, unknown = (
        serialize_timing(SimpleNamespace(schedule_type="interval", schedule_value="weekly", timezone=zone))
        for zone in ("Asia/Tokyo", None))
    friday_evening = "2026-12-25T18:00:00+00:00"
    assert running_days(timing, friday_evening) == (["sat"], True)
    assert running_days(timing) == running_days(unknown, friday_evening) == (EVERY_DAY.split(), False)


def test_typed_weekly_uses_named_day_and_explicit_zone():
    from types import SimpleNamespace

    fields = normalize_timing({"kind": "weekly", "time": "09:00", "weekday": "mon", "timezone": "America/New_York"})
    assert fields == {"schedule_type": "cron", "schedule_value": "0 9 * * mon", "timezone": "America/New_York"}
    schedule = SimpleNamespace(**fields)
    timing = serialize_timing(schedule)
    assert timing["text"] == "Every Monday at 09:00 America/New_York"
    assert timing["legacy"] is False


def test_invalid_zone_and_cron_are_rejected():
    with pytest.raises(ValueError, match="timezone"):
        normalize_timing({"kind": "daily", "time": "09:00", "timezone": "No/Such_Zone"})
    with pytest.raises(ValueError, match="cron"):
        normalize_timing({"kind": "advanced", "expression": "60 9 * * *"})


def test_legacy_numeric_weekdays_and_calendar_three_day_stay_raw():
    from types import SimpleNamespace

    monday = serialize_timing(SimpleNamespace(schedule_type="cron", schedule_value="0 9 * * 0", timezone=None),
                              effective_timezone="America/Chicago")
    tuesday = serialize_timing(SimpleNamespace(schedule_type="cron", schedule_value="0 9 * * 1", timezone=None),
                               effective_timezone="America/Chicago")
    calendar = serialize_timing(SimpleNamespace(schedule_type="cron", schedule_value="0 9 */3 * *", timezone=None),
                                effective_timezone="America/Chicago")
    assert monday["text"] == "Every Monday at 09:00 America/Chicago"
    assert tuesday["text"] == "Every Tuesday at 09:00 America/Chicago"
    assert monday["kind"] == tuesday["kind"] == "advanced"
    assert calendar["kind"] == "advanced"
    assert "72-hour" in calendar["explanation"]


def test_revision_ignores_run_tracking_but_includes_timezone():
    from types import SimpleNamespace

    schedule = SimpleNamespace(
        id=1, workspace_id=2, job_type="shuffle", target_playlist_id="target",
        target_playlist_name="Target", source_playlist_ids=[], algorithm_name="BasicShuffle",
        algorithm_params={}, schedule_type="interval", schedule_value="daily", timezone=None,
        is_enabled=True, last_status=None, last_run_at=None, updated_at=None,
    )
    before = schedule_revision(schedule)
    schedule.last_status = "failed"
    schedule.updated_at = datetime.now(timezone.utc)
    assert schedule_revision(schedule) == before
    schedule.timezone = "UTC"
    assert schedule_revision(schedule) != before


def test_revision_of_null_sources_and_options_is_fixed():
    """Clients and the worker compare stored revisions, so a legacy row's value must not move."""
    from types import SimpleNamespace

    schedule = SimpleNamespace(
        id=1, workspace_id=2, job_type="shuffle", target_playlist_id="target",
        target_playlist_name="Target", source_playlist_ids=None, algorithm_name="BasicShuffle",
        algorithm_params=None, schedule_type="interval", schedule_value="daily", timezone=None,
        is_enabled=True,
    )
    assert schedule_revision(schedule) == "dfb359c1bacd548f5a6adc9ca81902e986e3c73f9dcb99a62882f7892435b7d9"


@pytest.mark.parametrize("column", DEFINITION_COLUMNS)
def test_the_revision_changes_with_each_definition_column(column):
    from types import SimpleNamespace

    schedule = SimpleNamespace(id=1, workspace_id=2, is_enabled=True, **dict.fromkeys(DEFINITION_COLUMNS))
    before = schedule_revision(schedule)
    setattr(schedule, column, "changed")
    assert schedule_revision(schedule) != before
