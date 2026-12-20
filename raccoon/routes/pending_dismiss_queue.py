"""Freeze an exact local inbox selection for a DB-first queued dismissal."""

from flask import jsonify

from raccoon.routes.queue import AdmissionRejected, enqueue_command
from raccoon.services.api_response import error_payload
from raccoon.services.operations.commands.dismiss_capture import DismissRejected, capture_dismiss, capture_dismiss_all


def admit_pending_dismiss(workspace, playlist_id, *, track_ids=None, review=None):
    selection = "all" if track_ids is None else "selected"
    intent = {"playlist_id": playlist_id, "selection": selection}
    if track_ids is not None:
        intent["track_ids"] = sorted(set(track_ids))
    if review is not None:
        collection = review.collection.model_dump() if review.collection else None
        intent["reviewed_selection"] = {
            "tracks": [list(pair) for pair in sorted(zip(track_ids, review.track_uris, strict=True))],
            "collection": collection,
        }

    def build(storage):
        try:
            command = (
                capture_dismiss_all(storage, workspace.id, playlist_id)
                if track_ids is None
                else capture_dismiss(storage, workspace.id, playlist_id, track_ids=track_ids,
                                     expected_uris=review.track_uris if review else None)
            )
            if review is not None and command.model_dump()["source_binding"] != collection:
                raise DismissRejected("source_changed", "The linked collection changed. Review these finds again.")
            return command, None
        except DismissRejected as error:
            raise AdmissionRejected(
                (
                    jsonify(
                        error_payload(
                            error.message, error.http_status, error_code=error.code, retryable=error.retryable
                        )
                    ),
                    error.http_status,
                )
            ) from error

    return enqueue_command(workspace, "pending_dismiss", intent, build)
