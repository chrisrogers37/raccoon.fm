"""Keep a proof view's related reads on the grant checked by its session."""

from hmac import compare_digest

from flask import request, session

from raccoon.error_handlers import json_error_response
from raccoon.models.db import db
from raccoon.routes import usable_connection
from raccoon.services.activity_feed import access_snapshot
from raccoon.services.live_review_bindings import DIGEST
from raccoon.services.routine_starter_eligibility import starter_browser_scope, starter_grant


def spotify_grant_scope(workspace):
    login_id = getattr(session, "sid", None)
    if login_id and workspace.user.is_active and usable_connection(workspace) is not None:
        return starter_browser_scope(workspace, starter_grant(workspace), login_id)
    return None


def proof_read_scope_changed(workspace):
    return "X-Spotify-Grant-Scope" in request.headers and proof_scope_mismatch(spotify_grant_scope(workspace))


def history_scope_changed(access):
    """Check the browser's proof against the same scalar snapshot as the history read."""
    if "X-Spotify-Grant-Scope" not in request.headers:
        return False
    grant = (access.connection_id, access.credential_generation, access.control_generation)
    sid = getattr(session, "sid", None)
    expected = starter_browser_scope(access, grant, sid) if access.history_visible and sid else None
    return proof_scope_mismatch(expected)


def read_history(workspace_id, load, **params):
    """Keep local receipts available while disconnected, but discard a response spanning a grant change."""
    access = access_snapshot(db.session, workspace_id)
    if access is None or history_scope_changed(access):
        return proof_read_scope_error()
    response = load(access, **params)
    if access_snapshot(db.session, workspace_id) != access:
        return proof_read_scope_error()
    return response


def proof_scope_mismatch(current):
    scope = request.headers["X-Spotify-Grant-Scope"]
    return current is None or not DIGEST.fullmatch(scope) or not compare_digest(scope, current)


def proof_read_scope_error():
    return json_error_response("Workspace access changed. Reload this page.", 409, error_code="session_changed")
