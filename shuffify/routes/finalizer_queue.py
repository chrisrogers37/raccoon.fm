"""Capture exact source tasks locally before accepting their worker operation."""

from flask import jsonify, request

from shuffify.routes.queue import AdmissionRejected, enqueue_command
from shuffify.services.operations.commands.finalizer_capture import (
    FinalizerCaptureRejected,
    capture_append,
    capture_raids,
    capture_restore,
)
from shuffify.services.workshop_finalize_service import WorkshopFinalizeResult

CAPTURES = {
    "workshop_finalize_raids": (capture_raids, "promoted_count"),
    "workshop_archive_append": (capture_append, "archived_count"),
    "workshop_finalize_restore": (capture_restore, "restored_count"),
}


def admit_finalizer(workspace, playlist_id, kind, parsed):
    capture, count_key = CAPTURES[kind]
    exclude = {"inspect_only"}
    if getattr(parsed, "source_review", None) is None:
        exclude.add("source_review")
    values = parsed.model_dump(exclude=exclude)

    def build(storage):
        try:
            return capture(storage, workspace.id, playlist_id, **values), None
        except FinalizerCaptureRejected as error:
            result = WorkshopFinalizeResult.request_rejected(
                values, error.message, error.http_status, count_key, error_code=error.code
            )
            body = dict(result.to_dict(), retryable=error.retryable)
            raise AdmissionRejected((jsonify(body), error.http_status)) from error

    intent = {"playlist_id": playlist_id, **values}
    # Link explicitly re-reviewed retries to the same receipt without changing
    # the worker command or conferring any authority to run that command.
    parent = request.headers.get("X-Workshop-Parent")
    if parent and len(parent) <= 128:
        intent["workshop_parent_key"] = parent
    return enqueue_command(workspace, kind, intent, build)
