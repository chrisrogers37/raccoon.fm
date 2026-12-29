"""Which runs of a routine went wrong, for the Activity email and the Library alike."""

from sqlalchemy import and_, case, func, null, or_, select
from sqlalchemy.orm import aliased

from raccoon.models.db import JobExecution, Schedule
from raccoon.models.routine_graph import RoutineGraph
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.execution_result_service import GRAPH_SKIP_REASONS
from raccoon.services.scheduler_service import EXECUTION_TIME

# Why a scheduled run never started: what waits for somebody, and what usually passes by itself. A broken connection
# has its own mail, and pausing or changing a routine records no skip, unless it stops others that are linked to it.
_WAITING_SKIPS = ("invalid_schedule", "needs_attention")
_PASSING_SKIPS = ("busy", "misfire", "fire_conflict", "outstanding_operation_limit")
# How a queued run ends when its routine was paused or changed before the worker took it.
_OWNER_STOPS = ("schedule_disabled", "configuration_changed", "review_changed")
NEVER_STARTED = and_(JobExecution.kind.is_(None), JobExecution.status == "skipped")
_SKIP_CODE = JobExecution.result_json["schedule_skip_code"].as_string()
RUN_KIND = case(
    (and_(NEVER_STARTED, _SKIP_CODE.in_(_PASSING_SKIPS)), "passing"),
    (and_(NEVER_STARTED, _SKIP_CODE.in_(_WAITING_SKIPS)), "lasting"),
    (and_(NEVER_STARTED, _SKIP_CODE.in_(tuple(GRAPH_SKIP_REASONS)), select(RoutineGraph.id).where(
        RoutineGraph.workspace_id == JobExecution.workspace_id, RoutineGraph.anchor_id == JobExecution.schedule_id,
    ).exists()), "stopped"),
    # A closed Drip gate, a run canceled while queued, and one whose routine was paused or changed while queued.
    (or_(JobExecution.status == "skipped", Slot.outcome == "admitted",
         and_(Slot.reason.in_(_OWNER_STOPS), Schedule.definition_changed_at > EXECUTION_TIME)), null()),
    (or_(Slot.outcome == "partial", JobExecution.status.in_(("failed", "failed_rolled_back"))), "lasting"),
    (JobExecution.status == "success", "good"),
)
PROBLEMS = ("lasting", "passing", "stopped")


def routine_runs(workspace_id, *columns):
    """Select from every run of this workspace's routines. A run started by hand has no slot."""
    return select(*columns).select_from(JobExecution).outerjoin(Slot, Slot.id == JobExecution.id).outerjoin(
        Schedule, Schedule.id == JobExecution.schedule_id,
    ).where(JobExecution.workspace_id == workspace_id, or_(JobExecution.kind == "schedule_run", NEVER_STARTED))


def held_playlist(storage, workspace_id, schedule_id):
    """The first playlist of this routine where an earlier change waits for a decision now, else None."""
    from raccoon.services.operations.commands.routine_capture import capture_schedule
    from raccoon.services.operations.repository import OperationRepository

    command, repository = capture_schedule(storage, workspace_id, schedule_id), OperationRepository()
    return next((target for target in command.reserved_targets
                 if repository._unresolved_attention(storage, workspace_id, [target]) is not None), None)


def waits_for_review(run):
    """Whether this run left a playlist held, or was skipped because one was."""
    result = run.result_json if isinstance(run.result_json, dict) else {}
    return run.state == "needs_attention" or result.get("schedule_skip_code") == "needs_attention"


def problem_routines(storage, workspace_id):
    """IDs of the switched-on routines whose newest scheduled run went wrong.

    As for the email, a good run, also by hand, and a change to the routine start anew, and a run that never started
    for a reason that is no problem of this routine says nothing about the one before it. A routine that waits for a
    held playlist is named until somebody has decided.
    """
    from raccoon.services.operations.commands.routine_capture import CaptureNotFound

    # One short read of the slot index for each routine, however long its history is.
    newest = select(Slot.id).join(JobExecution, JobExecution.id == Slot.id).where(
        Slot.workspace_id == Schedule.workspace_id, Slot.schedule_id == Schedule.id,
        JobExecution.status.not_in(("queued", "running")),
        or_(JobExecution.kind.is_not(None), RUN_KIND.is_not(None)),
    ).order_by(Slot.due.desc(), Slot.accepted.desc(), Slot.id.desc()).limit(1).correlate(Schedule).scalar_subquery()
    ended = [run_id for run_id in storage.scalars(select(newest).select_from(Schedule).where(
        Schedule.workspace_id == workspace_id, Schedule.is_enabled.is_(True),
    )) if run_id is not None]
    by_hand = aliased(JobExecution)
    good_since = select(by_hand.id).where(
        by_hand.schedule_id == JobExecution.schedule_id, by_hand.scheduled_for.is_(None),
        by_hand.kind == "schedule_run", by_hand.status == "success",
        func.coalesce(by_hand.admitted_at, by_hand.started_at) > EXECUTION_TIME,
    ).exists()
    runs = storage.execute(routine_runs(
        workspace_id, JobExecution.schedule_id, JobExecution.state, JobExecution.result_json,
    ).where(
        JobExecution.id.in_(ended), RUN_KIND.in_(PROBLEMS), ~good_since,
        or_(Schedule.definition_changed_at.is_(None), EXECUTION_TIME > Schedule.definition_changed_at),
    ).order_by(JobExecution.schedule_id))
    problems = []
    for run in runs:
        try:
            settled = waits_for_review(run) and held_playlist(storage, workspace_id, run.schedule_id) is None
        except (CaptureNotFound, ValueError):  # its saved settings cannot be read, so nothing says that it is settled
            settled = False
        if not settled:
            problems.append(run.schedule_id)
    return problems
