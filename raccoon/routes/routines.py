"""Read-only routine review and exact-ID activation routes."""

from flask import abort, request
from pydantic import ValidationError

from raccoon.error_handlers import format_validation_error, json_error_response
from raccoon.models.db import db
from raccoon.routes import (
    api_bp,
    context_preflight,
    get_db_workspace,
    json_error,
    json_reply,
    no_store,
    require_auth_and_db,
)
from raccoon.routes.proof_scope import proof_read_scope_changed, proof_read_scope_error, spotify_grant_scope
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.schemas.routine_requests import (
    RoutineActivateRequest,
    RoutineReviewRequest,
    RoutineStateRequest,
)
from raccoon.services.agent_read import ToolError
from raccoon.services.agent_setup_apply import RoutineLimit
from raccoon.services.owner import graph_authoring
from raccoon.services.routine_activation_service import RoutineActivationService
from raccoon.services.routine_starter_eligibility import starter_available, starter_grant
from raccoon.services.routine_starter_preview import starter_preview
from raccoon.services.starter_policy import starter_unavailable


def _navigation():
    """Validate routine deep-link identity and origin before loading playlist context."""
    requested = request.args.get("schedule_id")
    if requested is not None and (
        not requested.isascii() or not requested.isdecimal() or len(requested) > 18 or int(requested) < 1
    ):
        abort(404)
    origin = request.args.get("origin", request.args.get("from", "playlist"))
    if origin not in ("playlist", "routines"):
        abort(404)
    return int(requested) if requested is not None else None, origin


def _body(schema):
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, ({"success": False, "error_code": "invalid_request", "message": "Send a JSON object.",
                       "field_errors": [{"path": "body", "message": "Send a JSON object."}]}, 400)
    try:
        return schema.model_validate(data).model_dump(exclude_unset=True), None
    except ValidationError as error:
        fields = [{"path": ".".join(str(part) for part in item["loc"]), "message": item["msg"]}
                  for item in error.errors()]
        return None, ({"success": False, "error_code": "invalid_request",
                       "message": format_validation_error(error), "field_errors": fields}, 400)


def _starter_preview_input():
    if not is_playlist_id(request.view_args["playlist_id"]):
        return None, json_error("Choose a valid playlist.", 400)
    workspace = get_db_workspace()
    grant = starter_grant(workspace)
    if not starter_available(db.session, workspace.id, grant):
        return None, json_reply(starter_unavailable())
    return grant, None


@api_bp.get("/playlist/<playlist_id>/routines/starter-preview")
@no_store
@require_auth_and_db(parse_body=_starter_preview_input)
def routine_starter_preview(playlist_id, api=None, workspace=None, body=None):
    """Illustrate the shuffle on one current, owned playlist."""
    return json_reply(starter_preview(api, workspace, playlist_id, body))


@api_bp.route("/playlist/<playlist_id>/routines/context", methods=["GET"])
@no_store
@require_auth_and_db(on_preflight_error=context_preflight("routine_context"))
def routine_context(playlist_id, api=None, workspace=None):
    requested, origin = _navigation()
    payload, status, *headers = RoutineActivationService.context(api, workspace, playlist_id)
    if status < 400:
        if requested is not None and not any(row["schedule_id"] == requested for row in payload["routines"]):
            abort(404)
        payload = {**payload, "requested_schedule_id": requested, "origin": origin}
    return json_reply((payload, status, *headers))


@api_bp.route("/playlist/<playlist_id>/routines/review", methods=["POST"])
@no_store
@require_auth_and_db(
    on_preflight_error=context_preflight("routine_review"), parse_body=lambda: _body(RoutineReviewRequest),
)
def routine_review(playlist_id, api=None, workspace=None, body=None):
    return json_reply(RoutineActivationService.review(api, workspace, playlist_id, body))


@api_bp.route("/playlist/<playlist_id>/routines/activate", methods=["POST"])
@no_store
@require_auth_and_db(parse_body=lambda: _body(RoutineActivateRequest))
def routine_activate(playlist_id, api=None, workspace=None, body=None):
    return json_reply(RoutineActivationService.activate(api, workspace, playlist_id, body))


@api_bp.route("/routines/<int:schedule_id>/state", methods=["PUT"])
@no_store
@require_auth_and_db
def routine_state(schedule_id, api=None, workspace=None):
    body, error = _body(RoutineStateRequest)
    if error:
        return json_reply(error)
    return json_reply(RoutineActivationService.set_state(api, workspace, schedule_id, body))


@api_bp.get("/playlist/<playlist_id>/routines/activation-receipt")
@no_store
def routine_activation_receipt(playlist_id):
    """Read the original acceptance from local storage without Spotify preflight."""
    from raccoon import is_db_available

    if not is_db_available():
        return json_error("Database is unavailable.", 503)
    workspace = get_db_workspace(allow_paused=True)
    if workspace is None:
        return json_error("Please log in first.", 401)
    key = request.args.get("request_key", "")
    if not 1 <= len(key) <= 128 or len(playlist_id) > 255:
        return json_error("Use the original activation request key and playlist.", 400)
    return json_reply(RoutineActivationService.lookup_receipt(workspace, playlist_id, key))


def _authoring_input():
    workspace = get_db_workspace()
    if workspace is None or "Authorization" in request.headers:
        return None, json_error("Sign in to your workspace.", 401)
    if proof_read_scope_changed(workspace):
        return None, proof_read_scope_error()
    if request.args or len(request.get_data()) > 16384:
        return None, json_error("Check the routine proposal.", 400)
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return None, json_error("Send a routine proposal.", 400)
    return body, None


@api_bp.post("/routines/draft")
@no_store
def routine_draft():
    """Draft without requiring a provider connection or reading any playlist."""
    body, error = _authoring_input()
    if error:
        return error
    try:
        return json_reply(({"success": True, "routine": graph_authoring.draft(body)}, 200))
    except ToolError as problem:
        return json_error_response("Check your steps, timing and dependencies.", 400, error_code=problem.code)


def _graph_response(api, workspace, playlist_id, action, body):
    try:
        result = graph_authoring.handle(api, workspace, spotify_grant_scope(workspace), playlist_id, action, body)
        return json_reply(({"success": True, **result}, 200))
    except ToolError as problem:
        db.session.rollback()
        if isinstance(problem, RoutineLimit):
            return json_error_response(problem.next_action, 409, error_code=problem.limit)
        status = 400 if problem.code == "invalid_input" else 503 if problem.retryable else 409
        return json_error_response("Review this sequence again.", status, error_code=problem.code)


@api_bp.post("/playlist/<playlist_id>/routines/graph/review", defaults={"action": "review"})
@api_bp.post("/playlist/<playlist_id>/routines/graph/activate", defaults={"action": "activate"})
@no_store
@require_auth_and_db(parse_body=_authoring_input)
def routine_graph_review(playlist_id, action, api=None, workspace=None, body=None):
    return _graph_response(api, workspace, playlist_id, action, body)


@api_bp.post("/playlist/<playlist_id>/routines/graph/receipt")
@no_store
def routine_graph_receipt(playlist_id):
    """A receipt lookup never contacts Spotify, replays the write or queues a run."""
    body, error = _authoring_input()
    if error:
        return error
    return _graph_response(None, get_db_workspace(), playlist_id, "receipt", body)
