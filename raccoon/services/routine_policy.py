"""Policy for saved routine definitions. Writers hold the destination configuration lock."""

from collections import Counter
from copy import copy
from datetime import datetime, timedelta, timezone

from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from raccoon.enums import ScheduleType
from raccoon.models.db import Schedule, db
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.services.connection_incidents import lock_broken_grant
from raccoon.services.workspace_control import lock_control
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, check_spotify_under_lock

NEWEST_FIRST_NOTICE = (
    "Newest First preserves Spotify Date Added through 100 tracks. If that takes too many moves, "
    "the run stops before making changes. Above 100, a scheduled run may rebuild "
    "the playlist and reset those dates without asking again. This also applies if the playlist grows."
)

MAX_PER_WORKSPACE = 20
MAX_PER_TARGET = 6
ROUTINE_LIMITS = frozenset({"routine_user_limit", "routine_target_limit"})
MIN_CRON_INTERVAL = timedelta(hours=1)
# Ten years. 29 February is at most eight years away.
MAX_CRON_WAIT = timedelta(days=3653)
GRAPH_EDIT_MESSAGE = "This routine is part of a graph. Its definition can only change with the graph."
GRAPH_RUN_MESSAGE = "Run now is unavailable because this routine starts as part of a scheduled graph run."


class RoutinePolicyError(ValueError):
    def __init__(self, code, status, message):
        super().__init__(message)
        self.code = code
        self.status = status


def _graph_anchor_id(storage, workspace_id, schedule_id):
    return storage.scalar(
        select(RoutineGraph.anchor_id)
        .join(RoutineGraphMember, RoutineGraphMember.graph_id == RoutineGraph.id)
        .where(RoutineGraph.workspace_id == workspace_id, RoutineGraphMember.schedule_id == schedule_id)
    )


def requires_graph_run(storage, workspace_id, schedule_id):
    anchor_id = _graph_anchor_id(storage, workspace_id, schedule_id)
    return anchor_id is not None and anchor_id != schedule_id


def check_routine_definition_edit(storage, workspace_id, schedule_id):
    if _graph_anchor_id(storage, workspace_id, schedule_id) is not None:
        raise RoutinePolicyError("routine_graph_member", 409, GRAPH_EDIT_MESSAGE)


class RoutineCronTrigger(CronTrigger):
    """One selected minute per hour, with an elapsed-time floor across clock changes."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        minute = next(field for field in self.fields if field.name == "minute")
        # Five-field cron uses the same minute set in every eligible hour. Inspect
        # APScheduler's parsed field so lists, ranges and steps have its exact semantics.
        hour = datetime(2000, 1, 1)
        first = minute.get_next_value(hour)
        if first is not None and first < 59 and minute.get_next_value(hour.replace(minute=first + 1)) is not None:
            raise RoutinePolicyError("invalid_definition", 422, "Cron fires must be at least one hour apart.")

    def get_next_fire_time(self, previous_fire_time, now):
        candidate = super().get_next_fire_time(previous_fire_time, now)
        if candidate is None:
            return None
        due = candidate.astimezone(timezone.utc)
        # A fractional daylight-saving change (e.g. Lord Howe) can put two
        # matching clock minutes just 30 elapsed minutes apart. Check the raw
        # slot before the candidate even on a cold refresh with no prior fire.
        start = due - MIN_CRON_INTERVAL + timedelta(seconds=1)
        if start.astimezone(self.timezone).utcoffset() != due.astimezone(self.timezone).utcoffset():
            earlier = super().get_next_fire_time(None, start)
            if earlier and start <= earlier.astimezone(timezone.utc) < due:
                return super().get_next_fire_time(None, due + timedelta(seconds=1))
        return candidate


def uses_advanced_cron(schedule):
    """Old cron rows share a representation. Recognize exact preset forms emitted by the two writers."""
    if getattr(schedule, "advanced_cron", None):
        return True
    fields = schedule.schedule_value.split()
    if len(fields) != 5:
        return False
    minute, hour, day, month, weekday = fields
    clock = all(part.isdecimal() and len(part) <= 2 for part in (minute, hour))
    daily_or_weekly = day == "*" and weekday in {"*", "mon", "tue", "wed", "thu", "fri", "sat", "sun", "0"}
    every_third_day = day == "*/3" and weekday == "*"
    return not (clock and month == "*" and (daily_or_weekly or every_third_day))


def check_next_date(trigger, start):
    """Refuse a cron without a date in the ten years from `start`.

    The search runs on a copy that ends there. An end date on the trigger itself
    would change at every refresh, and each refresh would replace its job.
    """
    bounded = copy(trigger)
    bounded.end_date = start + MAX_CRON_WAIT
    if bounded.get_next_fire_time(None, start) is None:
        raise RoutinePolicyError("invalid_definition", 422, "This cron has no date in the next ten years.")


def check_timing(schedule_type, value):
    if schedule_type == ScheduleType.CRON:
        try:
            trigger = RoutineCronTrigger.from_crontab(value, timezone=timezone.utc)
        except RoutinePolicyError:
            raise
        except (AttributeError, ValueError) as error:
            raise RoutinePolicyError("invalid_definition", 422, "invalid cron expression") from error
        check_next_date(trigger, datetime.now(timezone.utc))


def check_capacity(storage, workspace_id, targets, *, existing_id=None):
    """Refuse routines for these playlists, counted together, that would pass a limit. Reads only."""
    others = select(Schedule.id)
    if existing_id is not None:
        others = others.where(Schedule.id != existing_id)

    def passes(saved, limit, added):
        return added > limit or storage.scalar(saved.offset(limit - added).limit(1)) is not None

    if passes(others.where(Schedule.workspace_id == workspace_id), MAX_PER_WORKSPACE, len(targets)):
        raise RoutinePolicyError("routine_user_limit", 409,
                                 f"You can save up to {MAX_PER_WORKSPACE} routines. Delete a routine to free a slot.")
    for target, added in Counter(targets).items():
        if passes(others.where(Schedule.target_playlist_id == target), MAX_PER_TARGET, added):
            raise RoutinePolicyError("routine_target_limit", 409,
                                     f"This playlist can have up to {MAX_PER_TARGET} routines across all users.")


def check_routine_write(workspace_id, target, schedule_type, value, *, existing_id=None, definition_edit=False):
    """Check the projected write. A refusal releases locks and discards staged source changes."""
    try:
        check_timing(schedule_type, value)
        control = lock_control(db.session, workspace_id)
        if control.blocks_spotify:
            raise RoutinePolicyError("spotify_not_connected", 409, "Connect Spotify before enabling routines.")
        try:
            check_spotify_under_lock(db.session)
        except SpotifyDispatchBlocked as error:
            raise RoutinePolicyError("spotify_not_connected", 409, "Reload the current Spotify connection.") from error
        if definition_edit and existing_id is not None:
            check_routine_definition_edit(db.session, workspace_id, existing_id)
        check_capacity(db.session, workspace_id, [target], existing_id=existing_id)
        return lock_broken_grant(db.session, workspace_id, control)
    except RoutinePolicyError:
        db.session.rollback()
        raise
