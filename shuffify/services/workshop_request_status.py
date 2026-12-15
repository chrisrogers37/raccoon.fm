"""Read the admission evidence for one exact Workshop save request."""

from hmac import compare_digest

from sqlalchemy import func, select

from shuffify.enums import ConnectionStatus
from shuffify.models.db import JobExecution, SpotifyConnection, User, Workspace
from shuffify.models.workspace_control import WorkspaceControl
from shuffify.services.operations.repository import ACTIVE_STATES, TERMINAL_STATES

REQUEST_PROOF_FIELD = "workshop_request_proof"
_PROOF_VERSION = 1
_TARGET_STATUSES = ("saved", "already_applied", "not_written", "partial", "unknown")
_OPERATION_STATES = ACTIVE_STATES | TERMINAL_STATES


def build_request_proof(digest, grant):
    """Capture verified admission scope separately from the command and replay intent."""
    connection_id, credential_generation, control_generation = grant
    return {
        "version": _PROOF_VERSION,
        "digest": digest,
        "connection_id": connection_id,
        "credential_generation": credential_generation,
        "control_generation": control_generation,
    }


def _proof_matches(proof, digest, grant):
    if not isinstance(proof, dict):
        return False
    expected = build_request_proof(digest, grant)
    observed_digest = proof.get("digest")
    return (
        all(type(proof.get(field)) is int and proof[field] == expected[field]
            for field in ("version", "connection_id", "credential_generation", "control_generation"))
        and isinstance(observed_digest, str)
        and observed_digest.isascii()
        and compare_digest(observed_digest, digest)
    )


def _public_progress(progress):
    if not isinstance(progress, dict):
        return {}
    public = {
        key: progress[key] for key in ("batches_done", "total_batches")
        if type(progress.get(key)) is int and progress[key] >= 0
    }
    if progress.get("phase") in ("forward", "compensating"):
        public["phase"] = progress["phase"]
    return public


def lookup_request_status(storage, workspace, playlist_id, request_key, digest):
    """A miss leaves admission unresolved, including when the original is still committing."""
    unresolved = {"success": True, "status": "unresolved"}
    connection = workspace.spotify_connection
    if connection is None or connection.status != ConnectionStatus.OK:
        return unresolved
    grant = (connection.id, connection.credential_generation, connection.control_generation)

    # Read the row and refresh its authorization in the same database snapshot.
    # The connection and control predicates mirror require_current_grant.
    statement = (
        select(
            JobExecution.id, JobExecution.state,
            JobExecution.payload[REQUEST_PROOF_FIELD].label("proof"),
            JobExecution.journal["result"]["target_status"].label("target_status"),
            JobExecution.journal["progress"].label("progress"),
        )
        .select_from(JobExecution)
        .join(Workspace, Workspace.id == JobExecution.workspace_id)
        .join(User, User.id == Workspace.user_id)
        .join(SpotifyConnection, SpotifyConnection.workspace_id == Workspace.id)
        .outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == Workspace.id)
        .where(
            JobExecution.workspace_id == workspace.id,
            JobExecution.request_key == request_key,
            JobExecution.kind == "workshop_commit",
            JobExecution.targets[0].as_string() == playlist_id,
            JobExecution.payload["command"]["playlist_id"].as_string() == playlist_id,
            JobExecution.control_generation == grant[2],
            User.id == workspace.user_id,
            User.google_sub == workspace.user.google_sub,
            User.is_active.is_(True),
            SpotifyConnection.id == grant[0],
            SpotifyConnection.credential_generation == grant[1],
            SpotifyConnection.control_generation == grant[2],
            SpotifyConnection.status == ConnectionStatus.OK,
            SpotifyConnection.control_generation == func.coalesce(WorkspaceControl.generation, 0),
            WorkspaceControl.state.is_(None) | WorkspaceControl.state.in_(("active", "paused")),
        )
        .execution_options(autoflush=False)
    )
    row = storage.execute(statement).one_or_none()
    if row is None or row.state not in _OPERATION_STATES or not _proof_matches(row.proof, digest, grant):
        return unresolved

    accepted = {"success": True, "status": "accepted", "operation_id": row.id, "state": row.state}
    if row.target_status in _TARGET_STATUSES:
        accepted["target_status"] = row.target_status
    progress = _public_progress(row.progress)
    if progress:
        accepted["progress"] = progress
    return accepted
