"""
Playlist pair (archive) routes.

Manages playlist-archive pairings and archive operations.
"""

import logging

from flask import jsonify, request, session
from pydantic import ValidationError

from raccoon.enums import ActivityType
from raccoon.routes import (
    api_bp,
    json_error,
    json_reply,
    json_success,
    log_activity,
    require_auth_and_db,
    require_session_and_db,
    validate_json,
)
from raccoon.routes import unarchive as archive_reviews
from raccoon.routes.asset_queue import admit_asset
from raccoon.routes.finalizer_queue import admit_finalizer
from raccoon.routes.queue import AdmissionRejected, enqueue_command
from raccoon.schemas.playlist_pair_requests import (
    CreatePairRequest,
    UnarchiveTracksRequest,
    UpdatePairRequest,
)
from raccoon.schemas.workshop_finalize_requests import (
    FinalizeArchiveRequest,
    FinalizeRestoreRequest,
)
from raccoon.services.api_response import busy_error, error_payload, linked_run_error
from raccoon.services.operations.commands.archive_move import ArchiveMoveRejected, capture_unarchive
from raccoon.services.operations.history import HistoryStore, get_history_scope
from raccoon.services.playlist_lock import PlaylistBusyError
from raccoon.services.playlist_pair_service import (
    PlaylistPairNotFoundError,
    PlaylistPairService,
)
from raccoon.services.scheduler_service import LinkedRunUnderWay
from raccoon.services.state_service import PLAYLIST_STATES_KEY, StateError
from raccoon.services.workshop_finalize_service import (
    WorkshopFinalizeResult,
    WorkshopFinalizeService,
)
from raccoon.spotify.exceptions import SpotifyError

logger = logging.getLogger(__name__)


# The playlist-items resource names the nested object "track" on the legacy
# response shape and "item" on the current one. Readers accept whichever
# arrives, so a field filter has to ask for both -- naming only one strips the
# other back out of the response, yielding an empty list rather than an error.
_TRACK_SHAPE = "id,name,uri,artists(name),album(name,images),duration_ms"
PLAYLIST_ITEM_FIELDS = f"items(track({_TRACK_SHAPE}),item({_TRACK_SHAPE}))"


@api_bp.route(
    "/playlist/<playlist_id>/pair", methods=["GET"]
)
@require_auth_and_db
def get_pair(playlist_id, api=None, workspace=None):
    """Get archive pair info for a playlist."""
    pair = PlaylistPairService.get_pair_for_playlist(
        workspace.id, playlist_id
    )
    if not pair:
        return jsonify({"success": True, "paired": False})

    return jsonify({
        "success": True,
        "paired": True,
        "pair": pair.to_dict(),
    })


@api_bp.route(
    "/playlist/<playlist_id>/pair", methods=["POST"]
)
@require_session_and_db
def create_pair(playlist_id, api=None, workspace=None):
    """Accept one owned archive creation/association without provider I/O."""
    req, error = validate_json(CreatePairRequest)
    if error:
        return error
    return admit_asset(workspace, playlist_id, "pair_create", {
        "create_new": req.create_new,
        "target_playlist_name": req.production_playlist_name,
        "asset_playlist_id": None if req.create_new else req.archive_playlist_id,
        "asset_playlist_name": None if req.create_new else req.archive_playlist_name,
    })


@api_bp.route(
    "/playlist/<playlist_id>/pair", methods=["PATCH"]
)
@require_auth_and_db
def update_pair(playlist_id, api=None, workspace=None):
    """Update archive pair settings."""
    req, err = validate_json(UpdatePairRequest)
    if err:
        return err

    try:
        pair = PlaylistPairService.update_pair(
            workspace.id,
            playlist_id,
            auto_archive_on_remove=(
                req.auto_archive_on_remove
            ),
        )
        return json_success(
            "Pair settings updated",
            pair=pair.to_dict(),
        )
    except PlaylistPairNotFoundError:
        return json_error("No pair found", 404)
    except PlaylistBusyError:
        return json_reply(busy_error())
    except Exception as e:
        logger.error("Failed to update pair: %s", e)
        return json_error(
            "Failed to update pair settings", 500
        )


@api_bp.route(
    "/playlist/<playlist_id>/pair", methods=["DELETE"]
)
@require_auth_and_db
def delete_pair(playlist_id, api=None, workspace=None):
    """Remove the archive pair for a playlist."""
    try:
        PlaylistPairService.delete_pair(
            workspace.id, playlist_id
        )
        log_activity(
            workspace_id=workspace.id,
            activity_type=ActivityType.PAIR_DELETE,
            description="Removed archive pairing",
            playlist_id=playlist_id,
        )
        return json_success("Archive pair removed")
    except LinkedRunUnderWay as error:
        return json_reply(linked_run_error(error))
    except PlaylistPairNotFoundError:
        return json_error("No pair found", 404)
    except PlaylistBusyError:
        return json_reply(busy_error())


def _rejected(count_key):
    def respond(message, status_code):
        result = WorkshopFinalizeResult.request_rejected(
            request.get_json(silent=True), message, status_code, count_key
        )
        return jsonify(result.to_dict()), result.http_status

    return respond


_archive_rejected = _rejected("archived_count")
_restore_rejected = _rejected("restored_count")


def _finalize_archive_task(playlist_id, workspace, *, restore):
    rejected = _restore_rejected if restore else _archive_rejected
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return rejected("Request body must be a JSON object.", 400)
    schema = FinalizeRestoreRequest if restore else FinalizeArchiveRequest
    try:
        req = schema(**data)
    except ValidationError:
        return rejected(
            "Review the source changes again; the captured task is incomplete or invalid.", 400
        )
    if not req.inspect_only:
        return admit_finalizer(workspace, playlist_id,
                               "workshop_finalize_restore" if restore else "workshop_archive_append", req)
    from raccoon.routes import require_auth

    api = require_auth()
    if api is None:
        return rejected("Please log in first.", 401)
    service = WorkshopFinalizeService(api)
    finalize = service.finalize_restore if restore else service.append_archive
    result = finalize(playlist_id, workspace, **req.model_dump(exclude={"source_review"}))
    return jsonify(result.to_dict()), result.http_status


@api_bp.route("/playlist/<playlist_id>/pair/archive", methods=["POST"])
@require_session_and_db(on_preflight_error=_archive_rejected)
def archive_tracks(playlist_id, workspace=None):
    """Append the captured occurrences and verify the complete archive order."""
    return _finalize_archive_task(playlist_id, workspace, restore=False)


@api_bp.post("/playlist/<playlist_id>/pair/unarchive/preview")
@require_auth_and_db(parse_body=lambda: archive_reviews.parse(archive_reviews.Review))
def preview_unarchive(playlist_id, api=None, workspace=None, body=None):
    return archive_reviews.review(playlist_id, body, workspace, api)


@api_bp.post("/playlist/<playlist_id>/pair/unarchive/confirm")
@require_session_and_db
def confirm_unarchive(playlist_id, workspace=None):
    return archive_reviews.confirm(playlist_id, workspace)


@api_bp.route(
    "/playlist/<playlist_id>/pair/unarchive",
    methods=["POST"],
)
@require_session_and_db
def unarchive_tracks(playlist_id, workspace=None):
    """Accept an exact owned archive move without authenticating Spotify."""
    req, err = validate_json(UnarchiveTracksRequest)
    if err:
        return err

    def build(storage):
        try:
            command = capture_unarchive(storage, workspace.id, playlist_id, req.track_uris)
            history = HistoryStore(session=storage).capture(
                workspace.id, get_history_scope(session), command.reserved_targets,
                legacy=session.get(PLAYLIST_STATES_KEY),
            )
            return command, history
        except ArchiveMoveRejected as error:
            body = error_payload(error.message, error.http_status, error_code=error.code, retryable=error.retryable)
            raise AdmissionRejected((jsonify(body), error.http_status)) from error
        except StateError as error:
            body = error_payload(
                "The saved playlist history is unavailable. Review it before moving tracks.",
                409, error_code="history_unavailable", retryable=False,
            )
            raise AdmissionRejected((jsonify(body), 409)) from error

    return enqueue_command(workspace, "unarchive", {"playlist_id": playlist_id, "track_uris": req.track_uris}, build)


@api_bp.route("/playlist/<playlist_id>/pair/finalize-restore", methods=["POST"])
@require_session_and_db(on_preflight_error=_restore_rejected)
def finalize_restore(playlist_id, workspace=None):
    """Verify target membership before removing all source URI occurrences."""
    return _finalize_archive_task(playlist_id, workspace, restore=True)


@api_bp.route(
    "/playlist/<playlist_id>/pair/archive-tracks",
    methods=["GET"],
)
@require_auth_and_db
def list_archive_tracks(
    playlist_id, api=None, workspace=None
):
    """List tracks in the archive playlist."""
    pair = PlaylistPairService.get_pair_for_playlist(
        workspace.id, playlist_id
    )
    if not pair:
        return json_error("No archive pair found", 404)

    try:
        track_fields = PLAYLIST_ITEM_FIELDS

        # Get total count first (cheap call, minimal items)
        # Spotify API rejects limit=0; use limit=1 instead
        count_result = api.get_playlist_items_raw(
            pair.archive_playlist_id,
            fields="total",
            limit=1,
        )
        total = count_result.get("total", 0)

        # Fetch only the last 25 (most recently archived)
        display_limit = 25
        offset = max(0, total - display_limit)
        results = api.get_playlist_items_raw(
            pair.archive_playlist_id,
            fields=track_fields,
            limit=display_limit,
            offset=offset,
        )

        tracks = []
        for position, item in enumerate(results.get("items", []), offset + 1):
            track = (
                item.get("track") or item.get("item")
            )
            if not track or not track.get("uri"):
                continue
            artists = [
                a["name"]
                for a in track.get("artists", [])
            ]
            album = track.get("album", {})
            images = album.get("images", [])
            tracks.append({
                "archive_position": position,
                "id": track.get("id"),
                "name": track.get("name"),
                "uri": track.get("uri"),
                "artists": artists,
                "album_name": album.get("name", ""),
                "album_image_url": (
                    images[0]["url"] if images else ""
                ),
                "duration_ms": track.get(
                    "duration_ms", 0
                ),
            })

        return jsonify({
            "success": True,
            "tracks": tracks,
            "total": total,
        })
    except SpotifyError:
        raise
    except Exception as e:
        logger.error(
            "Failed to list archive tracks: %s", e
        )
        return json_error(
            "Failed to load archive tracks", 500
        )
