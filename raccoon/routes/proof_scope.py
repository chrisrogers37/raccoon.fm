"""Keep a proof view's related reads on the grant checked by its session."""

from hmac import compare_digest

from flask import request, session

from raccoon.error_handlers import json_error_response
from raccoon.routes import usable_connection
from raccoon.services.live_review_bindings import DIGEST
from raccoon.services.routine_starter_eligibility import starter_browser_scope, starter_grant


def spotify_grant_scope(workspace):
    login_id = getattr(session, "sid", None)
    if login_id and workspace.user.is_active and usable_connection(workspace) is not None:
        return starter_browser_scope(workspace, starter_grant(workspace), login_id)
    return None


def proof_read_scope_changed(workspace):
    return "X-Spotify-Grant-Scope" in request.headers and proof_scope_mismatch(spotify_grant_scope(workspace))


def proof_scope_mismatch(current):
    scope = request.headers["X-Spotify-Grant-Scope"]
    return current is None or not DIGEST.fullmatch(scope) or not compare_digest(scope, current)


def proof_read_scope_error():
    return json_error_response("Workspace access changed. Reload this page.", 409, error_code="session_changed")
