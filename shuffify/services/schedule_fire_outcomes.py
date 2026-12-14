"""Persist observed scheduler outcomes under the same fire lock as queue admission."""

from datetime import timedelta

from sqlalchemy import select

from shuffify.models.db import DeferredScheduleFire, JobExecution, Schedule, SpotifyConnection
from shuffify.models.routine_graph import RoutineGraphRun
from shuffify.services.execution_result_service import SCHEDULE_SKIP_REASONS
from shuffify.services.routine_graph_activation import GraphError
from shuffify.services.routine_graph_runtime import check_timer, record_anchor, skip_anchor
from shuffify.services.scheduled_admission import (
    GRACE_SECONDS,
    AdmissionResult,
    AdmissionSkipped,
    admit_scheduled,
    history_skip_for,
    ineligible_fire,
    recorded_disposition,
    utc,
)
from shuffify.services.starter_policy import STARTER_POLICY_VERSION
from shuffify.services.starter_provenance import STARTER_OUTCOME_VERSION, starter_incarnation
from shuffify.services.workspace_control import require_current_grant, require_retained_grant
from shuffify.spotify.dispatch_guard import SpotifyDispatchBlocked


def _record_skip(storage, schedule, due, result, now, *, had_waiter):
    # A history row has no queue kind or scheduled_for key. A conflicting command
    # keeps its own identity, and a later successful admission can still replay.
    # An earlier capacity skip does not account for a later hold or a waiter
    # reaching its deadline. Keep each actual terminal disposition once.
    previous = history_skip_for(due)
    if result.code in ("needs_attention", "busy") or (had_waiter and result.code == "misfire"):
        previous = recorded_disposition(schedule, due, result.code)
    already_recorded = storage.scalar(select(JobExecution.id).where(
        JobExecution.schedule_id == schedule.id, JobExecution.workspace_id == schedule.workspace_id,
        previous,
    ).limit(1))
    if already_recorded is not None:
        return
    row = JobExecution(
        workspace_id=schedule.workspace_id, schedule_id=schedule.id,
        started_at=due, completed_at=now, status="skipped",
        error_message=SCHEDULE_SKIP_REASONS[result.code], result_json={
            "schedule_created_at": utc(schedule.created_at).isoformat(),
            "schedule_skip_code": result.code, "blocking_operation_id": result.blocking_operation_id,
            "metadata": {"triggered_by": "scheduler"},
        },
    )
    if schedule.starter_policy_version == STARTER_POLICY_VERSION:
        grant = storage.execute(select(
            SpotifyConnection.id, SpotifyConnection.credential_generation, SpotifyConnection.control_generation,
        ).where(SpotifyConnection.workspace_id == schedule.workspace_id)).one_or_none()
        if grant is None:
            return
        authorize = require_retained_grant if result.code == "app_broken" else require_current_grant
        try:
            authorize(*grant, storage=storage, workspace_id=schedule.workspace_id)
        except SpotifyDispatchBlocked:
            return
        row.control_generation = grant.control_generation
        row.starter_outcome_version = STARTER_OUTCOME_VERSION
        row.starter_outcome = "skipped"
        row.starter_incarnation = starter_incarnation(schedule.id, schedule.created_at)
        row.payload = {"version": 1, "command": {"triggered_by": "scheduler", "starter_attribution": {
            "policy_version": schedule.starter_policy_version,
            "schedule_id": schedule.id,
            "schedule_created_at": utc(schedule.created_at).isoformat(),
            "target_label": schedule.target_playlist_name or schedule.target_playlist_id,
            "timezone": schedule.timezone,
        }}}
    storage.add(row)


def process_scheduled_fire(repository, schedule_id, expected_cadence, scheduled_for, *, clock, is_leader,
                           default_timezone, revalidate_due=True, retry=False, history_only=False):
    due = utc(scheduled_for)
    deadline = due + timedelta(seconds=GRACE_SECONDS)

    def guard():
        if not is_leader():
            raise AdmissionSkipped("leadership_lost")
        if history_only or utc(clock()) > deadline:
            raise AdmissionSkipped("misfire")

    with repository.scheduled_fire_transaction(schedule_id, due) as storage:
        if not is_leader():
            return AdmissionResult("skipped", due, code="leadership_lost")
        # All history/deferral writers, including deletion, lock the parent first.
        schedule = storage.scalar(select(Schedule).where(Schedule.id == schedule_id).with_for_update(read=True))
        pending = storage.get(DeferredScheduleFire, (schedule_id, due))
        if retry and (pending is None or pending.cadence != expected_cadence):
            return AdmissionResult("skipped", due, code="retry_finished")
        accepted = storage.scalar(select(JobExecution.id).where(
            JobExecution.schedule_id == schedule_id, JobExecution.scheduled_for == due,
        ))
        if schedule is None and accepted is None:
            result = AdmissionResult("skipped", due, code="schedule_missing")
        elif accepted is None and (history_only or utc(clock()) > deadline):
            # This path bypasses admit_scheduled, so a graph timer is guarded here too.
            result = AdmissionResult("skipped", due, code="misfire")
            try:
                check_timer(storage, schedule, due)
            except GraphError as refused:
                result = AdmissionResult("skipped", due, code=refused.code)
        else:
            result = admit_scheduled(
                repository, schedule_id, expected_cadence, due, default_timezone=default_timezone,
                is_leader=is_leader, revalidate_due=revalidate_due, storage=storage, before_insert=guard,
            )
        if result.code == "leadership_lost":
            return result
        # Capacity, expiry and a conflicting fire key can bypass command capture.
        if result.code in {"outstanding_operation_limit", "misfire", "fire_conflict"}:
            reason = ineligible_fire(storage, schedule, expected_cadence, due, default_timezone, revalidate_due)
            if reason:
                result = AdmissionResult("skipped", due, code=reason)
        if result.code in SCHEDULE_SKIP_REASONS and schedule is not None:
            if result.code == "misfire" and pending is not None:
                # A release before the deadline followed by scheduler downtime
                # is a missed retry window, rather than a playlist still in use.
                blocker = storage.execute(select(JobExecution.id, JobExecution.completed_at).where(
                    JobExecution.id == pending.blocking_operation_id,
                )).one_or_none()
                if blocker is not None and (blocker.completed_at is None or blocker.completed_at > deadline):
                    result = AdmissionResult("skipped", due, code="busy", blocking_operation_id=blocker.id)
            elif result.code == "busy" and not history_only and utc(clock()) <= deadline:
                result = AdmissionResult("deferred", due, code="busy",
                                         blocking_operation_id=result.blocking_operation_id)

        if (pending is not None and pending.cadence == expected_cadence
                and result.code == "outstanding_operation_limit" and not history_only and utc(clock()) <= deadline
                and pending.blocking_operation_id is not None):
            # Full capacity takes nothing from an anchor already waiting in its run: keep that
            # deferral, and its blocker and deadline, rather than ending the slot.
            try:
                held = check_timer(storage, schedule, due)
            except GraphError:
                held = None
            if held is not None and storage.scalar(select(RoutineGraphRun.id).where(
                RoutineGraphRun.graph_id == held.id, RoutineGraphRun.scheduled_for == due,
            )) is not None:
                result = AdmissionResult("deferred", due, code="busy",
                                         blocking_operation_id=pending.blocking_operation_id)

        if not is_leader():
            storage.rollback()
            return AdmissionResult("skipped", due, code="leadership_lost")
        if result.state == "deferred":
            if pending is None:
                storage.add(DeferredScheduleFire(
                    schedule_id=schedule_id, scheduled_for=due, cadence=expected_cadence,
                    blocking_operation_id=result.blocking_operation_id,
                ))
            else:
                pending.cadence = expected_cadence
                pending.blocking_operation_id = result.blocking_operation_id
            try:  # a busy approved anchor lets the graph's other roots start before its retry
                graph = check_timer(storage, schedule, due)
            except GraphError:
                graph = None
            if graph is not None:
                record_anchor(storage, graph, due)
        else:
            if result.code in SCHEDULE_SKIP_REASONS and schedule is not None and (
                result.code != "app_broken"
                or (schedule.starter_policy_version is not None and due == schedule.starter_first_due_at)
            ):
                _record_skip(storage, schedule, due, result, utc(clock()), had_waiter=pending is not None)
            if pending is not None and pending.cadence == expected_cadence:
                if result.state == "skipped":
                    skip_anchor(storage, schedule_id, due, result.code)
                storage.delete(pending)
        # Flush can itself wait on a row lock. A retired generation must leave
        # both queue admission and the pending/history transition to its successor.
        storage.flush()
        if not is_leader():
            storage.rollback()
            return AdmissionResult("skipped", due, code="leadership_lost")
        return result
