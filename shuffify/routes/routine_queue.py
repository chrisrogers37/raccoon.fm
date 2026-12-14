"""Local-only capture of routine commands after each route's public parsing."""

from hmac import compare_digest

from flask import jsonify, session
from pydantic import ValidationError

from shuffify.routes.queue import AdmissionRejected, enqueue_command
from shuffify.services.api_response import error_payload
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.commands.routine_capture import (
    DIRECT_MODELS,
    CaptureNotFound,
    CaptureRejected,
    capture_direct,
    capture_schedule,
)
from shuffify.services.routine_policy import GRAPH_RUN_MESSAGE, requires_graph_run
from shuffify.services.routine_starter_eligibility import starter_browser_scope, starter_grant


def _capture(build, on_rejection):
    try:
        return build(), None
    except CaptureNotFound as error:
        raise AdmissionRejected(on_rejection(str(error), 404)) from error
    except CaptureRejected as error:
        status = 409 if error.code == "starter_unavailable" else 400
        raise AdmissionRejected(on_rejection(error.message, status)) from error
    except ValidationError as error:
        message = "Review the routine's playlist settings before running it."
        raise AdmissionRejected(on_rejection(message, 400)) from error


def admit_schedule(workspace, schedule_id, *, reviewed, starter_scope, on_rejection):
    """Replay an accepted key before reading this routine's current definition."""
    intent = {"schedule_id": schedule_id, "reviewed": reviewed}
    if starter_scope is not None:
        intent["starter_scope_digest"] = fingerprint(starter_scope)

    def build(storage):
        if requires_graph_run(storage, workspace.id, schedule_id):
            raise AdmissionRejected((jsonify(error_payload(
                GRAPH_RUN_MESSAGE, 409, error_code="routine_graph_linked", retryable=False,
            )), 409))
        if starter_scope is not None:
            # The queue has locked the workspace and checked the request's current grant.
            login_session_id = getattr(session, "sid", None)
            if not login_session_id or not compare_digest(
                starter_scope, starter_browser_scope(workspace, starter_grant(workspace), login_session_id),
            ):
                raise AdmissionRejected(on_rejection(
                    "Your starter session changed. Go back to Routines to review this run.", 409,
                ))
        return _capture(lambda: capture_schedule(storage, workspace.id, schedule_id, reviewed=reviewed), on_rejection)

    return enqueue_command(workspace, "schedule_run", intent, build, schedule_id=schedule_id)


def admit_direct(workspace, playlist_id, kind, *, source_playlist_ids=None, reviewed=None, on_rejection):
    """Reserve the captured collection/archive without authenticating Spotify."""
    operation_kind = DIRECT_MODELS[kind].kind

    def build(storage):
        return _capture(
            lambda: capture_direct(storage, workspace.id, playlist_id, kind,
                                   source_playlist_ids=source_playlist_ids, reviewed=reviewed), on_rejection,
        )

    intent = {"playlist_id": playlist_id, "source_playlist_ids": source_playlist_ids, "reviewed": reviewed}
    return enqueue_command(workspace, operation_kind, intent, build)
