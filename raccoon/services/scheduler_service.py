"""
Scheduler service for CRUD operations on Schedule models.

Handles creating, reading, updating, and deleting scheduled job
configurations. The worker admits due runs into the durable operation queue.
"""

import logging
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import defer

from raccoon.enums import ActivityType, ScheduleType
from raccoon.models.activity_feed import WorkspaceFeedEvent, delete_feed_sources
from raccoon.models.db import ActivityLog, DeferredScheduleFire, JobExecution, PlaylistSnapshot, Schedule, db
from raccoon.models.routine_graph import RoutineGraphMember
from raccoon.models.routine_slot_fact import RoutineSlotFact
from raccoon.services import signed_digest
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.base import commit_failure, get_owned_entity, public_error, safe_commit
from raccoon.services.connection_incidents import record_enabled_routine
from raccoon.services.execution_result_service import operation_available, run_outcome
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.playlist_lock import playlist_configuration_lock, playlist_lock
from raccoon.services.routine_policy import (
    RoutinePolicyError,
    check_routine_definition_edit,
    check_routine_write,
)
from raccoon.services.schedule_utils import DEFINITION_COLUMNS, schedule_revision
from raccoon.services.workspace_control import lock_control

logger = logging.getLogger(__name__)
LOCK_WAIT_S = 2.0
DELETE_PURPOSE = "shuffify.routine.delete.v1"
DELETE_AGE_S = 10 * 60
CLOSE_PURPOSE = "raccoon.routine.links.close.v1"
# What a deletion does to the routines linked with the deleted one.
CONTINUE, DELETE_ALL = "continue", "delete_all"
LINKED_RUN_MESSAGE = (
    "These routines are running right now. Try again when they are done. You can follow the run in Activity."
)


# Claims rewrite started_at. Use the original admission instant for queued runs
# and the due instant for history-only skips, including skips recorded late.
EXECUTION_TIME = func.coalesce(JobExecution.admitted_at, JobExecution.started_at)
EXECUTION_ORDER = (EXECUTION_TIME.desc(), JobExecution.id.desc())


def routine_origin(row, command_origin, recorded_origin=None):
    """Use the admission decision, or the scheduler's recorded history-only skip."""
    if row.scheduled_for is not None or command_origin == "scheduler":
        return "scheduler"
    if recorded_origin == "scheduler" and not row.kind and row.status == "skipped":
        return "scheduler"
    return "manual" if command_origin == "manual" else None


def routine_history_facts(row):
    command = row.payload.get("command") if isinstance(row.payload, dict) else None
    result = row.result_json if isinstance(row.result_json, dict) else {}
    metadata = result.get("metadata")
    origin = routine_origin(row, command.get("triggered_by") if isinstance(command, dict) else None,
                            metadata.get("triggered_by") if isinstance(metadata, dict) else None)
    return origin, result.get("schedule_skip_code")


def _web_history_item(row):
    origin, _ = routine_history_facts(row)
    return {**row.to_dict(), "triggered_by": origin, "operation_available": operation_available(row),
            "outcome": run_outcome(row.state, row.status)}


class ScheduleError(Exception):
    """Base exception for schedule operations."""

    pass


class ScheduleNotFoundError(ScheduleError):
    """Raised when a schedule is not found."""

    pass


class ScheduleReviewChanged(ScheduleError):
    """The definition, incarnation or approval changed since the owner reviewed it."""


class ScheduleBusyError(ScheduleError):
    """The target lock could not be acquired before a legacy mutation."""

    pass


class LinkedRunUnderWay(ScheduleBusyError):
    """The linked routines have an open run whose remaining steps this change would drop."""

    def __init__(self):
        super().__init__(LINKED_RUN_MESSAGE)


@contextmanager
def _locked_exact_schedule(schedule_id, workspace_id, *, destination=None, execution=False):
    """Re-read an owned row under its target lock before a legacy mutation.

    A target move locks both playlists in stable order. Definition edits take
    execution locks before configuration locks so an active runner cannot
    observe options changing between its transaction boundaries. If another writer moved
    the row between the initial lookup and lock acquisition, fail rather than
    mutating it under the wrong target's lock.
    """
    initial = SchedulerService.get_schedule(schedule_id, workspace_id)
    original_target = initial.target_playlist_id
    lock_target = original_target or f"unbound-schedule:{schedule_id}"
    targets = sorted({lock_target, destination or lock_target})
    with ExitStack() as stack:
        if execution:
            for target in targets:
                acquired = stack.enter_context(playlist_lock(target, timeout_s=LOCK_WAIT_S))
                if not acquired:
                    raise public_error(ScheduleBusyError, "A routine is using this playlist. Try again.")
        for target in targets:
            acquired = stack.enter_context(playlist_configuration_lock(target, timeout_s=LOCK_WAIT_S))
            if not acquired:
                raise public_error(ScheduleBusyError, "A routine is using this playlist. Try again.")
        db.session.expire_all()
        schedule = SchedulerService.get_schedule(schedule_id, workspace_id)
        if schedule.target_playlist_id != original_target:
            raise public_error(ScheduleReviewChanged, "Schedule changed while it was being updated. Try again.")
        yield schedule


def deletion_facts(schedule, membership):
    """Bind the list confirmation to the exact row and approved graph, even if an ID is reused."""
    return {
        "workspace_id": schedule.workspace_id, "schedule_id": schedule.id,
        "created_at": schedule.created_at.isoformat(), "expected_revision": schedule_revision(schedule),
        "graph": membership,
    }


def closing_facts(facts, approves):
    """Bind the repair to what every linked routine does now, because confirming it approves exactly that."""
    return {**facts, "approves": sorted([node, approval] for node, approval in approves.items())}


def _check_review(schedule, purpose, review, *, approves=None):
    """The owner confirmed this routine, as it is now, together with the routines linked with it now."""
    from raccoon.services.routine_graph_registration import schedule_membership

    db.session.refresh(schedule, with_for_update=True)
    facts = deletion_facts(schedule, schedule_membership(db.session, schedule, lock=True))
    if approves is not None:
        facts = closing_facts(facts, approves)
    if (facts["expected_revision"] != review["expected_revision"] or signed_digest.verify(
            purpose, facts, review["intent"], max_age_s=DELETE_AGE_S)):
        raise ScheduleReviewChanged()


def stage_reviewed_delete(schedule, *, receipt=None):
    """Both owner paths record the deletion in the same transaction as the effect."""
    stage_delete(schedule)
    metadata = {"schedule_id": schedule.id}
    if receipt:
        metadata["delete_receipt"] = receipt
    ActivityLogService.log(
        workspace_id=schedule.workspace_id, activity_type=ActivityType.SCHEDULE_DELETE,
        description=f"Deleted schedule {schedule.id}", metadata=metadata, commit=False,
    )


def stage_linked_delete(schedule, *, linked=CONTINUE, receipt=None, reviewed=True, renew=()):
    """Delete a routine, and let the ones linked with it go on or delete them too. Returns the deleted IDs.

    The caller has the workspace lock, taken before any routine's row as every start of a run does it. ``renew``
    names the nodes that matched their approval until this same transaction removed a source of all of them.
    """
    from raccoon.services.routine_graph_closing import approvals, close_over, run_under_way
    from raccoon.services.routine_graph_registration import linked_graph, linked_schedules

    graph, now = linked_graph(db.session, schedule), datetime.now(timezone.utc)
    rows = [schedule]
    if graph is not None and linked == DELETE_ALL:
        rows = linked_schedules(db.session, graph)
        if {row.target_playlist_id for row in rows} != {schedule.target_playlist_id}:
            raise ScheduleReviewChanged()  # only this playlist is locked, and all links are made on one
    elif graph is not None and run_under_way(db.session, graph, now):
        raise LinkedRunUnderWay()
    deleted = [row.id for row in rows]
    for row in rows:
        if reviewed:
            stage_reviewed_delete(row, receipt=receipt if row is schedule else None)
        else:
            stage_delete(row)
    if graph is not None and linked != DELETE_ALL:
        db.session.flush()
        close_over(db.session, graph, now, approvals(db.session, graph, renew) if renew else None)
    return deleted


def stage_delete(schedule):
    """Delete under the caller's execution and configuration locks, leaving commit to the caller."""
    schedule_id, workspace_id = schedule.id, schedule.workspace_id
    # Admission locks the parent before recording or removing a busy slot.
    db.session.refresh(schedule, with_for_update=True)
    DeferredScheduleFire.query.filter_by(schedule_id=schedule_id).delete(synchronize_session=False)
    # Saved playlists outlive the execution history. Clear only links
    # to this schedule's executions before deleting those rows.
    legacy = and_(JobExecution.kind.is_(None), JobExecution.starter_outcome_version.is_(None))
    execution_ids = db.select(JobExecution.id).where(
        JobExecution.schedule_id == schedule_id, JobExecution.workspace_id == workspace_id, legacy,
    )
    if db.session.get_bind().dialect.name == "sqlite":
        # SQLite dev databases can have foreign keys disabled; a bulk
        # delete also bypasses ORM callbacks. Expire both links and history.
        RoutineGraphMember.query.filter_by(schedule_id=schedule_id).delete(synchronize_session=False)
        RoutineSlotFact.query.filter(
            RoutineSlotFact.workspace_id == workspace_id, RoutineSlotFact.id.in_(execution_ids),
        ).delete(synchronize_session=False)
        source = WorkspaceFeedEvent.__table__.c.execution_id.in_(execution_ids)
        delete_feed_sources(db.session.connection(), workspace_id, source)
    PlaylistSnapshot.query.filter(
        PlaylistSnapshot.job_execution_id.in_(execution_ids)
    ).update({PlaylistSnapshot.job_execution_id: None}, synchronize_session="fetch")
    JobExecution.query.filter_by(schedule_id=schedule_id).filter(
        or_(JobExecution.kind.is_not(None), JobExecution.starter_outcome_version.is_not(None),
            JobExecution.workspace_id != workspace_id),
    ).update({JobExecution.schedule_id: None}, synchronize_session="fetch")
    JobExecution.query.filter_by(schedule_id=schedule_id).filter(
        legacy, JobExecution.workspace_id == workspace_id,
    ).delete(synchronize_session="fetch")
    db.session.delete(schedule)


class SchedulerService:
    """Service for managing scheduled job configurations."""

    @staticmethod
    def get_workspace_schedules(workspace_id: int) -> List[Schedule]:
        """Get all schedules for a workspace."""
        schedules = (
            Schedule.query.filter_by(workspace_id=workspace_id)
            .order_by(Schedule.created_at.desc())
            .all()
        )
        logger.debug(
            f"Retrieved {len(schedules)} schedules "
            f"for workspace {workspace_id}"
        )
        return schedules

    @staticmethod
    def count_enabled_schedules(workspace_id: int) -> int:
        """How many of the workspace's schedules are enabled: all of them paused while its Spotify app can't act."""
        return Schedule.query.filter_by(workspace_id=workspace_id, is_enabled=True).count()

    @staticmethod
    def get_schedule(
        schedule_id: int, workspace_id: int
    ) -> Schedule:
        """
        Get a single schedule, verifying ownership.

        Raises:
            ScheduleNotFoundError: If not found or wrong workspace.
        """
        return get_owned_entity(
            Schedule, schedule_id, workspace_id,
            ScheduleNotFoundError,
        )

    @staticmethod
    def create_schedule(
        workspace_id: int,
        job_type: str,
        target_playlist_id: str,
        target_playlist_name: str,
        schedule_type: str,
        schedule_value: str,
        source_playlist_ids: Optional[List[str]] = None,
        algorithm_name: Optional[str] = None,
        algorithm_params: Optional[Dict[str, Any]] = None,
        timezone: Optional[str] = None,
        *,
        advanced_cron: bool = True,
    ) -> Schedule:
        """
        Save a schedule and request a worker refresh.

        Transactional definition notifications are always published;
        registration is reported separately from worker memory.

        Raises:
            ScheduleError: If creation fails.
        """
        with playlist_configuration_lock(target_playlist_id, timeout_s=LOCK_WAIT_S) as acquired:
            if not acquired:
                raise public_error(ScheduleBusyError, "A routine is using this playlist. Try again.")
            broken_grant = check_routine_write(workspace_id, target_playlist_id, schedule_type, schedule_value)
            schedule = Schedule(
                workspace_id=workspace_id,
                job_type=job_type,
                target_playlist_id=target_playlist_id,
                target_playlist_name=target_playlist_name,
                source_playlist_ids=source_playlist_ids or [],
                algorithm_name=algorithm_name,
                algorithm_params=algorithm_params or {},
                schedule_type=schedule_type,
                schedule_value=schedule_value,
                timezone=timezone,
                advanced_cron=True if schedule_type == ScheduleType.CRON and advanced_cron else None,
                is_enabled=True,
            )

            db.session.add(schedule)
            record_enabled_routine(db.session, broken_grant)
            safe_commit(
                f"create schedule for workspace {workspace_id}: "
                f"{job_type} on {target_playlist_name}",
                ScheduleError,
            )
            SchedulerService._sync_apscheduler_job(schedule)
        return schedule

    @staticmethod
    def update_schedule(
        schedule_id: int,
        workspace_id: int,
        **kwargs,
    ) -> Schedule:
        """
        Update an existing schedule.

        Only provided keyword arguments in the allowed set
        are updated.

        Raises:
            ScheduleNotFoundError: If not found.
            ScheduleError: If update fails.
        """
        allowed_fields = {*DEFINITION_COLUMNS, "is_enabled"}
        # A state-only Pause/Resume must remain available while a runner owns
        # the execution lock. All definition edits still wait for that runner.
        definition_edit = (set(kwargs) & allowed_fields) != {"is_enabled"}

        with _locked_exact_schedule(
            schedule_id, workspace_id, destination=kwargs.get("target_playlist_id"),
            execution=definition_edit,
        ) as schedule:
            if schedule.starter_policy_version and definition_edit:
                raise public_error(ScheduleError, "Review and save this starter in routine setup.")
            target = kwargs.get("target_playlist_id", schedule.target_playlist_id)
            if kwargs.get("is_enabled") and not target:
                raise public_error(ScheduleError, "Choose a Spotify target before enabling this routine.")
            if target and (definition_edit or kwargs.get("is_enabled")):
                broken_grant = check_routine_write(workspace_id, target,
                                    kwargs.get("schedule_type", schedule.schedule_type),
                                    kwargs.get("schedule_value", schedule.schedule_value), existing_id=schedule_id,
                                    definition_edit=definition_edit)
            elif definition_edit and schedule.target_playlist_id:
                # Clearing the target skips normal target policy but still edits the graph's saved definition.
                lock_control(db.session, workspace_id)
                try:
                    check_routine_definition_edit(db.session, workspace_id, schedule_id)
                except RoutinePolicyError:
                    db.session.rollback()
                    raise
            for key, value in kwargs.items():
                if key in allowed_fields:
                    setattr(schedule, key, value)

            if kwargs.get("is_enabled"):
                record_enabled_routine(db.session, broken_grant)

            if "schedule_value" in kwargs or "schedule_type" in kwargs:
                # Raw cron edits are advanced unless the caller identifies a preset.
                schedule.advanced_cron = (
                    True if schedule.schedule_type == ScheduleType.CRON and kwargs.get("advanced_cron", True) else None
                )
            safe_commit(
                f"update schedule {schedule_id}",
                ScheduleError,
            )
            SchedulerService._sync_apscheduler_job(schedule)
        return schedule

    @staticmethod
    def delete_schedule(
        schedule_id: int, workspace_id: int, *, review=None, renew=()
    ) -> None:
        """
        Delete a schedule and legacy history, retaining durable receipts and snapshots.

        Raises:
            ScheduleNotFoundError: If not found.
            ScheduleError: If deletion fails.
        """
        if review is None:
            return SchedulerService._delete_once(schedule_id, workspace_id, review=None, receipt=None, renew=renew)
        try:
            receipt = fingerprint({"schedule_id": schedule_id, **review})
        except (TypeError, ValueError):
            raise ScheduleReviewChanged() from None
        recorded = select(ActivityLog.id).where(
            ActivityLog.workspace_id == workspace_id, ActivityLog.activity_type == ActivityType.SCHEDULE_DELETE,
            ActivityLog.metadata_json["delete_receipt"].as_string() == receipt,
        ).limit(1)
        if db.session.scalar(recorded) is not None:
            return
        try:
            SchedulerService._delete_once(
                schedule_id, workspace_id, review=review, receipt=receipt, linked=review.get("linked", CONTINUE))
        except (ScheduleNotFoundError, ScheduleReviewChanged, ScheduleBusyError):
            # An identical confirmation may have committed while this request waited for its
            # target lock. Recover only that exact workspace receipt, never infer it from absence.
            if db.session.scalar(recorded) is None:
                raise

    @staticmethod
    def _delete_once(schedule_id, workspace_id, *, review, receipt, linked=CONTINUE, renew=()):
        with _locked_exact_schedule(schedule_id, workspace_id, execution=True) as schedule:
            lock_control(db.session, workspace_id)
            if review is not None:
                _check_review(schedule, DELETE_PURPOSE, review)
            try:
                # Internal maintenance (e.g. unwatching the last source) has no browser confirmation.
                deleted = stage_linked_delete(
                    schedule, linked=linked, receipt=receipt, reviewed=review is not None, renew=renew)
                # Bulk UPDATE/DELETE execute immediately, so the transaction guard
                # must include them as well as the final commit.
                db.session.commit()
            except ScheduleError:
                db.session.rollback()
                raise
            except Exception as error:
                db.session.rollback()
                logger.error(
                    "Failed to delete schedule %s (%s)",
                    schedule_id, type(error).__name__,
                )
                raise commit_failure(
                    ScheduleError, f"delete schedule {schedule_id}"
                ) from error

            logger.info("Success: delete schedule %s", schedule_id)
            # Remove the worker registration only after the DB delete commits, so a
            # failed delete never orphans a schedule row with no running job.
            for ident in deleted:
                SchedulerService._remove_apscheduler_job(ident)

    @staticmethod
    def close_links(schedule_id, workspace_id, review):
        """Let linked routines go on that stopped because one was deleted or changed, approved as they are now."""
        from raccoon.services.routine_graph_closing import approvals, close_over, run_under_way
        from raccoon.services.routine_graph_registration import linked_graph

        with _locked_exact_schedule(schedule_id, workspace_id) as schedule:
            try:
                lock_control(db.session, workspace_id)
                graph, now = linked_graph(db.session, schedule), datetime.now(timezone.utc)
                if graph is None:
                    raise ScheduleReviewChanged()
                # Read once: what the confirmation is compared with is what gets approved.
                approved = approvals(db.session, graph)
                _check_review(schedule, CLOSE_PURPOSE, review, approves=approved)
                if run_under_way(db.session, graph, now):
                    raise LinkedRunUnderWay()
                close_over(db.session, graph, now, approved)
                ActivityLogService.log(
                    workspace_id=workspace_id, activity_type=ActivityType.SCHEDULE_UPDATE,
                    description="Linked routines go on as they are now", metadata={"schedule_id": schedule_id},
                    commit=False,
                )
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise

    @staticmethod
    def get_execution_history(
        schedule_id: int, workspace_id: int, limit: int = 10
    ) -> List[Dict[str, Any]]:
        """Get recent execution history for a schedule."""
        from raccoon.services.operations.commands.routine_capture import CaptureNotFound
        from raccoon.services.routine_problems import held_playlist, waits_for_review

        # Verify ownership
        SchedulerService.get_schedule(schedule_id, workspace_id)

        executions = (
            JobExecution.query.filter_by(
                schedule_id=schedule_id, workspace_id=workspace_id
            )
            .options(defer(JobExecution.journal))
            .order_by(*EXECUTION_ORDER)
            .limit(limit)
            .all()
        )

        history = [_web_history_item(ex) for ex in executions]
        waiting = next((item for item, ex in zip(history, executions, strict=True) if waits_for_review(ex)), None)
        if waiting is not None:
            try:
                held = held_playlist(db.session, workspace_id, schedule_id)
            except (CaptureNotFound, ValueError):  # the routine's saved settings cannot be read
                held = None
            if held is not None:
                waiting["held_playlist_id"] = held
        return history

    @staticmethod
    def get_latest_executions(
        workspace_id: int, playlist_id: Optional[str] = None, *, project=_web_history_item
    ) -> Dict[int, Optional[Dict[str, Any]]]:
        """Return one latest exact execution, or None, for every owned routine.

        Ranking occurs in SQL, so a management page does not materialize each
        routine's full history or issue a history query for every card.
        """
        owned = db.select(Schedule.id).where(Schedule.workspace_id == workspace_id)
        if playlist_id is not None:
            owned = owned.where(Schedule.target_playlist_id == playlist_id)
        schedule_ids = list(db.session.scalars(owned))
        latest = {schedule_id: None for schedule_id in schedule_ids}
        if not schedule_ids:
            return latest
        ranked = (
            db.select(
                JobExecution.id.label("execution_id"),
                JobExecution.schedule_id.label("schedule_id"),
                func.row_number().over(
                    partition_by=JobExecution.schedule_id,
                    order_by=EXECUTION_ORDER,
                ).label("position"),
            )
            .where(JobExecution.schedule_id.in_(schedule_ids), JobExecution.workspace_id == workspace_id)
            .subquery()
        )
        rows = db.session.scalars(
            db.select(JobExecution)
            .options(defer(JobExecution.journal))
            .join(ranked, ranked.c.execution_id == JobExecution.id)
            .where(ranked.c.position == 1)
        )
        for row in rows:
            latest[row.schedule_id] = project(row)
        return latest

    @staticmethod
    def _sync_apscheduler_job(schedule) -> None:
        """Request a worker refresh after the committed state change.

        This hint never claims registration succeeded. Transactional database
        notifications and reconnect refresh cover an unavailable private listener.
        """
        try:
            from raccoon.scheduler import (
                add_job_for_schedule,
                remove_job_for_schedule,
            )

            if schedule.is_enabled:
                add_job_for_schedule(schedule)
            else:
                remove_job_for_schedule(schedule.id)
        except Exception as error:
            logger.warning(
                "Worker scheduler refresh unavailable for schedule %s (%s)",
                getattr(schedule, "id", "?"),
                type(error).__name__,
            )

    @staticmethod
    def _remove_apscheduler_job(schedule_id: int) -> None:
        """Request a worker refresh after deletion (best-effort)."""
        try:
            from raccoon.scheduler import remove_job_for_schedule

            remove_job_for_schedule(schedule_id)
        except Exception as error:
            logger.warning(
                "Worker scheduler removal hint unavailable for schedule %s (%s)",
                schedule_id,
                type(error).__name__,
            )
