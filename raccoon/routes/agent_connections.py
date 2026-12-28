"""Owner management of workspace agent access: switch, grants and history.

Browser session only, owner of the workspace, no Spotify connection needed.
Mutations are CSRF-protected and same-origin JSON. A new token appears once,
in the create or rotate response.
"""

from flask import current_app, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, json_error, json_success, no_store
from raccoon.routes.waitlist import public_json
from raccoon.services import agent_grants
from raccoon.services.agent_grants import AgentAccessConflict, AgentGrantNotFound, AgentInputInvalid
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident


def _owner():
    """The signed-in owner's workspace, or the error response to return."""
    workspace = get_db_workspace()
    if workspace is None:
        return None, json_error("Please sign in with Google.", 401)
    return workspace, None


def _storage_failure(error, check):
    db.session.rollback()
    current_app.logger.warning("Agent access write could not be confirmed (%s)", type(error).__name__)
    report_blocking_incident(BlockingIncident.SERVER_FAILURE)
    return json_error(f"The change could not be confirmed. {check}", 503)


def mutate(change, message, status=200, *, invalid_message="Check the name and lifetime.",
           check="Check the connection list."):
    workspace, error = _owner()
    if error:
        return error
    body = public_json()
    try:
        result = change(workspace, body)
        db.session.commit()
    except AgentInputInvalid:
        db.session.rollback()
        return json_error(invalid_message, 400)
    except AgentGrantNotFound:
        db.session.rollback()
        return json_error("Connection not found.", 404)
    except AgentAccessConflict:
        db.session.rollback()
        return json_error("Agent access cannot make this change in its current state.", 409)
    except SQLAlchemyError as failure:
        return _storage_failure(failure, check)
    extra = result or {}
    return json_success(message, **extra), status


@api_bp.get("/agent-connections")
@no_store
def agent_connections():
    workspace, error = _owner()
    if error:
        return error
    try:
        return jsonify(agent_grants.overview(db.session, workspace.id))
    except SQLAlchemyError as error:
        current_app.logger.warning("Agent connections read failed (%s)", type(error).__name__)
        return json_error("Agent connections are unavailable. Try again.", 503)


@api_bp.get("/cli-sessions")
@no_store
def cli_sessions():
    workspace, error = _owner()
    if error:
        return error
    try:
        return jsonify(success=True, grants=agent_grants.cli_sessions(db.session, workspace.id))
    except SQLAlchemyError as error:
        current_app.logger.warning("CLI sessions read failed (%s)", type(error).__name__)
        return json_error("CLI sessions are unavailable. Try again.", 503)


@api_bp.get("/agent-connections/history")
@no_store
def agent_connection_history():
    workspace, error = _owner()
    if error:
        return error
    try:
        limit = int(request.args.get("limit", 50))
        before = request.args.get("before")
        before = int(before) if before is not None else None
        return jsonify(agent_grants.history(db.session, workspace.id, limit=limit, before=before))
    except (ValueError, AgentInputInvalid):
        return json_error("Check the history limit and cursor.", 400)
    except SQLAlchemyError as error:
        current_app.logger.warning("Agent history read failed (%s)", type(error).__name__)
        return json_error("Agent history is unavailable. Try again.", 503)


@api_bp.post("/agent-connections/enable")
@no_store
def enable_agent_connections():
    return mutate(
        lambda workspace, body: _switch(workspace, True),
        "Agent access is on.",
    )


@api_bp.post("/agent-connections/disable")
@no_store
def disable_agent_connections():
    return mutate(
        lambda workspace, body: _switch(workspace, False),
        "Agent access is off and every agent connection is revoked.",
    )


def _switch(workspace, enabled):
    return {"enabled": agent_grants.set_enabled(db.session, workspace.user_id, workspace.id, enabled)}


def _with_token(grant, token):
    return {"grant": agent_grants.grant_view(grant), "token": token}


@api_bp.post("/agent-connections/grants")
@no_store
def create_agent_grant():
    return mutate(
        lambda workspace, body: _with_token(*agent_grants.create_grant(
            db.session, workspace.user_id, workspace.id, body.get("label"), body.get("expires_in_days"),
        )),
        "Copy the token now. It is shown once.",
        201,
    )


@api_bp.post("/agent-connections/grants/<ref>/rotate")
@no_store
def rotate_agent_grant(ref):
    return mutate(
        lambda workspace, body: _with_token(*agent_grants.rotate_grant(
            db.session, workspace.user_id, workspace.id, ref, body.get("expires_in_days"),
        )),
        "Copy the new token now. The earlier token no longer works.",
    )


@api_bp.post("/agent-connections/grants/<ref>/write-access")
@no_store
def set_agent_grant_write_access(ref):
    return _set_write_access(ref, agent_grants.MCP)


@api_bp.post("/cli-sessions/grants/<ref>/write-access")
@no_store
def set_cli_session_write_access(ref):
    return _set_write_access(ref, agent_grants.CLI)


def _set_write_access(ref, audience):
    def change(workspace, body):
        if body.keys() != {"write_enabled"}:
            raise AgentInputInvalid()
        grant = agent_grants.set_write_enabled(
            db.session, workspace.user_id, workspace.id, ref, body["write_enabled"], audience=audience,
        )
        return {"grant": agent_grants.grant_view(grant)}

    return mutate(
        change, "Confirmed changes permission updated.",
        invalid_message="Choose whether to allow confirmed changes.",
    )


@api_bp.post("/agent-connections/grants/<ref>/revoke")
@no_store
def revoke_agent_grant(ref):
    return _revoke(ref, agent_grants.MCP)


@api_bp.post("/cli-sessions/grants/<ref>/revoke")
@no_store
def revoke_cli_session(ref):
    return _revoke(ref, agent_grants.CLI)


def _revoke(ref, audience):
    return mutate(
        lambda workspace, body: {"grant": agent_grants.grant_view(
            agent_grants.revoke_grant(db.session, workspace.user_id, workspace.id, ref, audience=audience),
        )},
        "Connection revoked.",
    )
