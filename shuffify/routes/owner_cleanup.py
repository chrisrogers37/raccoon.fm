"""Recover source work from a retained Workshop receipt in the signed-in owner's Activity."""

import secrets
import time

from flask import jsonify, request, session

from shuffify.routes import api_bp, json_error, no_store, require_auth_and_db, require_session_and_db
from shuffify.routes.owner import BrowserRead
from shuffify.routes.proof_scope import proof_read_scope_changed, spotify_grant_scope
from shuffify.routes.queue import AdmissionRejected, enqueue_command
from shuffify.services.agent_read import ToolError
from shuffify.services.agent_reorder_preview import ReorderRejected
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.owner import cleanup
from shuffify.services.playlist_service import PlaylistAccessError, PlaylistNotFoundError
from shuffify.services.worker_control import WorkerControlClient, review_worker_ready
from shuffify.services.workshop_commit_service import IncompletePlaylistRead, UnsupportedPlaylistItems

_PENDING = "workshop_source_reviews"
_CHANGED = "This source task changed or expired. Review the current saved order again."


def _login(workspace):
    if "Authorization" in request.headers or proof_read_scope_changed(workspace):
        return None
    return spotify_grant_scope(workspace)


@api_bp.get("/operations/<int:operation_id>/cleanup")
@no_store
@require_session_and_db
def list_workshop_cleanup(operation_id, workspace=None):
    if not _login(workspace):
        return json_error(_CHANGED, 409)
    try:
        page = cleanup.list_for_parent(workspace.id, operation_id)
    except ToolError:
        return json_error("No verified Workshop save is available for this run.", 404)
    return jsonify(success=True, **page)


@api_bp.post("/operations/<int:operation_id>/cleanup/review")
@no_store
@require_auth_and_db
def review_workshop_cleanup(operation_id, api=None, workspace=None):
    login = _login(workspace)
    body = request.get_json(silent=True)
    if not login or not isinstance(body, dict) or body.keys() != {"task_ref"}:
        return json_error(_CHANGED, 409)
    try:
        preview = secrets.token_hex(32)
        view, review = cleanup.browser_review(BrowserRead(workspace.id), operation_id, body["task_ref"], api, preview)
    except (ToolError, ReorderRejected, PlaylistAccessError, PlaylistNotFoundError,
            IncompletePlaylistRead, UnsupportedPlaylistItems):
        return json_error(_CHANGED, 409)
    if review is not None:
        now = time.time()
        pending = {k: v for k, v in session.get(_PENDING, {}).items() if v["expires"] > now and v["login"] == login}
        pending[preview] = {**review, "login": login, "expires": now + 600, "receipt_version": 1}
        session[_PENDING] = dict(list(pending.items())[-10:])
    return jsonify(success=True, review=view)


@api_bp.post("/operations/<int:operation_id>/cleanup/confirm")
@no_store
@require_session_and_db
def confirm_workshop_cleanup(operation_id, workspace=None):
    login, key = _login(workspace), request.headers.get("Idempotency-Key")
    body = request.get_json(silent=True)
    if (not login or not isinstance(body, dict) or body.keys() != {"preview_ref", "confirmed"}
            or body["confirmed"] is not True or not isinstance(body["preview_ref"], str)):
        return json_error(_CHANGED, 409)
    if not key or len(key) > 128 or len(body["preview_ref"]) != 64:
        return json_error(_CHANGED, 409)
    proof = fingerprint([login, operation_id, key, body["preview_ref"]])
    saved = session.get(_PENDING, {}).get(body["preview_ref"])
    if saved is None:
        # Admission still checks the exact intent under lock. An evicted review cannot create new work.
        existing = cleanup.browser_receipt(workspace.id, key, proof)
        if existing is None:
            return json_error(_CHANGED, 409)
        kind, intent = existing
    else:
        if saved["login"] != login or saved["key"] != key or saved["plan"]["parent"] != operation_id:
            return json_error(_CHANGED, 409)
        kind = saved["kind"]
        intent = {"review": fingerprint([login, saved["plan"]]), "channel": "web"}
        if saved.get("receipt_version") == 1:
            intent["cleanup_receipt"] = proof

    # Both the pending review and a recovered receipt must name a registered
    # source finalizer. A replay still has to match its original intent.
    from shuffify.services.operations.commands.finalizers import HANDLERS

    if kind not in HANDLERS:
        return json_error(_CHANGED, 409)

    def build(storage):
        if saved is None or saved["expires"] <= time.time():
            raise AdmissionRejected(json_error(_CHANGED, 409))
        worker = WorkerControlClient().registrations([])
        if not review_worker_ready(worker, "cleanup_review_version"):
            raise AdmissionRejected(json_error("Source recovery is temporarily unavailable.", 503))
        try:
            command = cleanup.capture_review(storage, workspace.id, saved["plan"])
            if kind != command.kind:
                raise AdmissionRejected(json_error(_CHANGED, 409))
            return command, None
        except ToolError:
            raise AdmissionRejected(json_error(_CHANGED, 409)) from None

    return enqueue_command(workspace, kind, intent, build)
