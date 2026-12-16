"""Session-authorized admission of immutable worker commands, without Spotify I/O."""

from hashlib import sha256

from flask import current_app, jsonify, request, session, url_for

from shuffify.services.api_response import busy_error, error_payload
from shuffify.services.live_operation_service import direct_rejected_result, direct_response_payload
from shuffify.services.live_playlist_service import LivePlaylistService
from shuffify.services.operations.history import HistoryStore, get_history_scope
from shuffify.services.operations.repository import (
    BusyOperation,
    OperationRepository,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from shuffify.services.state_service import PLAYLIST_STATES_KEY, StateError
from shuffify.services.workshop_request_status import REQUEST_PROOF_FIELD, build_request_proof
from shuffify.services.workspace_control import WorkspaceAdmissionBlocked, require_current_grant
from shuffify.spotify.dispatch_guard import SpotifyDispatchBlocked

# The words of the 409 for each workspace state that takes no new commands, by error code. A reply takes them from
# this list, never from an exception's text.
_WORKSPACE_REFUSALS = {
    "workspace_missing": "This workspace is missing.",
    "workspace_paused": "This workspace is paused.",
    "workspace_disconnected": "This workspace is disconnected.",
    "workspace_withdrawn": "This workspace is withdrawn.",
}


class AdmissionRejected(Exception):
    """A route's locally validated command cannot be accepted."""

    def __init__(self, response):
        self.response = response
        super().__init__("The command was not accepted")


def capture_history(workspace, playlist_id, *, storage=None):
    """Copy only this target's history and revision; never copy authentication."""
    store = HistoryStore(session=storage)
    binding = store.capture(workspace.id, get_history_scope(session), [playlist_id],
                            legacy=session.get(PLAYLIST_STATES_KEY))
    mapping = store.session_for(workspace.id, binding["scope"], [playlist_id],
                                legacy=binding["imports"], expected_revisions=binding["revisions"])
    return binding, mapping


def capture_direct_history(workspace, playlist_id, kind, *, storage=None):
    """Preserve the direct action's authored rejection when its local history is unusable."""
    try:
        return capture_history(workspace, playlist_id, storage=storage)
    except StateError as error:
        status, code, message, retryable = LivePlaylistService.preflight_failure(error)
        payload, status = direct_response_payload(direct_rejected_result(
            kind, error_code=code, http_status=status, retryable=retryable, message=message,
        ), kind)
        raise AdmissionRejected((jsonify(payload), status)) from error


def _blocking_operation(workspace, error):
    """Name the blocking operation only to the user who owns it."""
    return {"operation_id": error.operation_id} if error.owner_id == workspace.id else {}


def enqueue_command(workspace, kind, intent, build, *, schedule_id=None, before_insert=None,
                    record_workshop_request=False):
    """Reply with one owned operation, replaying the same key before local capture.

    ``build`` returns a validated Pydantic command and its optional scoped
    history binding. It may read local data, but must never contact Spotify.
    """
    key = request.headers.get("Idempotency-Key")
    if key is not None and (not key.strip() or len(key) > 128):
        return jsonify(error_payload("Use an idempotency key of 1 to 128 characters.", 400)), 400

    connection = workspace.spotify_connection
    grant = (connection.id, connection.credential_generation, connection.control_generation)

    def factory(storage):
        # These facts came from the signed-in request. Under the workspace lock,
        # a stale request cannot enter the queue using a replacement grant.
        require_current_grant(*grant, storage=storage, workspace_id=workspace.id)
        # The repository has resolved the key and checked outstanding capacity
        # under its owner lock. Only a new interactive command reaches build.
        with current_app.extensions["interactive_queue_limit"]:
            command, history = build(storage)
        payload = {"version": 1, "command": command.model_dump(mode="json")}
        if history is not None:
            payload["history"] = history
        if record_workshop_request and kind == "workshop_commit" and key is not None:
            # get_json cached the original bytes before parsing the browser body.
            digest = sha256(request.get_data()).hexdigest()
            payload[REQUEST_PROOF_FIELD] = build_request_proof(digest, grant)
        return getattr(command, "reserved_targets", [command.playlist_id]), payload

    repository = OperationRepository()
    try:
        accepted = repository.enqueue(kind=kind, workspace_id=workspace.id, intent=intent, command_factory=factory,
                                      request_key=key, schedule_id=schedule_id, before_insert=before_insert)
    except SpotifyDispatchBlocked:
        return jsonify(error_payload("Reload the current Spotify connection.", 409,
                                     error_code="spotify_not_connected", retryable=False)), 409
    except WorkspaceAdmissionBlocked as error:
        return jsonify(error_payload(_WORKSPACE_REFUSALS[error.code], 409, error_code=error.code, retryable=False)), 409
    except AdmissionRejected as error:
        return error.response
    except PlaylistNeedsReview as error:
        message = "In Workshop, open Tools and select Review playlist hold."
        if error.owner_id == workspace.id:
            message = "An earlier operation needs review. Restore or resolve it first. " + message
        return jsonify(error_payload(
            message, 409,
            error_code="playlist_needs_review", retryable=False, reason="needs_attention",
            **_blocking_operation(workspace, error))), 409
    except BusyOperation as error:
        payload, status = busy_error("An operation is using this playlist. Try again.",
                                     **_blocking_operation(workspace, error))
        return jsonify(payload), status
    except RequestKeyConflict:
        return jsonify(error_payload("This idempotency key belongs to different changes.", 409,
                                     error_code="request_key_conflict", retryable=False)), 409
    except OutstandingOperationLimit as error:
        return jsonify(error_payload(str(error), 429, error_code=error.code, retryable=True)), 429
    location = url_for("api.operation_status", operation_id=accepted.id)
    return jsonify({"success": True, "category": "info", "message": "Operation accepted.",
                    "operation_id": accepted.id, "operation": repository.get_owned(workspace.id, accepted.id)}), 202, {
        "Location": location,
    }
