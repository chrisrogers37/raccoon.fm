"""
Routine management: exact deletion, execution and history JSON endpoints.
"""

import logging
from datetime import datetime, timezone
from functools import wraps

from flask import (
    jsonify,
    request,
)

from raccoon.error_handlers import json_error_response
from raccoon.models.db import db
from raccoon.routes import (
    api_bp,
    context_preflight,
    json_reply,
    json_success,
    no_store,
    require_auth_and_db,
    require_session_and_db,
)
from raccoon.routes.proof_scope import history_scope_changed, proof_read_scope_changed, proof_read_scope_error
from raccoon.routes.routine_queue import admit_schedule, remember_review
from raccoon.services.activity_feed import access_snapshot
from raccoon.services.api_response import busy_error, linked_run_error
from raccoon.services.live_executor_context_service import (
    LiveExecutorContextService,
)
from raccoon.services.live_operation_service import (
    error_status,
    normalized_operation,
    preflight_error_code,
    rejected_result,
)
from raccoon.services.live_review_bindings import (
    DIGEST,
    ReviewBindingError,
    invalid_binding_result,
    request_binding,
    review_message,
)
from raccoon.services.live_review_context import context_unavailable
from raccoon.services.scheduler_service import (
    CONTINUE,
    DELETE_ALL,
    LinkedRunUnderWay,
    ScheduleBusyError,
    ScheduleReviewChanged,
    SchedulerService,
)

logger = logging.getLogger(__name__)


def _history_reader(view):
    @wraps(view)
    def read(*, workspace, **kwargs):
        access = access_snapshot(db.session, workspace.id)
        if access is None or not access.history_visible or history_scope_changed(access):
            return proof_read_scope_error()
        response = view(workspace=workspace, **kwargs)
        if access_snapshot(db.session, workspace.id) != access:
            return proof_read_scope_error()
        return response

    return read


@api_bp.route("/schedules/latest-results", methods=["GET"])
@no_store
@require_auth_and_db
@_history_reader
def latest_schedule_results(api=None, workspace=None):
    """Read each owned routine's latest execution in one bounded batch."""
    return json_success(
        "Latest routine results loaded",
        results=SchedulerService.get_latest_executions(workspace.id, request.args.get("playlist_id")),
    )


def _confirmed(body, *, linked=False):
    """Whether this is a complete confirmation. Only the review can say if it still fits."""
    if not isinstance(body, dict):
        return False
    if linked and "linked" in body and body["linked"] not in (CONTINUE, DELETE_ALL):
        return False
    return (
        body.keys() - ({"linked"} if linked else set()) == {"expected_revision", "intent", "confirmed"}
        and body["confirmed"] is True and isinstance(body["expected_revision"], str)
        and DIGEST.fullmatch(body["expected_revision"]) is not None and isinstance(body["intent"], dict)
    )


@api_bp.route(
    "/schedules/<int:schedule_id>", methods=["DELETE"]
)
@no_store
@require_auth_and_db
def delete_schedule(
    schedule_id, api=None, workspace=None
):
    """An old ID-only request cannot authorize a deletion."""
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    body = request.get_json(silent=True)
    changed = (
        "The review may have expired, or the routine or its graph may have changed. "
        "Refresh the page, review the routine and confirm deletion again."
    )
    if not _confirmed(body, linked=True):
        return json_error_response(changed, 409, error_code="review_changed")
    try:
        SchedulerService.delete_schedule(schedule_id, workspace.id, review=body)
    except ScheduleReviewChanged:
        return json_error_response(changed, 409, error_code="review_changed")
    except LinkedRunUnderWay as error:
        return json_reply(linked_run_error(error))
    except ScheduleBusyError as error:
        return json_reply(busy_error(str(error)))

    return json_success("Schedule deleted successfully.", schedule_id=schedule_id, deleted=True)


@api_bp.route("/schedules/<int:schedule_id>/close-links", methods=["POST"])
@no_store
@require_auth_and_db
def close_schedule_links(schedule_id, api=None, workspace=None):
    """Approve linked routines as they are now, after one was deleted or changed, so that they go on."""
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    body = request.get_json(silent=True)
    try:
        if not _confirmed(body):
            raise ScheduleReviewChanged()
        SchedulerService.close_links(schedule_id, workspace.id, body)
    except ScheduleReviewChanged:
        return json_error_response(
            "The linked routines may have changed. Reload routines and try again.", 409, error_code="review_changed")
    except LinkedRunUnderWay as error:
        return json_reply(linked_run_error(error))
    except ScheduleBusyError as error:
        return json_reply(busy_error(str(error)))
    return json_success("The linked routines go on.", schedule_id=schedule_id)


def _run_result_response(result, *, message=None):
    """Keep the legacy result envelope and one common operation payload.

    An incomplete run keeps ``message``, else a reviewed rejection's own copy,
    else the generic copy for its outcome.
    """
    payload = {key: value for key, value in result.items()
               if key not in {"operation", "http_status", "message", "error"}}
    operation = normalized_operation(result, "schedule")
    if operation.get("aggregate_status") == "complete":
        tracks = payload.get("tracks_total")
        message = (
            f"Executed successfully — {tracks} tracks processed."
            if tracks else "Executed but no tracks were processed."
        )
        return json_success(message, result=payload, operation=operation)
    message = message or review_message(result) or (
        "This run could not be verified. Review the playlist results "
        "before running it again."
        if operation.get("aggregate_status") == "unknown"
        else "This run did not finish. Review the playlist results "
             "before running it again."
    )
    return jsonify({
        "success": False, "category": "error", "message": message,
        "error": message,
        "result": payload, "operation": operation,
    }), error_status(result)


def _run_preflight_error(message, status_code):
    return _run_result_response(
        rejected_result(
            "schedule", error_code=preflight_error_code(status_code),
            http_status=status_code,
        ),
        message=message,
    )


@api_bp.route(
    "/schedules/<int:schedule_id>/run", methods=["POST"]
)
@require_session_and_db(on_preflight_error=_run_preflight_error)
def run_schedule_now(schedule_id, api=None, workspace=None):
    """Accept one owned routine without authenticating or calling Spotify."""
    # A missing binding can only recover an already accepted legacy key.
    try:
        binding = request_binding(request, "schedule")
        body = request.get_json(silent=True)
        starter_scope = None
        if request.args or request.form or (body is not None and (
            not isinstance(body, dict) or set(body) - {"reviewed_scope", "starter_session_scope"}
        )):
            raise ReviewBindingError("Unexpected run arguments")
        if isinstance(body, dict) and "starter_session_scope" in body:
            starter_scope = body["starter_session_scope"]
            if binding is None or not isinstance(starter_scope, str) or not DIGEST.fullmatch(starter_scope):
                raise ReviewBindingError("Invalid starter scope")
    except ReviewBindingError:
        return _run_result_response(invalid_binding_result("schedule"))
    return admit_schedule(
        workspace, schedule_id, reviewed=binding, starter_scope=starter_scope, on_rejection=_run_preflight_error,
    )


@api_bp.route(
    "/schedules/<int:schedule_id>/run-context", methods=["GET"]
)
@no_store
def run_schedule_context(schedule_id):
    """Read-only review of running one owned routine now; changes nothing."""
    # Authentication may refresh a provider token before the review is built.
    return _review_schedule(schedule_id, datetime.now(timezone.utc))


@require_auth_and_db(on_preflight_error=context_preflight("schedule"))
def _review_schedule(schedule_id, started_at, api=None, workspace=None):
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    try:
        reply = LiveExecutorContextService(api).schedule(schedule_id, workspace)
        if reply[1] == 200:
            reply = remember_review(workspace, schedule_id, api, reply[0]["context"], started_at)
    except Exception:
        logger.exception("Routine review unavailable for %s", schedule_id)
        reply = context_unavailable("schedule")
    return json_reply(reply)


@api_bp.route("/schedules/<int:schedule_id>/history")
@no_store
@require_auth_and_db
@_history_reader
def schedule_history(
    schedule_id, api=None, workspace=None
):
    """Get execution history for a schedule."""
    history = SchedulerService.get_execution_history(
        schedule_id, workspace.id, limit=10
    )

    return jsonify({"success": True, "history": history})
