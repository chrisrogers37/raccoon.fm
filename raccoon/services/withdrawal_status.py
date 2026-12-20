"""Workspace-local withdrawal evidence with no provider data in its public status."""

from sqlalchemy import func, select

from raccoon.models.db import JobExecution, SpotifyConnection, SpotifyGrantErasure
from raccoon.models.workspace_control import WorkspaceControl


def withdrawal_outcome_unknown(workspace_id, withdrawal_generation):
    """SQL predicate shared by the status reader and the pre-erasure receipt writer."""
    return select(JobExecution.id).where(
        JobExecution.workspace_id == workspace_id,
        JobExecution.control_generation == withdrawal_generation - 1,
        JobExecution.kind.is_not(None),
        JobExecution.state == "needs_attention",
        JobExecution.journal["result"]["error_code"].as_string() == "spotify_access_ended",
    ).exists()


def read_withdrawal_status(storage, workspace_id):
    """Read settlement and the last grant's recorded outcome in one snapshot."""
    pending = select(JobExecution.id).where(
        JobExecution.workspace_id == workspace_id,
        JobExecution.kind.is_not(None),
        JobExecution.state.in_(("queued", "running", "compensating")),
    ).exists()
    # Closure and abandoned reconnects can advance the workspace fence. The
    # connection keeps its last bound generation through erasure, and a fresh
    # grant advances it past the earlier withdrawal receipts.
    recorded_unknown = select(SpotifyGrantErasure.workspace_id).where(
        SpotifyGrantErasure.workspace_id == WorkspaceControl.workspace_id,
        SpotifyGrantErasure.generation <= WorkspaceControl.generation,
        SpotifyGrantErasure.generation > func.coalesce(SpotifyConnection.control_generation, 0),
        SpotifyGrantErasure.outcome_unknown.is_(True),
    ).correlate(WorkspaceControl, SpotifyConnection).exists()
    status = storage.execute(select(
        WorkspaceControl.state, pending,
        withdrawal_outcome_unknown(workspace_id, WorkspaceControl.generation), recorded_unknown,
    ).outerjoin(SpotifyConnection, SpotifyConnection.workspace_id == WorkspaceControl.workspace_id).where(
        WorkspaceControl.workspace_id == workspace_id,
        WorkspaceControl.state.in_(("withdrawn", "disconnected")),
    )).one_or_none()
    if status is None:
        return "none"
    state, unsettled, live_unknown, recorded_unknown = status
    if state == "withdrawn" and unsettled:
        return "pending"
    if recorded_unknown or (state == "withdrawn" and live_unknown):
        return "outcome_unknown"
    return "none"
