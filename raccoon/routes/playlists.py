"""
Playlist summaries and reviewed live playlist actions.
"""

import logging

from flask import jsonify, request, session

from raccoon.routes import (
    api_bp,
    context_preflight,
    json_error,
    json_reply,
    no_store,
    require_auth_and_db,
    require_session_and_db,
)
from raccoon.routes.playlist_refresh import playlist_refresh_requested
from raccoon.routes.queue import enqueue_command
from raccoon.services import PlaylistError, PlaylistService
from raccoon.services.live_action_context_service import (
    INSPECTION_KINDS,
    ContextRequestError,
    InspectRequestError,
    LiveActionContextService,
    context_kind,
    inspection_payload,
    inspection_rejected,
    parse_context_request,
    parse_inspect_request,
)
from raccoon.services.live_metadata_service import LiveMetadataService
from raccoon.services.live_operation_service import (
    direct_rejected_result,
    direct_response_payload,
    preflight_error_code,
)
from raccoon.services.live_playlist_service import LivePlaylistService
from raccoon.services.live_review_bindings import (
    ReviewBindingError,
    invalid_binding_result,
    request_binding,
)
from raccoon.services.live_review_context import context_unavailable, failure_rejected, read_failure
from raccoon.services.operations.commands.schemas import VisibilityCommand
from raccoon.services.operations.history import HistoryStore, get_history_scope
from raccoon.services.page_context_service import playlist_row
from raccoon.services.playlist_preference_service import (
    PlaylistPreferenceService,
)
from raccoon.services.state_service import StateError

logger = logging.getLogger(__name__)


@api_bp.route("/user-playlists")
@require_auth_and_db
def api_user_playlists(api=None, workspace=None):
    """Return the user's editable playlists as JSON; ``?refresh=1`` skips the cache."""
    try:
        playlist_service = PlaylistService(api)
        playlists = playlist_service.get_user_playlists(skip_cache=playlist_refresh_requested())

        # Apply user preferences (favorites first, hidden excluded)
        try:
            preferences = (
                PlaylistPreferenceService
                .get_workspace_preferences(workspace.id)
            )
            if preferences:
                favs, visible, _hidden = (
                    PlaylistPreferenceService
                    .apply_preferences(
                        playlists, preferences
                    )
                )
                playlists = favs + visible
        except Exception:
            pass  # Fall back to default order

        result = [playlist_row(playlist) for playlist in playlists]

        logger.debug(f"API returned {len(result)} playlists")
        return jsonify({"success": True, "playlists": result})
    except PlaylistError as e:
        logger.error(
            f"Failed to fetch playlists for API: {e}"
        )
        return json_error(
            "Failed to fetch playlists.", 500
        )


def _visibility_response(result):
    payload, status_code = direct_response_payload(result, "privacy")
    return jsonify(payload), status_code


def _visibility_preflight(message, status_code):
    return _visibility_response(direct_rejected_result(
        "privacy", error_code=preflight_error_code(status_code),
        http_status=status_code, retryable=status_code in (401, 503), message=message,
    ))


@api_bp.route(
    "/playlist/<playlist_id>/toggle-visibility",
    methods=["POST"],
)
@require_session_and_db(on_preflight_error=_visibility_preflight)
def toggle_visibility(
    playlist_id, workspace=None
):
    """Queue explicit visibility intent for worker authorization and verification."""
    data = request.get_json(silent=True)
    try:
        binding = request_binding(request, "privacy")
    except ReviewBindingError:
        return _visibility_response(invalid_binding_result("privacy"))
    public = data.get("public") if isinstance(data, dict) else None
    if type(public) is not bool:
        return _visibility_response(direct_rejected_result(
            "privacy", error_code="invalid_public", http_status=400,
            message="The 'public' field must be true or false.",
        ))
    command = VisibilityCommand(playlist_id=playlist_id, public=public, reviewed=binding)
    return enqueue_command(workspace, "visibility", command.model_dump(mode="json"), lambda _storage: (command, None))


def _live_context_body():
    # Read outside the fallback so Flask still handles the request body's 413.
    raw = request.get_json(silent=True)
    try:
        if isinstance(raw, dict) and raw.get("kind") == "shuffle" and raw.get("exact_order") is True:
            _, options = parse_context_request({k: v for k, v in raw.items() if k != "exact_order"})
            return ("exact_shuffle", options), None
        return parse_context_request(raw), None
    except ContextRequestError as error:
        return None, json_reply(error.reply())
    except Exception:
        logger.exception("Failed to parse a live action review")
        return None, json_reply(context_unavailable(context_kind(raw)))


@api_bp.route("/playlist/<playlist_id>/live-context", methods=["POST"])
@no_store
@require_auth_and_db(on_preflight_error=context_preflight(), parse_body=_live_context_body)
def live_context(playlist_id, api=None, workspace=None, body=None):
    """Review one Library or Workshop live action."""
    kind, data = body
    try:
        if kind == "exact_shuffle":
            from raccoon.routes.shuffle import review_shuffle

            return review_shuffle(playlist_id, workspace, api, *data)
        history = session
        if kind == "undo":
            history = HistoryStore().session_for(workspace.id, get_history_scope(session), [playlist_id],
                                                 legacy=session.get("playlist_states"))
        reply = LiveActionContextService(api).resolve_parsed(playlist_id, workspace, history, kind, data)
    except StateError as error:
        reply = failure_rejected(kind, read_failure(error))
    except Exception:
        logger.exception("Live action review unavailable for %s", playlist_id)
        reply = context_unavailable(kind)
    return json_reply(reply)


def _inspection_preflight(message, status_code):
    return json_reply(inspection_rejected(
        request.get_json(silent=True), preflight_error_code(status_code), status_code,
        f"{message} This check did not run, so earlier results remain unverified.",
    ))


def _inspect_live_body():
    body = request.get_json(silent=True)
    try:
        return parse_inspect_request(body), None
    except InspectRequestError:
        return None, json_reply(inspection_rejected(
            body, "invalid_request", 400,
            "This check request is not valid. Earlier results remain unverified.",
        ))


@api_bp.route("/playlist/<playlist_id>/inspect-live", methods=["POST"])
@no_store
@require_auth_and_db(on_preflight_error=_inspection_preflight, parse_body=_inspect_live_body)
def inspect_live(playlist_id, api=None, workspace=None, body=None):
    """Observe current Spotify state against retained intent; never writes or replays."""
    kind, desired = body
    try:
        if kind == "privacy":
            result = LiveMetadataService(api).inspect_visibility(
                playlist_id, workspace, desired_public=desired,
            )
        else:
            result = LivePlaylistService(api).inspect_tracks(
                playlist_id, workspace, desired_track_uris=desired,
            )
    except Exception:
        logger.exception("Live inspection unavailable for %s", playlist_id)
        return json_reply(inspection_rejected(
            request.get_json(silent=True), "inspection_failed", 502,
            "The current playlist could not be checked. Earlier results remain unverified.",
        ))
    return json_reply(inspection_payload(result, INSPECTION_KINDS[kind]))
