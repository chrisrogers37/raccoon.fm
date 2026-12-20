"""Local-only admission of one immutable playlist asset command."""

from flask import jsonify

from raccoon.routes.queue import AdmissionRejected, enqueue_command
from raccoon.services.api_response import error_payload
from raccoon.services.operations.commands.asset_capture import AssetCaptureRejected, capture_asset


def admit_asset(workspace, playlist_id, kind, values):
    def build(storage):
        try:
            return capture_asset(storage, workspace.id, playlist_id, kind=kind, **values), None
        except AssetCaptureRejected as error:
            raise AdmissionRejected(
                (
                    jsonify(
                        error_payload(
                            error.message,
                            error.http_status,
                            error_code=error.code,
                            retryable=False,
                            **getattr(error, "details", {}),
                        )
                    ),
                    error.http_status,
                )
            ) from error

    return enqueue_command(workspace, kind, {"playlist_id": playlist_id, **values}, build)
