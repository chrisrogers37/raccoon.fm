"""Google-session account lifecycle endpoints."""

from flask import current_app, jsonify, session
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import db
from raccoon.routes import api_bp, get_db_workspace, json_error, no_store
from raccoon.routes.proof_scope import proof_read_scope_changed, proof_read_scope_error
from raccoon.services import account_closure
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident


@api_bp.get("/account/status")
@no_store
def account_status():
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_error("Please sign in with Google.", 401)
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    lifecycle = account_closure.lifecycle_for(db.session, workspace.user_id)
    return jsonify(
        workspace_id=workspace.id, user_id=str(workspace.user_id),
        **account_closure.status(db.session, workspace, lifecycle),
    )


def _change(change):
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_error("Please sign in with Google.", 401)
    key = account_closure.SESSION_EPOCH_KEY
    try:
        lifecycle = change(db.session, workspace.user_id, session.get(key))
        epoch = account_closure.epoch_of(lifecycle)
        db.session.commit()
    except account_closure.AccountConflict:
        db.session.rollback()
        return json_error("The account cannot make this change in its current state.", 409)
    except SQLAlchemyError as error:
        db.session.rollback()
        current_app.logger.warning("Account lifecycle write could not be confirmed (%s)", type(error).__name__)
        report_blocking_incident(BlockingIncident.SERVER_FAILURE)
        return json_error("The account change could not be confirmed. Check account status.", 503)
    if epoch is not None:
        session[key] = epoch
    session.pop("spotify_token", None)
    session.pop("google_state", None)
    return jsonify(account_closure.status(db.session, workspace, lifecycle))


@api_bp.post("/account/close")
@no_store
def close_account():
    return _change(account_closure.request_close)


@api_bp.post("/account/restore")
@no_store
def restore_account():
    return _change(account_closure.restore)
