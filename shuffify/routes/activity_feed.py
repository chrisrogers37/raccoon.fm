"""Owner Activity reads use the current login even when Spotify is unavailable."""

from functools import wraps

from flask import request, session

from shuffify.models.db import db
from shuffify.routes import api_bp, get_db_workspace, json_error, json_success, no_store
from shuffify.routes.proof_scope import proof_read_scope_error, proof_scope_mismatch
from shuffify.services import DashboardService, activity_feed
from shuffify.services.routine_starter_eligibility import starter_browser_scope


def _access(workspace_id):
    return activity_feed.access_snapshot(db.session, workspace_id)


def _show_history(access):
    return bool(access.history_visible)


def _feed_workspace():
    """The signed-in workspace, or the response that refuses the request."""
    from shuffify import is_db_available

    if not is_db_available():
        return None, json_error("Database is unavailable.", 503)
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return None, json_error("Please log in first.", 401)
    return workspace, None


def _feed_reader(view):
    @wraps(view)
    def read(**params):
        workspace, refusal = _feed_workspace()
        if refusal is not None:
            return refusal
        access = _access(workspace.id)
        if access is None:
            return json_error("Activity is unavailable for this account.", 403)
        show_history = _show_history(access)
        if "X-Spotify-Grant-Scope" in request.headers:
            grant = (access.connection_id, access.credential_generation, access.control_generation)
            sid = getattr(session, "sid", None)
            expected = starter_browser_scope(access, grant, sid) if show_history and sid else None
            if proof_scope_mismatch(expected):
                return proof_read_scope_error()
        payload = view(workspace.id, show_history, **params)
        if not isinstance(payload, dict):
            return payload
        if access != _access(workspace.id):
            return proof_read_scope_error()
        return json_success("Activity loaded.", workspace_id=access.id, show_spotify_history=show_history,
                            grant_generation=access.control_generation or 0, **payload)

    return no_store(read)


@api_bp.get("/activity/feed")
@_feed_reader
def owner_feed(workspace_id, show_spotify):
    try:
        page = activity_feed.list_entries(
            db.session, workspace_id, show_spotify=show_spotify, activity_type=request.args.get("type"),
            state=request.args.get("state"), origin=request.args.get("origin"), cursor=request.args.get("cursor"),
            limit=int(request.args.get("limit", 25)),
        )
    except ValueError:
        return json_error("Choose a valid Activity filter or page.", 400)
    if show_spotify and not any(request.args.get(key) for key in ("type", "state", "origin", "cursor")):
        page["stats"] = DashboardService.get_quick_stats(workspace_id)
    return page


@api_bp.get("/activity/feed/<int:entry_id>")
@api_bp.get("/activity/feed/run/<int:run_id>")
@_feed_reader
def owner_feed_entry(workspace_id, show_spotify, entry_id=None, run_id=None):
    entry = None
    if 0 < (entry_id or run_id or 0) <= 2_147_483_647:
        entry = activity_feed.lookup_entry(
            db.session, workspace_id, show_spotify=show_spotify, entry_id=entry_id, run_id=run_id,
        )
    return {"entry": entry}


@api_bp.post("/activity/feed/<int:entry_id>/review")
@no_store
def review_feed_entry(entry_id):
    """Record the owner's review without touching the operation journal or playlist hold."""
    from shuffify.services.account_closure import lock_account
    from shuffify.services.routine_incidents import review_partial
    from shuffify.services.workspace_control import lock_control

    workspace, refusal = _feed_workspace()
    if refusal is not None:
        return refusal
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"workspace_id"} or type(body["workspace_id"]) is not int:
        return json_error("Reload the activity before marking it reviewed.", 400)
    if body["workspace_id"] != workspace.id or not 0 < entry_id <= 2_147_483_647:
        return json_error("This activity is unavailable.", 404)
    lock_account(db.session, workspace.user_id)
    lock_control(db.session, workspace.id, shared=True)
    access = _access(workspace.id)
    if access is None or not _show_history(access) or not review_partial(db.session, workspace.id, entry_id):
        return json_error("This activity is unavailable.", 404)
    db.session.commit()
    return json_success("Marked reviewed.", workspace_id=workspace.id, entry_id=entry_id, state="reviewed")
