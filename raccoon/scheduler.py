"""API-safe scheduling facade and pure saved-trigger parsing.

Only OperationWorker constructs a scheduler. Web processes send bounded refresh
hints and read authenticated worker-memory snapshots; PostgreSQL notifications
cover lost hints. A routine reply waits, bounded, for the worker to apply its
refresh before reading the registration it reports.
"""

from datetime import datetime
from typing import Dict, Tuple

from raccoon.enums import IntervalValue, ScheduleType
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.schedule_utils import schedule_revision
from raccoon.services.worker_control import MAX_IDS, WorkerControlClient


def add_job_for_schedule(schedule):
    """Hint that a committed definition changed; never create a local job."""
    return WorkerControlClient().poke()


def remove_job_for_schedule(schedule_id):
    """Hint that committed state changed; worker refresh reads current rows."""
    return WorkerControlClient().poke()


def get_schedule_registrations(schedules, *, include_starter_timing=False):
    """Compare one memory read to current definitions, with opt-in starter timing."""
    schedules = list(schedules)
    if not schedules:
        return {}
    snapshot = WorkerControlClient().registrations([row.id for row in schedules]) if len(schedules) <= MAX_IDS else None
    available = bool(snapshot and snapshot.get('leader') is True and snapshot.get('scheduler_running') is True
                     and isinstance(snapshot.get('generation'), str) and snapshot['generation'])
    controls = {
        control.workspace_id: control for control in WorkspaceControl.query.filter(
            WorkspaceControl.workspace_id.in_({row.workspace_id for row in schedules}),
        )
    }
    result = {}
    for row in schedules:
        control = controls.get(row.workspace_id)
        zone = getattr(row, 'timezone', None)
        status, next_run = 'unavailable', None
        starter = getattr(row, 'starter_policy_version', None) is not None
        starter_timing = {'state': 'pending', 'scheduled_for': None}
        if available:
            zone = zone or snapshot.get('effective_timezone')
        if control is not None and control.state == 'paused':
            status = 'workspace_paused' if row.is_enabled else 'paused'
        elif not row.target_playlist_id:
            status = 'needs_attention' if row.is_enabled else 'paused'
        elif control is not None and control.state != 'active':
            status = 'needs_attention' if row.is_enabled else 'paused'
        elif available:
            job = snapshot['registrations'].get(str(row.id))
            if not row.is_enabled:
                status = 'paused' if job is None else 'needs_attention'
            else:
                status = 'needs_attention'
                if (
                    isinstance(job, dict)
                    and job.get('installed_revision') == schedule_revision(row)
                    and job.get('effective_timezone') == zone
                ):
                    active_since = control.changed_at if control is not None else None
                    candidate = job.get('next_run_at')
                    if starter:
                        timing = job.get('starter_timing')
                        if (
                            isinstance(timing, dict)
                            and timing.get('state') in ('future', 'due', 'missed')
                            and _eligible_instant(timing.get('scheduled_for'), active_since)
                        ):
                            starter_timing = {'state': timing['state'], 'scheduled_for': timing['scheduled_for']}
                            status = 'registered'
                            if timing['state'] != 'due' and _eligible_instant(candidate, active_since):
                                next_run = candidate
                    elif _eligible_instant(candidate, active_since):
                        next_run, status = candidate, 'registered'
        result[row.id] = {'status': status, 'next_run_at': next_run, 'effective_timezone': zone}
        if starter and include_starter_timing:
            result[row.id]['starter_timing'] = starter_timing
    return result


def _eligible_instant(value, floor):
    try:
        instant = datetime.fromisoformat(value)
        return instant.utcoffset() is not None and (floor is None or instant >= floor)
    except (ValueError, TypeError):
        return False


def get_schedule_registration(schedule, *, include_starter_timing=False):
    return get_schedule_registrations([schedule], include_starter_timing=include_starter_timing)[schedule.id]


def sync_schedule_registration(schedule):
    """After a commit, ask the worker to refresh and wait, bounded, until it has, then report its memory.

    When the worker does not apply the refresh in time, the memory read reports what it holds then.
    """
    WorkerControlClient().refresh()
    return get_schedule_registration(schedule)


# APScheduler interval options for each IntervalValue.
INTERVAL_TRIGGERS = {
    IntervalValue.EVERY_6H: {"hours": 6},
    IntervalValue.EVERY_12H: {"hours": 12},
    IntervalValue.DAILY: {"days": 1},
    IntervalValue.EVERY_3D: {"days": 3},
    IntervalValue.WEEKLY: {"weeks": 1},
}


class InvalidSchedule(ValueError):
    """A schedule definition the parser refuses, carrying the daily trigger a stored row with it runs on."""

    def __init__(self, reason, fallback):
        super().__init__(reason)
        self.reason = reason
        self.fallback = fallback


def _parse_schedule(schedule_type: str, schedule_value: str) -> Tuple[str, Dict]:
    """
    Convert schedule configuration to APScheduler trigger args.

    Args:
        schedule_type: 'interval' or 'cron'.
        schedule_value: The schedule specification.

    Returns:
        Tuple of (trigger_type_string, trigger_kwargs_dict).

    Raises:
        InvalidSchedule: For an unknown interval, a cron that is not five fields, or an unknown type.
    """
    if schedule_type == ScheduleType.INTERVAL:
        if schedule_value not in INTERVAL_TRIGGERS:
            raise InvalidSchedule("unknown interval", ("interval", {"days": 1}))
        return "interval", dict(INTERVAL_TRIGGERS[schedule_value])

    elif schedule_type == ScheduleType.CRON:
        parts = schedule_value.split()
        if len(parts) != 5:
            raise InvalidSchedule("cron expression is not five fields", ("cron", {"hour": 0, "minute": 0}))

        return "cron", {
            "minute": parts[0],
            "hour": parts[1],
            "day": parts[2],
            "month": parts[3],
            "day_of_week": parts[4],
        }

    else:
        raise InvalidSchedule("unknown schedule type", ("interval", {"days": 1}))
