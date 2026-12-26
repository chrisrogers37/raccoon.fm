"""
Shared scheduling utilities.

Cron expression builders and schedule type helpers used by
both raid and rotation scheduling, and the words a routine's
operation and timing are shown in.
"""

import re
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron.fields import DayOfWeekField

from raccoon.enums import IntervalValue, JobType, ScheduleType
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.routine_policy import check_timing

# Frequencies that support a time-of-day picker
TIME_CAPABLE_FREQUENCIES = {"daily", "every_3d", "weekly"}

# A clock time: HH:MM from 00:00 to 23:59
TIME_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


def build_cron(schedule_value: str, schedule_time: str) -> str:
    """Convert frequency + HH:MM into a 5-field cron expression.

    Args:
        schedule_value: One of 'daily', 'every_3d', 'weekly'.
        schedule_time: Time in HH:MM format.

    Returns:
        A 5-field cron expression string, with the weekday as a name.

    Raises:
        ValueError: If schedule_value is not time-capable.
    """
    hours, minutes = schedule_time.split(":")
    if schedule_value == "daily":
        return f"{minutes} {hours} * * *"
    if schedule_value == "every_3d":
        return f"{minutes} {hours} */3 * *"
    if schedule_value == "weekly":
        return f"{minutes} {hours} * * mon"
    raise ValueError(
        f"Cannot build cron for frequency: {schedule_value}"
    )


# A saved routine's operation, by job type.
OPERATIONS = {
    JobType.RAID: "Collect",
    JobType.RAID_AND_SHUFFLE: "Collect and shuffle",
    JobType.RAID_AND_DRIP: "Collect and add",
    JobType.DRIP: "Add collected tracks",
    JobType.SHUFFLE: "Shuffle",
    JobType.ROTATE: "Rotate",
}
INTERVALS = {
    "every_6h": "Every 6 hours",
    "every_12h": "Every 12 hours",
    "daily": "Every day",
    "every_3d": "Every 3 days",
    "weekly": "Every week",
}
# raccoon.scheduler hands a cron's fifth field to APScheduler 3 unchanged, and
# APScheduler numbers weekdays from Monday (0) to Sunday (6), unlike crontab.
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_CLOCK_FIELD = re.compile(r"\d{1,2}")
_WEEKDAY_FIELD = re.compile(r"[0-6]")
NAMED_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def and_list(names):
    """Names as a sentence lists them: "a", "a and b", "a, b and c"."""
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _weekday_numbers(expression):
    """The weekday field of a cron if it has a number in it, else None."""
    fields = str(expression).split()
    return fields[4] if len(fields) == 5 and re.search(r"\d", fields[4]) else None


def _field_days(field):
    """The days that a cron's weekday field stands for, Monday as 0, or None if it can't be read."""
    try:
        parsed = DayOfWeekField("day_of_week", field)
    except ValueError:  # An older row can have a field that APScheduler refuses, such as 7.
        return None
    # 1 January 2001 was a Monday.
    return [day for day in range(7) if parsed.get_next_value(date(2001, 1, 1 + day)) == day]


def _weekday_note(expression):
    """The days that the numbers in a saved weekday field stand for, or None if there are none to name."""
    numbers = _weekday_numbers(expression)
    days = None if numbers is None else _field_days(numbers)
    if days is None:
        return None
    return f"Weekday numbers count from Monday as 0, so {numbers} means {and_list([WEEKDAYS[day] for day in days])}."


def running_days(timing, next_run_at=None):
    """``(days, sure)``: the weekdays on which a serialized timing can run, and whether it runs on them every week.

    One that can't be judged can run on any day. Every week from the day of saving has one day, told by its next run.
    """
    kind, everyday = timing["kind"], list(NAMED_WEEKDAYS)
    if kind in ("daily", "weekly"):
        return [timing["weekday"]] if kind == "weekly" else everyday, True
    if kind == "interval":
        if timing["interval"] == "weekly" and next_run_at and timing["effective_timezone"]:
            local = datetime.fromisoformat(next_run_at).astimezone(ZoneInfo(timing["effective_timezone"]))
            return [NAMED_WEEKDAYS[local.weekday()]], True
        return everyday, timing["interval"] not in ("every_3d", "weekly")
    fields = str(timing["expression"]).split()
    days = _field_days(fields[4]) if timing["schedule_type"] == ScheduleType.CRON and len(fields) == 5 else None
    if days is None:
        return everyday, False
    return [NAMED_WEEKDAYS[day] for day in days], fields[2:4] == ["*", "*"]


def normalize_timing(timing, *, saved=None):
    """Validate typed timing and return the exact fields stored on Schedule.

    Weekdays are names, except in ``saved``, the routine's present expression.
    """
    if not isinstance(timing, dict):
        raise ValueError("timing must be an object")
    zone = timing.get("timezone", "UTC")
    if not isinstance(zone, str) or not zone:
        raise ValueError("timezone must be an IANA timezone")
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError("timezone must be an IANA timezone") from error
    kind = timing.get("kind")
    if kind == "interval":
        interval = timing.get("interval")
        if interval not in {value.value for value in IntervalValue}:
            raise ValueError("invalid interval")
        value = interval
        schedule_type = ScheduleType.INTERVAL
    elif kind in {"daily", "weekly"}:
        clock = timing.get("time")
        if not isinstance(clock, str) or not TIME_RE.fullmatch(clock):
            raise ValueError("time must be HH:MM")
        hour, minute = (int(part) for part in clock.split(":"))
        weekday = "*"
        if kind == "weekly":
            weekday = timing.get("weekday")
            if weekday not in NAMED_WEEKDAYS:
                raise ValueError("weekday must be mon through sun")
        value = f"{minute} {hour} * * {weekday}"
        schedule_type = ScheduleType.CRON
    elif kind == "advanced":
        value = timing.get("expression")
        if not isinstance(value, str) or len(value) > 100 or len(value.split()) != 5:
            raise ValueError("expression must be five cron fields")
        if value != saved and _weekday_numbers(value):
            raise ValueError("Write weekdays as names, such as mon-fri.")
        schedule_type = ScheduleType.CRON
    else:
        raise ValueError("invalid timing kind")
    check_timing(schedule_type, value)
    fields = {"schedule_type": schedule_type, "schedule_value": value, "timezone": zone}
    if kind == "advanced":
        fields["advanced_cron"] = True
    return fields


# The Schedule columns that say what a routine does and when. Every field set
# that covers a routine's definition is built from this tuple.
DEFINITION_COLUMNS = (
    "job_type",
    "target_playlist_id",
    "target_playlist_name",
    "source_playlist_ids",
    "algorithm_name",
    "algorithm_params",
    "schedule_type",
    "schedule_value",
    "timezone",
    "advanced_cron",
)


def stored_definition(schedule):
    """A saved routine's definition, with NULL sources and options read as empty."""
    definition = {name: getattr(schedule, name) for name in DEFINITION_COLUMNS if name != "advanced_cron"}
    # Keep old signed definitions and revision hashes byte-for-byte compatible.
    if getattr(schedule, "advanced_cron", None):
        definition["advanced_cron"] = True
    definition["source_playlist_ids"] = definition["source_playlist_ids"] or []
    definition["algorithm_params"] = definition["algorithm_params"] or {}
    return definition


def schedule_revision(schedule, *, enabled=None):
    """A definition/state token unaffected by execution bookkeeping, or as if the routine were ``enabled``."""
    definition = stored_definition(schedule)
    version = getattr(schedule, "starter_policy_version", None)
    if version is not None:
        first_due = schedule.starter_first_due_at
        floor = schedule.definition_changed_at
        definition.update(
            starter_policy_version=version,
            starter_first_due_at=first_due.isoformat() if first_due is not None else None,
            definition_changed_at=floor.isoformat() if floor is not None else None,
            incarnation=schedule.created_at.isoformat(),
        )
    return fingerprint({
        **definition,
        "id": schedule.id,
        "workspace_id": schedule.workspace_id,
        "is_enabled": schedule.is_enabled if enabled is None else enabled,
    })


def serialize_timing(schedule, *, effective_timezone=None):
    """Describe stored timing without changing legacy expressions or zones."""
    zone = getattr(schedule, "timezone", None)
    if zone is None:
        zone = effective_timezone
    kind = "advanced"
    editable = {}
    value = schedule.schedule_value
    if schedule.schedule_type == ScheduleType.INTERVAL and value in INTERVALS:
        kind = "interval"
        editable = {"interval": value}
    elif schedule.schedule_type == ScheduleType.CRON:
        parts = str(value).split()
        if not getattr(schedule, "advanced_cron", None) and len(parts) == 5 and parts[2:4] == ["*", "*"] and all(
            _CLOCK_FIELD.fullmatch(part) for part in parts[:2]
        ):
            minute, hour = int(parts[0]), int(parts[1])
            if minute < 60 and hour < 24:
                editable = {"time": f"{hour:02d}:{minute:02d}"}
                if parts[4] == "*":
                    kind = "daily"
                elif parts[4] in NAMED_WEEKDAYS:
                    kind = "weekly"
                    editable["weekday"] = parts[4]
        if kind == "advanced":
            editable = {"expression": value}
    else:
        editable = {"expression": value}
    legacy = getattr(schedule, "timezone", None) is None
    return {
        "kind": kind,
        **editable,
        "timezone": getattr(schedule, "timezone", None),
        "text": timing_text(schedule.schedule_type, value, zone),
        "schedule_type": schedule.schedule_type,
        "schedule_value": value,
        "effective_timezone": zone,
        "legacy": legacy,
        "explanation": _weekday_note(value) or (
            "Legacy timing uses the scheduler timezone; it is unavailable."
            if legacy and zone is None
            else "Calendar day */3 is not a fixed 72-hour interval."
            if schedule.schedule_type == ScheduleType.CRON and "*/3" in str(value).split()
            else None
        ),
    }


def operation_label(job_type):
    """A routine's operation in words; an unknown job type is shown as itself."""
    return OPERATIONS.get(job_type, str(job_type))


def timing_text(schedule_type, schedule_value, timezone_name="UTC"):
    """When a routine runs, in words; timing this cannot state exactly is shown as custom."""
    value = str(schedule_value or "").strip()
    if schedule_type == ScheduleType.INTERVAL:
        return INTERVALS.get(value, f"Custom timing ({value})")
    if schedule_type != ScheduleType.CRON:
        return f"Custom timing ({value})"
    parts = value.split()
    if len(parts) == 5 and parts[3] == "*" and all(_CLOCK_FIELD.fullmatch(part) for part in parts[:2]):
        minute, hour = int(parts[0]), int(parts[1])
        if minute < 60 and hour < 24:
            at = f"at {hour:02d}:{minute:02d} {timezone_name or 'timezone unavailable'}"
            day, weekday = parts[2], parts[4]
            if day == "*" and weekday == "*":
                return f"Every day {at}"
            if day == "*/3" and weekday == "*":
                return f"Calendar day */3 {at}"
            if day == "*" and _WEEKDAY_FIELD.fullmatch(weekday):
                return f"Every {WEEKDAYS[int(weekday)]} {at}"
            if day == "*" and weekday in NAMED_WEEKDAYS:
                return f"Every {WEEKDAYS[NAMED_WEEKDAYS.index(weekday)]} {at}"
    return f"Custom timing (cron {value}, {timezone_name or 'timezone unavailable'})"
