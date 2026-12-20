"""Shuffle and undo form actions with verified direct track and history outcomes."""

import secrets
import time
from contextlib import ExitStack

from flask import jsonify, request, session
from pydantic import ValidationError

from raccoon.routes import api_bp, json_error, json_reply, require_session_and_db
from raccoon.routes.proof_scope import spotify_grant_scope
from raccoon.routes.queue import AdmissionRejected, capture_direct_history, enqueue_command
from raccoon.schemas import parse_shuffle_request
from raccoon.services import agent_reorder
from raccoon.services.agent_read import ToolError, utc_text
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.agent_reorder_reader import read_preview_baseline
from raccoon.services.agent_reorder_review import pin_evidence
from raccoon.services.live_action_context_service import LiveActionContextService
from raccoon.services.live_operation_service import (
    DIRECT_ENDPOINT_KINDS,
    DirectFailure,
    direct_rejected_result,
    preflight_error_code,
)
from raccoon.services.live_playlist_service import LivePlaylistService
from raccoon.services.live_review_bindings import (
    DIGEST,
    ReviewBindingError,
    fingerprint,
    invalid_binding_result,
    request_binding,
)
from raccoon.services.live_review_context import failure_rejected, read_failure
from raccoon.services.operations.commands.schemas import ShuffleCommand, UndoCommand, WorkshopCommitCommand
from raccoon.services.owner.direct import sample_shuffle
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.state_service import StateError, StateService

_REVIEWS = "library_shuffle_reviews"
_CHANGED = "This shuffle changed or expired. Review the playlist again."


def review_shuffle(playlist_id, workspace, api, algorithm, options):
    from raccoon.routes.owner import BrowserRead

    login = spotify_grant_scope(workspace)
    if not login:
        return json_error(_CHANGED, 409)
    try:
        observed = read_preview_baseline(api, playlist_id, workspace.spotify_connection.spotify_id)
        view = LiveActionContextService._shuffle(playlist_id, observed, algorithm, options)
        order, sources, pins, expires = sample_shuffle(
            BrowserRead(workspace.id), playlist_id, observed, algorithm, options,
        )
        view["action"]["order"] = order
        if order["changes_spotify"]:
            command = agent_reorder.reorder_command(playlist_id, observed, sources, pins, triggered_by=None)
            ref, key = secrets.token_hex(32), secrets.token_hex(32)
            now = time.time()
            pending = {k: v for k, v in session.get(_REVIEWS, {}).items() if v["expires"] > now and v["login"] == login}
            pending[ref] = {"login": login, "expires": expires.timestamp(), "key": key,
                            "command": command.model_dump(mode="json")}
            session[_REVIEWS] = dict(list(pending.items())[-5:])
            order.update(preview_ref=ref, request_key=key, expires_at=utc_text(expires))
        return jsonify(success=True, context=view)
    except (ReorderRejected, ToolError, ValidationError):
        return json_error("Cannot verify this order. Check the pins, playlist and recent activity.", 409)
    except Exception as error:
        return json_reply(failure_rejected("shuffle", read_failure(error)))


def _confirm_order(playlist_id, workspace):
    from raccoon.routes.owner import BrowserRead

    decision = request.get_json(silent=True)
    if (not isinstance(decision, dict) or set(decision) != {"preview_ref", "confirmed"}
            or not isinstance(decision["preview_ref"], str) or not DIGEST.fullmatch(decision["preview_ref"])
            or decision["confirmed"] is not True):
        return json_error("Confirm the exact shuffle shown in the review.", 400)
    ref = decision["preview_ref"]
    login, key = spotify_grant_scope(workspace), request.headers.get("Idempotency-Key")
    if not login or not key:
        return json_error(_CHANGED, 409)
    saved = session.get(_REVIEWS, {}).get(ref)
    with ExitStack() as locks:
        def build(storage):
            # The repository resolves an identical replay before consulting the short-lived review.
            if (not saved or saved["expires"] <= time.time() or saved["login"] != login or saved["key"] != key
                    or saved["command"]["playlist_id"] != playlist_id):
                raise AdmissionRejected(json_error(_CHANGED, 409))
            if not lock_configuration_targets(locks, [playlist_id], session=storage):
                raise AdmissionRejected(json_error("Playlist busy. Try again shortly.", 409))
            command = WorkshopCommitCommand.model_validate(saved["command"])
            pins = agent_reorder._pins(storage, BrowserRead(workspace.id), playlist_id)
            if fingerprint(pin_evidence(pins)) != command.reviewed_pin_revision:
                raise AdmissionRejected(json_error(_CHANGED, 409))
            binding, _ = capture_direct_history(workspace, playlist_id, "shuffle", storage=storage)
            return command, binding

        intent = {"playlist_id": playlist_id, "reviewed_scope": fingerprint(["library-shuffle", ref, login])}
        return enqueue_command(workspace, "workshop_commit", intent, build)


def _respond(result):
    body = {key: value for key, value in result.items() if key != "http_status"}
    complete = result["operation"]["aggregate_status"] == "complete" and result["status"] == "success"
    body["success"] = complete
    if not complete:
        body["category"] = "error"
    return jsonify(body), result["http_status"]


def _preflight(message, status_code):
    return _respond(
        direct_rejected_result(
            DIRECT_ENDPOINT_KINDS[request.endpoint],
            error_code=preflight_error_code(status_code),
            http_status=status_code,
            retryable=status_code in (401, 503),
            message=message,
        )
    )


@api_bp.route("/shuffle/<playlist_id>", methods=["POST"])
@require_session_and_db(on_preflight_error=_preflight)
def shuffle(playlist_id, workspace=None):
    if request.is_json:
        return _confirm_order(playlist_id, workspace)
    # Optional reviewed binding: absent leaves the request unbound; a malformed one never reads Spotify.
    try:
        reviewed = request_binding(request, "shuffle")
    except ReviewBindingError:
        return _respond(invalid_binding_result("shuffle"))
    try:
        parsed = parse_shuffle_request(request.form.to_dict())
    except (ValidationError, ValueError):
        return _respond(
            direct_rejected_result(
                "shuffle",
                error_code="invalid_request",
                http_status=400,
                message="Check the shuffle method and its options.",
            )
        )
    command = ShuffleCommand(playlist_id=playlist_id, algorithm=parsed.algorithm,
                             params=parsed.get_algorithm_params(), reviewed=reviewed)

    def build(storage):
        binding, _mapping = capture_direct_history(workspace, playlist_id, "shuffle", storage=storage)
        return command, binding

    return enqueue_command(workspace, "shuffle", command.model_dump(mode="json"), build)


@api_bp.route("/undo/<playlist_id>", methods=["POST"])
@require_session_and_db(on_preflight_error=_preflight)
def undo(playlist_id, workspace=None):
    try:
        reviewed = request_binding(request, "undo")
    except ReviewBindingError:
        return _respond(invalid_binding_result("undo"))

    def build(storage):
        binding, mapping = capture_direct_history(workspace, playlist_id, "undo", storage=storage)
        try:
            selection = StateService.peek_undo(mapping, playlist_id)
            LivePlaylistService.validate_order(selection.desired_uris)
        except (StateError, DirectFailure) as error:
            raise AdmissionRejected(_history_error(error, "undo")) from error
        return UndoCommand(playlist_id=playlist_id, selection=selection.state_dict(), reviewed=reviewed), binding

    return enqueue_command(workspace, "undo", {"playlist_id": playlist_id, "reviewed": reviewed}, build)


def _history_error(error, kind):
    status, code, message, retryable = LivePlaylistService.preflight_failure(error)
    return _respond(direct_rejected_result(kind, error_code=code, http_status=status,
                                            retryable=retryable, message=message))
