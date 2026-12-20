"""Bounded lookups of scheduler-stamped proof on the original execution."""

from sqlalchemy import String, column, func, select, values
from sqlalchemy.orm import aliased

from raccoon.models.db import STARTER_VERIFIED_EXECUTION, JobExecution

# Each card uses one ordered probe for verified proof and one for the latest scheduled state.
MAX_STARTER_CARDS = 10


def _starter_executions_statement(workspace_id, incarnations):
    requested = values(column("incarnation", String(80))).data([(value,) for value in incarnations]).cte("requested")
    exact = (
        JobExecution.workspace_id == workspace_id,
        JobExecution.starter_incarnation == requested.c.incarnation,
    )
    # Verified rows always have completed_at. The expression gives the
    # exact-incarnation index its own ordering apart from the cohort index.
    verified_completion = func.coalesce(JobExecution.completed_at, JobExecution.started_at)
    first_id = select(JobExecution.id).where(*exact, STARTER_VERIFIED_EXECUTION).order_by(
        verified_completion, JobExecution.id,
    ).limit(1).correlate(requested).scalar_subquery()
    scheduled_slot = func.coalesce(JobExecution.scheduled_for, JobExecution.started_at)
    latest_id = select(JobExecution.id).where(*exact, JobExecution.starter_incarnation.is_not(None)).order_by(
        scheduled_slot.desc(), JobExecution.id.desc(),
    ).limit(1).correlate(requested).scalar_subquery()
    first = aliased(JobExecution, name="first_verified")
    latest = aliased(JobExecution, name="latest_scheduled")
    return select(requested.c.incarnation, first, latest).select_from(requested).outerjoin(
        first, first.id == first_id,
    ).outerjoin(latest, latest.id == latest_id)


def select_starter_executions(storage, workspace_id, incarnations):
    """Return first verified and latest scheduled rows within the 20-probe budget.

    Callers must authorize the workspace's retained history before looking it up.
    A history-only skip has an incarnation and stores its scheduled slot in started_at.
    """
    requested = tuple(dict.fromkeys(incarnations))
    if len(requested) > MAX_STARTER_CARDS:
        raise ValueError(f"A starter proof lookup supports at most {MAX_STARTER_CARDS} incarnations")
    if not requested:
        return {}
    return {
        incarnation: (first, latest)
        for incarnation, first, latest in storage.execute(_starter_executions_statement(workspace_id, requested))
    }
