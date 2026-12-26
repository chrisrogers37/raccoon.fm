"""One connection's status and reviewed workspace pause/resume. No delegated identity changes."""

import hmac

from sqlalchemy import select

from raccoon.enums import ConnectionStatus
from raccoon.models.db import JobExecution, Schedule, Workspace, db
from raccoon.models.routine_graph import RoutineGraph, RoutineGraphMember
from raccoon.schemas.owner.controls import AccountGet, AccountStatus, WorkspacePause
from raccoon.services import account_closure, agent_grants, agent_read, signed_digest, workspace_control
from raccoon.services.agent_read import ToolError, utc_text
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.repository import ACTIVE_STATES
from raccoon.services.owner.routines import parse
from raccoon.services.schedule_utils import schedule_revision
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

PAUSE = "preview_workspace_pause"


def _enabled(workspace_id):
    """Bind the saved definition and graph membership, ignoring timer registration and execution bookkeeping."""
    rows = db.session.execute(
        select(Schedule, RoutineGraph.digest)
        .outerjoin(RoutineGraphMember, RoutineGraphMember.schedule_id == Schedule.id)
        .outerjoin(RoutineGraph, RoutineGraph.id == RoutineGraphMember.graph_id)
        .where(Schedule.workspace_id == workspace_id, Schedule.is_enabled.is_(True))
        .order_by(Schedule.id).execution_options(populate_existing=True)
    )
    return [(schedule_revision(row), utc_text(row.created_at), utc_text(row.definition_changed_at), graph)
            for row, graph in rows]


def _connection_view(grant):
    path = {agent_grants.CLI: "/settings#cli-sessions", agent_grants.RACCOON: "/settings"}.get(
        grant.audience, "/settings/agent-connections",
    )
    return {
        "audience": grant.audience, "kind": grant.token_class, "grant_ref": grant.ref,
        "write_enabled": grant.write_enabled, "expires_at": utc_text(grant.expires_at),
        "first_read_at": utc_text(grant.verified_read_at), "last_used_at": utc_text(grant.last_used_at),
        "management_url": agent_read.web_url(path) if agent_read.public_origin() else None,
    }


def _status(context, grant):
    # lock_current_grant already excluded inactive owners. Closure revokes every grant.
    workspace = db.session.get(Workspace, context.workspace_id, populate_existing=True)
    lifecycle = account_closure.lifecycle_for(db.session, workspace.user_id)
    account = account_closure.status(db.session, workspace, lifecycle)
    if account["state"] != "active":
        raise agent_grants.AgentAuthError("invalid")
    control = workspace_control.read_control(db.session, workspace.id)
    connection = workspace.spotify_connection
    connected = account["connected"] and bool(connection.spotify_id and connection.encrypted_refresh_token)
    if connected:
        try:
            workspace_control.require_current_grant(
                connection.id, connection.credential_generation, connection.control_generation,
                storage=db.session, workspace_id=workspace.id,
            )
        except SpotifyDispatchBlocked:
            connected = False
    setup_step = agent_read.setup_status(context)["step"]
    if setup_step == "withdrawal_cleanup":
        spotify = "cleanup_pending"
    elif connected:
        spotify = "connected"
    elif connection and connection.status == ConnectionStatus.BROKEN:
        spotify = "broken"
    else:
        spotify = "not_connected"
    if not connected and setup_step in ("ready", "paused"):
        setup_step = "reconnect_spotify"
    enabled = _enabled(workspace.id)
    outstanding = db.session.execute(select(
        JobExecution.id, JobExecution.state, JobExecution.admitted_at,
    ).where(
        JobExecution.workspace_id == workspace.id, JobExecution.kind.is_not(None),
        JobExecution.state.in_(ACTIVE_STATES),
    ).order_by(JobExecution.id)).all()
    queued = sum(row.state == "queued" for row in outstanding)
    facts = fingerprint([
        workspace.id, control.state, control.generation, utc_text(control.changed_at), enabled,
        [(row.id, row.state, utc_text(row.admitted_at)) for row in outstanding],
        [connection.id, connection.status, utc_text(connection.status_changed_at), connection.credential_generation,
         connection.control_generation, connected] if connection else None,
    ])
    revision = hmac.digest(signed_digest.key("raccoon.owner.workspace.v1"), facts.encode(), "sha256").hex()
    return AccountStatus(
        account_state=account["state"], workspace_ref=agent_read.make_ref("workspace", workspace.id, workspace.id),
        workspace_state=control.state, paused=account["paused"], connected=connected,
        reconnect_ready=account["reconnect_ready"], spotify_status=spotify, setup_step=setup_step,
        enabled_routines=len(enabled), queued_count=queued, running_count=len(outstanding) - queued,
        can_pause=connected and grant.write_enabled and not account["paused"],
        can_resume=connected and grant.write_enabled and account["paused"],
        revision=revision, connection=_connection_view(grant),
        web_url=agent_read.web_url("/settings") if agent_read.public_origin() else None,
    )


def get_account_status(context, args):
    parse(AccountGet, args)
    grant = agent_grants.lock_current_grant(db.session, context)
    return _status(context, grant).model_dump()


def _review(context, grant, request):
    current = _status(context, grant)
    if current.revision != request.expected_revision:
        raise ToolError("review_changed")
    if not current.connected:
        raise ToolError("setup_prerequisites", web_path="/settings")
    return {
        "action": "workspace.pause" if request.paused else "workspace.resume",
        "workspace_ref": current.workspace_ref, "paused": request.paused, "was_paused": current.paused,
        "revision": current.revision, "enabled_routines": current.enabled_routines,
        "cancel_queued_count": current.queued_count if request.paused else 0,
        "running_can_finish_count": current.running_count, "changes_routine_definitions": False,
        "restarts_cancelled_work": False, "changes_connections": False,
    }


def prepare(context, tool, args):
    if tool != PAUSE:
        raise ToolError("invalid_input")
    request = parse(WorkspacePause, args)
    grant = agent_grants.require_write(db.session, context)
    review = _review(context, grant, request)
    if review["was_paused"] == request.paused:
        return None, {**review, "status": "no_changes"}
    return request.model_dump(), review


def apply(context, plan, *, prior_receipt=None):
    grant = agent_grants.require_write(db.session, context)
    if prior_receipt is not None and (receipt := prior_receipt()) is not None:
        return receipt
    request = parse(WorkspacePause, plan)
    review = _review(context, grant, request)
    if review["was_paused"] == request.paused:
        raise ToolError("review_changed")
    # Same cutoff, queue settlement and post-commit scheduler notification as the account controls.
    result = workspace_control.set_workspace_paused(db.session(), context.workspace_id, request.paused)
    if result.state != ("paused" if request.paused else "active"):
        raise ToolError("review_changed")
    db.session.flush()
    return {**review, "status": "applied", "revision": _status(context, grant).revision,
            "changed_at": utc_text(result.changed_at)}
