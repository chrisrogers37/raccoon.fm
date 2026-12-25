"""Deterministic worker-only schedule timing and local durable fire admission."""

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session  # noqa: F401  (tests patch it to prove a retired leader reads nothing)

from raccoon.enums import ConnectionStatus
from raccoon.models.db import JobExecution, RoutineActivationReceipt, Schedule, SpotifyConnection
from raccoon.scheduler import InvalidSchedule, _parse_schedule
from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.routine_capture import CaptureNotFound, CaptureRejected, capture_schedule
from raccoon.services.operations.repository import (
    BusyOperation,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from raccoon.services.routine_policy import RoutineCronTrigger, uses_advanced_cron
from raccoon.services.schedule_utils import NAMED_WEEKDAYS, serialize_timing
from raccoon.services.starter_policy import STARTER_POLICY_VERSION
from raccoon.services.workspace_control import WorkspaceAdmissionBlocked, read_control

logger = logging.getLogger(__name__)
# How late a scheduled fire may still be admitted, in seconds.
GRACE_SECONDS = 3600


def utc(value):
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("A scheduled fire requires an aware datetime")
    return value.astimezone(timezone.utc)


class StarterTrigger(BaseTrigger):
    """Resolve each selected wall time to zero or one UTC fire."""

    def __init__(self, schedule):
        timing = serialize_timing(schedule)
        if (
            type(schedule.starter_policy_version) is not int
            or schedule.starter_policy_version != STARTER_POLICY_VERSION
            or timing["kind"] not in {"daily", "weekly"}
            or not schedule.timezone
        ):
            raise ValueError("Starter schedules require version 1 and daily or weekly local timing")
        self.timezone = ZoneInfo(schedule.timezone)
        self.hour, self.minute = (int(part) for part in timing["time"].split(":"))
        self.weekday = None
        if timing["kind"] == "weekly":
            self.weekday = NAMED_WEEKDAYS.index(timing["weekday"])

    def get_next_fire_time(self, previous_fire_time, now):
        floor = utc(now) if previous_fire_time is None else utc(previous_fire_time) + timedelta(microseconds=1)
        day = floor.astimezone(self.timezone).date()
        step = timedelta(days=1)
        if self.weekday is not None:
            day += timedelta(days=(self.weekday - day.weekday()) % 7)
            step = timedelta(days=7)
        while True:
            wall = datetime(day.year, day.month, day.day, self.hour, self.minute)
            # A round trip rejects nonexistent local times even for non-hour gaps.
            candidates = [utc(wall.replace(tzinfo=self.timezone, fold=fold)) for fold in (0, 1)]
            valid = [
                instant for instant in candidates
                if instant.astimezone(self.timezone).replace(tzinfo=None) == wall
            ]
            first = min(valid, default=None)
            if first is not None and first >= floor:
                return first
            day += step


def starter_next_due(schedule, now):
    """Return the versioned calendar's first UTC slot strictly after an aware instant."""
    return StarterTrigger(schedule).get_next_fire_time(None, utc(now) + timedelta(microseconds=1))


@dataclass(frozen=True)
class Cadence:
    fingerprint: str
    timezone: str
    trigger: object


def build_cadence(schedule, default_timezone="UTC"):
    """Execution bookkeeping cannot change a created-at-anchored interval phase."""
    version = getattr(schedule, "starter_policy_version", None)
    anchor = utc(schedule.created_at)
    if version is not None:
        trigger = StarterTrigger(schedule)
        first_due = utc(schedule.starter_first_due_at)
        if trigger.get_next_fire_time(None, first_due) != first_due:
            raise ValueError("The accepted first due must be a starter calendar slot")
        identity = {
            "type": schedule.schedule_type,
            "value": schedule.schedule_value,
            "timezone": str(trigger.timezone),
            "incarnation": anchor.isoformat(),
            "starter_policy_version": version,
            "starter_first_due_at": first_due.isoformat(),
        }
        return Cadence(fingerprint(identity), str(trigger.timezone), trigger)
    zone = ZoneInfo(schedule.timezone or default_timezone)
    try:
        kind, options = _parse_schedule(schedule.schedule_type, schedule.schedule_value)
    except InvalidSchedule as invalid:
        # A stored definition the parser refuses runs on its daily fallback; the log names only the row and reason.
        logger.warning("Schedule runs daily: %s (schedule_id=%s)", invalid.reason, schedule.id)
        kind, options = invalid.fallback
    if kind == "interval":
        trigger = IntervalTrigger(start_date=anchor, timezone=zone, **options)
    else:
        trigger_class = RoutineCronTrigger if uses_advanced_cron(schedule) else CronTrigger
        trigger = trigger_class(timezone=zone, **options)
    identity = {
        "type": schedule.schedule_type,
        "value": schedule.schedule_value,
        "timezone": str(zone),
        "anchor": anchor.isoformat() if kind == "interval" else None,
        "incarnation": anchor.isoformat(),
    }
    if getattr(schedule, "advanced_cron", None):
        identity["advanced_cron"] = True
    return Cadence(fingerprint(identity), str(zone), trigger)


def recovery_evidence(storage, schedules):
    """Batch durable fire watermarks and owned activation floors during refresh."""
    owners = {row.id: row for row in schedules}
    if not owners:
        return {}, {}
    latest = (
        select(JobExecution.schedule_id, func.max(JobExecution.scheduled_for).label("due"))
        .where(JobExecution.schedule_id.in_(owners), JobExecution.kind == "schedule_run")
        .group_by(JobExecution.schedule_id)
        .subquery()
    )
    fires = {}
    for row in storage.execute(select(
        JobExecution.schedule_id, JobExecution.workspace_id, JobExecution.scheduled_for,
    ).join(latest, and_(
        JobExecution.schedule_id == latest.c.schedule_id, JobExecution.scheduled_for == latest.c.due,
    ))):
        schedule = owners[row.schedule_id]
        if row.workspace_id == schedule.workspace_id and row.scheduled_for >= schedule.created_at:
            fires[row.schedule_id] = row
    activations = {}
    for schedule_id, workspace_id, incarnation, accepted in storage.execute(
        select(
            RoutineActivationReceipt.schedule_id, RoutineActivationReceipt.workspace_id,
            RoutineActivationReceipt.schedule_created_at, func.max(RoutineActivationReceipt.accepted_at),
        )
        .where(RoutineActivationReceipt.schedule_id.in_(owners))
        .group_by(
            RoutineActivationReceipt.schedule_id, RoutineActivationReceipt.workspace_id,
            RoutineActivationReceipt.schedule_created_at,
        )
    ):
        schedule = owners[schedule_id]
        if workspace_id == schedule.workspace_id and incarnation == schedule.created_at:
            activations[schedule_id] = accepted
    return fires, activations


def history_skip_for(due):
    return and_(
        JobExecution.started_at == due, JobExecution.kind.is_(None), JobExecution.status == "skipped",
        JobExecution.result_json["schedule_skip_code"].as_string().is_not(None),
    )


def skip_entry(schedule, due, code, now, blocking_operation_id=None):
    """The history row of a run that never started. It has no queue kind and no ``scheduled_for`` key."""
    return JobExecution(
        workspace_id=schedule.workspace_id, schedule_id=schedule.id,
        started_at=due, completed_at=now, status="skipped",
        error_message=SCHEDULE_SKIP_REASONS[code], result_json={
            "schedule_created_at": utc(schedule.created_at).isoformat(),
            "schedule_skip_code": code, "blocking_operation_id": blocking_operation_id,
            "metadata": {"triggered_by": "scheduler"},
        },
    )


def recorded_disposition(schedule, due, code):
    """Match a specific skipped outcome for this schedule incarnation and original slot."""
    stamp = JobExecution.result_json["schedule_created_at"].as_string()
    return and_(
        JobExecution.workspace_id == schedule.workspace_id, JobExecution.schedule_id == schedule.id,
        history_skip_for(due), JobExecution.result_json["schedule_skip_code"].as_string() == code,
        # Older schedulers lacked the stamp. A recorded fire must postdate this
        # definition's creation; ordinary schedule deletion removes its old skips.
        or_(stamp == utc(schedule.created_at).isoformat(), and_(stamp.is_(None), due >= utc(schedule.created_at))),
    )


def starter_first_outcomes(storage, schedules):
    """Batch exact first-slot evidence independently of the recurring fire watermark."""
    ids = [row.id for row in schedules if row.starter_policy_version is not None]
    if not ids:
        return {}
    return dict(storage.execute(
        select(Schedule.id, JobExecution.result_json["schedule_skip_code"].as_string())
        .join(JobExecution, and_(
            JobExecution.schedule_id == Schedule.id,
            JobExecution.workspace_id == Schedule.workspace_id,
            or_(
                and_(
                    JobExecution.scheduled_for == Schedule.starter_first_due_at,
                    JobExecution.kind == "schedule_run",
                ),
                history_skip_for(Schedule.starter_first_due_at),
            ),
        ))
        .where(Schedule.id.in_(ids), Schedule.starter_first_due_at >= Schedule.created_at)
        # If both exist, the accepted operation is authoritative.
        .order_by(JobExecution.kind.desc().nulls_first())
    ).tuples().all())


def eligibility_floor(schedule, activation_at=None):
    started = schedule.recovery_start_at or schedule.created_at
    changed = schedule.definition_changed_at or started
    floor = max(utc(schedule.created_at), utc(started), utc(changed))
    # Starter definitions already store the exact acceptance floor. A receipt
    # for an unchanged save must not supersede its outstanding occurrence.
    if getattr(schedule, "starter_policy_version", None) is not None or activation_at is None:
        return floor
    return max(floor, utc(activation_at))


def recoverable_fire(schedule, cadence, now, *, grace_seconds, latest=None, activation_at=None, active_since=None):
    """Coalesce to the latest eligible slot, never to a new admission-time identity.

    A persisted start and current definition/activation floors bound catch-up;
    execution bookkeeping cannot move those eligibility boundaries.
    """
    now = utc(now)
    floor = max(eligibility_floor(schedule, activation_at), now - timedelta(seconds=grace_seconds))
    if active_since is not None:
        floor = max(floor, utc(active_since))
    if isinstance(cadence.trigger, IntervalTrigger):
        # The anchor defines cadence phase; the first run follows one full interval.
        floor = max(floor, utc(cadence.trigger.start_date) + cadence.trigger.interval)
    if isinstance(cadence.trigger, StarterTrigger):
        # The exact first slot has its own uncoalesced dispatch and recovery.
        floor = max(floor, utc(schedule.starter_first_due_at) + timedelta(microseconds=1))
    if latest is not None:
        floor = max(floor, utc(latest.scheduled_for) + timedelta(microseconds=1))
    due, current = None, cadence.trigger.get_next_fire_time(None, floor)
    while current is not None and utc(current) <= now:
        due = utc(current)
        current = cadence.trigger.get_next_fire_time(current, due + timedelta(microseconds=1))
    return due


@dataclass(frozen=True)
class AdmissionResult:
    state: str
    scheduled_for: datetime
    code: str | None = None
    operation_id: int | None = None
    blocking_operation_id: int | None = None

    def to_dict(self):
        value = asdict(self)
        value["scheduled_for"] = self.scheduled_for.isoformat()
        return value


class AdmissionSkipped(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def ineligible_fire(storage, current, expected_cadence, due, default_timezone, revalidate_due):
    if current is None:
        return "schedule_missing"
    if not current.is_enabled:
        return "schedule_disabled"
    starter = getattr(current, "starter_policy_version", None) is not None
    revalidate_due = revalidate_due or starter
    control = read_control(storage, current.workspace_id)
    if control.state != "active":
        return f"workspace_{control.state}"
    if revalidate_due and control.changed_at is not None and due < control.changed_at:
        return "eligibility_changed"
    status = storage.scalar(
        select(SpotifyConnection.status).where(SpotifyConnection.workspace_id == current.workspace_id)
    )
    if not starter and status != ConnectionStatus.OK:
        return "app_broken"
    try:
        cadence = build_cadence(current, default_timezone)
        if cadence.fingerprint != expected_cadence:
            return "cadence_changed"
        if starter and (
            due < utc(current.starter_first_due_at) or cadence.trigger.get_next_fire_time(None, due) != due
        ):
            return "eligibility_changed"
    except (ValueError, ZoneInfoNotFoundError):
        return "invalid_schedule"
    if revalidate_due:
        activation = storage.scalar(select(func.max(RoutineActivationReceipt.accepted_at)).where(
            RoutineActivationReceipt.schedule_id == current.id,
            RoutineActivationReceipt.workspace_id == current.workspace_id,
            RoutineActivationReceipt.schedule_created_at == current.created_at,
        ))
        if due < eligibility_floor(current, activation):
            return "eligibility_changed"
    if starter and due == current.starter_first_due_at and storage.scalar(
        select(JobExecution.id).where(
            JobExecution.schedule_id == current.id, JobExecution.workspace_id == current.workspace_id,
            history_skip_for(due),
        ).limit(1)
    ) is not None:
        return "first_already_settled"
    held = select(JobExecution.id).where(recorded_disposition(current, due, "needs_attention")).limit(1)
    if storage.scalar(held) is not None:
        return "needs_attention"
    return "app_broken" if status != ConnectionStatus.OK else None


def admit_scheduled(
    repository, schedule_id, expected_cadence, scheduled_for, *, default_timezone="UTC", is_leader=lambda: True,
    revalidate_due=False, storage=None, before_insert=None,
):
    """Admit one exact due instant; replay accepted intent before volatile capture.

    There is no Flask request, provider construction or independent domain commit.
    Transient database errors propagate to the controller's bounded retry policy.
    The approved anchor is the only graph member admitted by its own timer. Its admission and
    graph run are recorded in one transaction. A caller can supply that transaction as ``storage``.
    """
    due = utc(scheduled_for)
    if type(schedule_id) is not int or schedule_id < 1 or not isinstance(expected_cadence, str):
        raise ValueError("A scheduled fire requires a schedule identity and cadence")
    if storage is None:
        if not is_leader():  # a retired leader opens no transaction
            return AdmissionResult("skipped", due, code="leadership_lost")
        with repository.scheduled_fire_transaction(schedule_id, due) as owned:
            return admit_scheduled(
                repository, schedule_id, expected_cadence, due, default_timezone=default_timezone,
                is_leader=is_leader, revalidate_due=revalidate_due, storage=owned, before_insert=before_insert,
            )

    from raccoon.services.routine_graph_activation import capture_member
    from raccoon.services.routine_graph_runtime import GraphError, anchor_intent, check_timer, record_anchor

    def require_leader():
        if not is_leader():
            raise AdmissionSkipped("leadership_lost")

    try:
        require_leader()
        # The stable owner of an accepted fire lets enqueue replay it before
        # any fresh definition/state check, including a subsequent Pause.
        owner = storage.scalar(
            select(JobExecution.workspace_id).where(
                JobExecution.schedule_id == schedule_id,
                JobExecution.scheduled_for == due,
            )
        )
        if owner is None:
            owner = storage.scalar(select(Schedule.workspace_id).where(Schedule.id == schedule_id))
        if owner is None:
            raise AdmissionSkipped("schedule_missing")
        try:
            current = storage.get(Schedule, schedule_id)
            graph = None if current is None else check_timer(storage, current, due)
        except GraphError as refused:
            raise AdmissionSkipped(refused.code) from None

        def capture(storage):
            require_leader()
            current = storage.scalar(select(Schedule).where(Schedule.id == schedule_id, Schedule.workspace_id == owner))
            reason = ineligible_fire(storage, current, expected_cadence, due, default_timezone, revalidate_due)
            if reason:
                raise AdmissionSkipped(reason)
            if graph is None:
                command = capture_schedule(storage, owner, schedule_id, triggered_by="scheduler")
            else:  # the approved anchor: the captured command must be the approved revision
                try:
                    command = capture_member(storage, graph, schedule_id)
                except GraphError as refused:
                    raise AdmissionSkipped(refused.code) from None
            require_leader()
            return command.reserved_targets, {"version": 1, "command": command.model_dump(mode="json")}

        intent = anchor_intent(graph, due) if graph is not None else {
            "purpose": "scheduled-fire.v1", "schedule_id": schedule_id, "scheduled_for": due.isoformat(),
        }
        row = repository.enqueue(
            kind="schedule_run",
            workspace_id=owner,
            schedule_id=schedule_id,
            scheduled_for=due,
            intent=intent,
            command_factory=capture,
            storage=storage, before_insert=before_insert,
        )
        if graph is not None:  # an error here aborts the caller's transaction, job included
            record_anchor(storage, graph, due, row.id)
        return AdmissionResult("admitted", due, operation_id=row.id)
    except WorkspaceAdmissionBlocked as blocked:
        return AdmissionResult("skipped", due, code=blocked.code)
    except AdmissionSkipped as skipped:
        return AdmissionResult("skipped", due, code=skipped.code)
    except PlaylistNeedsReview as blocked:
        return AdmissionResult("skipped", due, code="needs_attention", blocking_operation_id=blocked.operation_id)
    except BusyOperation as busy:
        return AdmissionResult("skipped", due, code="busy", blocking_operation_id=busy.operation_id)
    except RequestKeyConflict:
        return AdmissionResult("skipped", due, code="fire_conflict")
    except OutstandingOperationLimit as error:
        return AdmissionResult("skipped", due, code=error.code)
    except GraphError:
        raise
    except (CaptureNotFound, CaptureRejected, ValidationError, ValueError, ZoneInfoNotFoundError):
        return AdmissionResult("skipped", due, code="invalid_schedule")
