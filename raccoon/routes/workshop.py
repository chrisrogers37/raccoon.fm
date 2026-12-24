"""
Workshop API: preview shuffle, commit,
search, external playlist loading, and session persistence.
"""

import logging
import re

from flask import jsonify, request, session
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from raccoon import is_db_available
from raccoon.error_handlers import format_validation_error, json_error_response
from raccoon.models.db import TrackLock, db
from raccoon.routes import (
    api_bp,
    get_db_workspace,
    json_error,
    json_success,
    no_store,
    require_auth_and_db,
    require_session_and_db,
    validate_json,
)
from raccoon.routes.proof_scope import proof_read_scope_changed, proof_read_scope_error
from raccoon.routes.queue import AdmissionRejected, capture_direct_history, enqueue_command
from raccoon.schemas import (
    ExternalPlaylistRequest,
    WorkshopCommitRequest,
    WorkshopSearchRequest,
    parse_shuffle_request,
)
from raccoon.schemas.requests import search_page_fits
from raccoon.services import (
    PlaylistAccessError,
    PlaylistError,
    PlaylistService,
    ShuffleService,
    WorkshopSessionError,
    WorkshopSessionLimitError,
    WorkshopSessionNotFoundError,
    WorkshopSessionService,
)
from raccoon.services.base import is_commit_failure
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.schemas import WorkshopCommitCommand
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.storage_limits import StorageLimitReached
from raccoon.services.workshop_commit_service import (
    WorkshopCommitService,
    WorkshopTargetResult,
)
from raccoon.services.workshop_draft_identity import valid_map
from raccoon.services.workshop_finalize_service import WorkshopFinalizeService
from raccoon.services.workshop_recovery import capture_source_plan, pending_source_save
from raccoon.services.workshop_request_status import lookup_request_status
from raccoon.services.workshop_save_plan import large_workshop_order, plan_workshop_save
from raccoon.services.workshop_session_service import WorkshopSessionConflict
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS, TOO_MANY_TRACKS, unsupported_item
from raccoon.spotify.exceptions import (
    SpotifyError,
    SpotifyPlaylistReadUnsettled,
    SpotifyRefreshUnavailable,
    UnsupportedImport,
    spotify_failure_of,
)
from raccoon.spotify.url_parser import (
    parse_spotify_playlist_url,
)

logger = logging.getLogger(__name__)


def _workshop_preview_shuffle_body():
    data = request.get_json()
    if not isinstance(data, dict) or not data:
        return None, json_error("Request body must be JSON.", 400)

    shuffle_request = parse_shuffle_request(data)
    tracks = data.get("tracks")
    if not tracks or not isinstance(tracks, list):
        return None, json_error(
            "Request must include 'tracks' array.", 400
        )
    if len(tracks) > MAX_PLAYLIST_TRACKS:
        return None, json_error(TOO_MANY_TRACKS, 400)
    return (shuffle_request, tracks), None


@api_bp.route(
    "/workshop/<playlist_id>/preview-shuffle",
    methods=["POST"],
)
@require_auth_and_db(parse_body=_workshop_preview_shuffle_body)
def workshop_preview_shuffle(playlist_id, api=None, workspace=None, body=None):
    """
    Run a shuffle algorithm on client-provided tracks and
    return the new order WITHOUT saving to Spotify.
    """
    shuffle_request, tracks = body

    algorithm = ShuffleService.get_algorithm(shuffle_request.algorithm)
    params = shuffle_request.get_algorithm_params()
    shuffled = ShuffleService.execute_occurrences(
        shuffle_request.algorithm, tracks, params,
        locked_positions=shuffle_request.locked_positions,
    )

    logger.info(
        f"Preview shuffle for playlist {playlist_id} "
        f"with {shuffle_request.algorithm}"
    )

    return jsonify({
        "success": True,
        "shuffled_uris": shuffled.uris,
        "shuffled_sources": shuffled.sources,
        "algorithm_name": algorithm.name,
    })


def _commit_preflight_error(message, status_code):
    """Report a rejected request before the commit service can write anything."""
    result = WorkshopTargetResult(
        "not_written",
        message,
        status_code,
        "preflight_failed",
        requires_refresh=False,
        retryable=True,
    )
    return jsonify(result.to_dict()), result.http_status


@api_bp.route("/workshop/<playlist_id>/commit", methods=["POST"])
@require_session_and_db(on_preflight_error=_commit_preflight_error)
def workshop_commit(playlist_id, workspace=None):
    """Validate and serialize a target-only Workshop commit."""
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _commit_preflight_error("Request body must be a JSON object.", 400)
    if "baseline_track_uris" not in data:
        result = WorkshopTargetResult(
            "not_written",
            "Load the current playlist before saving this draft.",
            400,
            "baseline_required",
            True,
        )
        return jsonify(result.to_dict()), result.http_status
    data = dict(data)
    source_plan = data.pop('source_plan', None)
    try:
        commit_request = WorkshopCommitRequest(**data)
    except ValidationError as error:
        return _commit_preflight_error(
            f"Validation error: {format_validation_error(error)}", 400
        )
    if commit_request.reviewed_mode is not None:
        plan = plan_workshop_save(
            commit_request.baseline_track_uris, commit_request.track_uris,
            commit_request.sources, commit_request.baseline_added_at, commit_request.baseline_snapshot_id,
            reviewed_mode=commit_request.reviewed_mode,
        )
        error = plan.error or ("review_mode_changed" if plan.mode != commit_request.reviewed_mode else None)
        if error:
            result = WorkshopCommitService.save_plan_failure(error)
            return jsonify(result.to_dict()), result.http_status
    baseline = commit_request.baseline_track_uris
    sources = commit_request.sources
    dates = commit_request.baseline_added_at
    replacement = commit_request.reviewed_mode == "replace"
    # Existing reviewed moves already carry the snapshot and the exact date mapping.
    # Recover the same guarantee for legacy small, unique, dated permutations.
    dated_order = bool(
        commit_request.reviewed_mode is None and baseline and len(baseline) <= 100
        and len(set(baseline)) == len(baseline) and sources and len(sources) == len(baseline)
        and None not in sources and dates and all(dates)
    )

    command = WorkshopCommitCommand(
        playlist_id=playlist_id, preserve_dated_order=dated_order,
        # Preserve the existing idempotency intent. Only large pure reorders
        # already included a pin revision before server-side capture.
        membership_pin_revision=fingerprint([]) if replacement and large_workshop_order(baseline, sources) else None,
        **commit_request.model_dump(),
    )

    def build(storage):
        incremental = command.reviewed_mode in ("add", "remove")
        if dated_order or replacement or incremental:
            from raccoon.services.worker_control import WorkerControlClient, review_worker_ready

            worker = WorkerControlClient().registrations([])
            if not review_worker_ready(worker, "workshop_review_version"):
                raise AdmissionRejected(_commit_preflight_error("Reviewed saves are temporarily unavailable.", 503))
        captured = command
        if incremental or replacement:
            from raccoon.services.agent_reorder_review import pin_evidence
            from raccoon.services.track_lock_service import ObservedPinRows, TrackLockConflict, TrackLockService

            pins = storage.scalars(select(TrackLock).where(
                TrackLock.workspace_id == workspace.id, TrackLock.spotify_playlist_id == playlist_id,
                TrackLockService._active_filter(),
            )).all()
            if pins and replacement:
                raise AdmissionRejected(_commit_preflight_error(
                    "Replacing the playlist would reset pinned copies. Review the pinned tracks first.", 409,
                ))
            if pins:
                rows = ObservedPinRows(
                    [{"uri": uri, "added_at": stamp} for uri, stamp in zip(baseline, dates, strict=True)],
                    command.baseline_snapshot_id,
                )
                try:
                    locked = rows.resolve_locks(pins)
                except TrackLockConflict:
                    locked = {}
                if len(locked) != len(pins) or any(i >= len(sources) or sources[i] != i for i in locked):
                    raise AdmissionRejected(_commit_preflight_error(
                        "Keep each pinned copy in its original position or unpin it before saving.", 409,
                    ))
            captured = command.model_copy(update={"membership_pin_revision": fingerprint(pin_evidence(pins))})
        binding, _mapping = capture_direct_history(workspace, playlist_id, "workshop_commit", storage=storage)
        return captured, binding

    intent = command.model_dump(mode="json", exclude_none=True)
    if source_plan is not None:
        try:
            intent["source_plan"] = capture_source_plan(
                source_plan, playlist_id, command.track_uris, request.headers.get("Idempotency-Key"),
                workspace.spotify_connection,
            )
        except ValueError:
            return _commit_preflight_error("The linked playlist steps need a fresh review.", 400)
    return enqueue_command(workspace, "workshop_commit", intent, build, record_workshop_request=True)


@api_bp.get("/workshop/<playlist_id>/request-status")
@no_store
def workshop_request_status(playlist_id):
    """Read whether the exact original Workshop save was accepted."""
    unresolved = {"success": True, "status": "unresolved"}
    if not is_db_available():
        return jsonify(unresolved), 503
    try:
        workspace = get_db_workspace()
        if workspace is None:
            return json_error("Please log in first.", 401)

        if proof_read_scope_changed(workspace):
            return proof_read_scope_error()

        key = request.headers.get("Idempotency-Key", "")
        digest = request.headers.get("X-Workshop-Request-Digest", "")
        if request.args.getlist("kind") != ["workshop_commit"]:
            return json_error("Use the workshop_commit request kind.", 400)
        if not key.strip() or len(key) > 128:
            return json_error("Use an idempotency key of 1 to 128 characters.", 400)
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return json_error("Use a lowercase SHA-256 request digest.", 400)

        with Session(db.engine) as storage:
            return jsonify(lookup_request_status(storage, workspace, playlist_id, key, digest))
    except (SQLAlchemyError, SpotifyRefreshUnavailable):
        return jsonify(unresolved), 503


@api_bp.route("/workshop/<playlist_id>/current-state")
@require_auth_and_db
def workshop_current_state(playlist_id, api=None, workspace=None):
    """Read a complete current order without altering the draft or its history."""
    if proof_read_scope_changed(workspace):
        return proof_read_scope_error()
    result = WorkshopCommitService(api).read_current(playlist_id, workspace)
    data = result.to_dict()
    if result.http_status == 200 and "X-Spotify-Grant-Scope" in request.headers:
        if proof_read_scope_changed(workspace):
            return proof_read_scope_error()
        # The receipt lookup can walk the whole save history, so it runs only if nothing else blocks.
        data["recovery_blocked"] = (
            OperationRepository().workshop_recovery_blocked(workspace.id, playlist_id)
            or pending_source_save(db.session, workspace, playlist_id) is not None
        )
    return jsonify(data), result.http_status


@api_bp.route("/workshop/<playlist_id>/source-context")
@require_auth_and_db
def workshop_source_context(playlist_id, api=None, workspace=None):
    """Read named source scope before review without changing Spotify or the DB."""
    explicit = "raid" in request.args or "archive" in request.args
    body, status = WorkshopFinalizeService(api).source_context(
        playlist_id, workspace,
        raid=request.args.get("raid") == "1" if explicit else True,
        archive=request.args.get("archive") == "1" if explicit else True,
    )
    return jsonify(body), status


@api_bp.route("/workshop/search", methods=["POST"])
@require_auth_and_db
def workshop_search(api=None, workspace=None):
    """Search Spotify's catalog for tracks."""
    search_request, err = validate_json(
        WorkshopSearchRequest
    )
    if err:
        return err

    raw_tracks = api.search_tracks(
        query=search_request.query,
        limit=search_request.limit,
        offset=search_request.offset,
        skip_cache=True,
    )

    tracks = []
    for track in raw_tracks:
        if (not track.get("id") or track.get("uri") != f"spotify:track:{track['id']}" or unsupported_item(track)
                or track.get("is_local") or track.get("type", "track") != "track"):
            continue
        tracks.append({
            "id": track["id"],
            "name": track["name"],
            "uri": track["uri"],
            "duration_ms": track.get("duration_ms", 0),
            "artists": [
                artist.get("name", "Unknown")
                for artist in track.get("artists", [])
            ],
            "album_name": track.get("album", {}).get(
                "name", ""
            ),
            "album_image_url": (
                track.get("album", {})
                .get("images", [{}])[0]
                .get("url", "")
            ),
        })

    logger.info("Workshop search returned %d tracks", len(tracks))

    # A full page can have more results behind it, and the next page must
    # still end inside the results Spotify's search serves.
    next_offset = search_request.offset + search_request.limit
    more = len(raw_tracks) == search_request.limit and search_page_fits(
        next_offset, search_request.limit
    )

    return jsonify({
        "success": True,
        "tracks": tracks,
        "query": search_request.query,
        "offset": search_request.offset,
        "limit": search_request.limit,
        "more": more,
    })


# =============================================================================
# External Playlist Routes
# =============================================================================


def _external_tracks(playlist, revision):
    return jsonify({
        "success": True,
        "mode": "tracks",
        "source_revision": revision,
        "playlist": {
            "id": playlist.id,
            "name": playlist.name,
            "owner_id": playlist.owner_id,
            "description": playlist.description,
            "track_count": len(playlist),
        },
        "tracks": playlist.tracks,
    })


def _load_playlist_by_url(api, ext_request, current_user_id=None):
    """Load tracks from a specific playlist by URL/URI/ID."""
    playlist_id = parse_spotify_playlist_url(
        ext_request.url
    )
    if not playlist_id:
        return json_error(
            "Could not parse a playlist ID from the "
            "provided URL. Please use a Spotify "
            "playlist URL, URI, or ID.",
            400,
        )

    try:
        playlist_service = PlaylistService(api)
        try:
            playlist = playlist_service.get_playlist(
                playlist_id, import_for=current_user_id, source_position=ext_request.source_position,
            )
            is_restricted = playlist.listing_withheld
        except SpotifyPlaylistReadUnsettled:
            return json_error_response("The source changed or was incomplete. Reload it.", 409,
                                       error_code="source_changed")
        except UnsupportedImport:
            return json_error_response("This source contains unsupported tracks.", 409, error_code="unsupported_order")
        except PlaylistAccessError as error:
            if failure := spotify_failure_of(error):
                raise failure
            # Another user's playlist: in Development Mode, Spotify gives
            # the metadata but refuses the tracks, and their count.
            playlist = playlist_service.get_playlist_summary(playlist_id)
            is_restricted = True

        revision = None if is_restricted else fingerprint([
            playlist.id, playlist.owner_id, playlist.import_snapshot, playlist.total_tracks,
        ])
        if ext_request.source_position is not None:
            if revision != ext_request.source_revision:
                return json_error_response("The source changed. Reload it.", 409, error_code="source_changed")
            # A one-slot recheck must not overwrite the full listing in recent history.
            return _external_tracks(playlist, revision)

        if "external_playlist_history" not in session:
            session["external_playlist_history"] = []

        history = session["external_playlist_history"]
        track_count = (
            playlist.total_tracks
            if is_restricted
            else len(playlist)
        )
        entry = {
            "id": playlist.id,
            "name": playlist.name,
            "owner_id": playlist.owner_id,
            "track_count": track_count,
        }
        history = [
            h for h in history
            if h["id"] != playlist.id
        ]
        history.insert(0, entry)
        session["external_playlist_history"] = (
            history[:10]
        )
        session.modified = True

        if is_restricted:
            logger.info("External playlist listing restricted")
            return jsonify({
                "success": True,
                "mode": "restricted",
                "playlist": {
                    "id": playlist.id,
                    "name": playlist.name,
                    "owner_id": playlist.owner_id,
                    "description": playlist.description,
                    "track_count": playlist.total_tracks,
                },
                "tracks": [],
                "message": (
                    "Track listing unavailable for "
                    "this playlist. You can still "
                    "search for individual tracks "
                    "to add."
                ),
                "suggested_search": playlist.name,
            })

        logger.info("Loaded external playlist with %d tracks", len(playlist))

        return _external_tracks(playlist, revision)

    except PlaylistError as e:
        logger.error("Failed to load external playlist (%s)", type(e).__name__)
        return json_error(
            "Could not load playlist. "
            "It may be private or deleted.",
            404,
        )


def _search_playlists_by_query(api, ext_request):
    """Search for playlists by query string."""
    try:
        results = api.search_playlists(
            ext_request.query, limit=10
        )

        logger.info("External playlist search returned %d results", len(results))

        return jsonify({
            "success": True,
            "mode": "search",
            "playlists": results,
        })

    except SpotifyError:
        raise
    except Exception as e:
        logger.error("Playlist search failed (%s)", type(e).__name__)
        return json_error(
            "Search failed. Please try again.", 500
        )


@api_bp.route(
    "/workshop/load-external-playlist", methods=["POST"]
)
@require_auth_and_db
def workshop_load_external_playlist(
    api=None, workspace=None
):
    """Load tracks from an external playlist."""
    ext_request, err = validate_json(
        ExternalPlaylistRequest
    )
    if err:
        return err

    if ext_request.url:
        return _load_playlist_by_url(
            api, ext_request, current_user_id=workspace.spotify_connection.spotify_id
        )

    if ext_request.query:
        return _search_playlists_by_query(api, ext_request)

    return json_error(
        "Either 'url' or 'query' must be provided.", 400
    )


# =============================================================================
# Workshop Session Persistence Routes
# =============================================================================


def _session_failure(error, failed_message):
    """A session error as a 500: a failed commit gets ``failed_message``, never the driver's text."""
    if is_commit_failure(error):
        logger.error("Workshop session write failed: %s", error)
        return json_error(failed_message, 500)
    return json_error(str(error), 500)


def _draft_write_refusal(error):
    if isinstance(error, WorkshopSessionConflict):
        return json_error_response(str(error), 409, error_code="draft_revision_conflict")
    return json_error_response("Saved session not found.", 404, error_code="saved_draft_not_found")


@api_bp.route(
    "/workshop/<playlist_id>/sessions", methods=["GET"]
)
@require_auth_and_db
def list_workshop_sessions(
    playlist_id, api=None, workspace=None
):
    """List all saved workshop sessions for a playlist."""
    write_id = request.args.get("draft_write_id")
    receipt = {}
    if write_id is not None:
        if not _valid_draft_write_id(write_id):
            return json_error("Invalid saved draft write ID.", 400)
        receipt["applied_write_id"] = (
            write_id if WorkshopSessionService.has_write(workspace.id, playlist_id, write_id)
            else None
        )
    sessions = WorkshopSessionService.list_sessions(workspace.id, playlist_id)
    return jsonify({
        "success": True,
        "sessions": [ws.to_dict() for ws in sessions],
        **receipt,
    })


def _valid_draft_write_id(write_id):
    return isinstance(write_id, str) and re.fullmatch(
        r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", write_id,
    ) is not None


def _draft_revision(data):
    revision = data.get("expected_revision")
    if revision is None:
        return None, json_error("Refresh saved drafts and choose a revision to change.", 428)
    if not isinstance(revision, str) or not revision.strip() or len(revision) > 64:
        return None, json_error("Invalid saved draft revision.", 400)
    return revision, None


def _draft_occurrence_map(data, track_uris):
    """Validate the optional copy references. They never authorize a Spotify write."""
    mapping = data.get("occurrence_map")
    write_id = data.get("draft_write_id")
    if write_id is not None and (
        mapping is None or not _valid_draft_write_id(write_id)
    ):
        return None, json_error("Invalid saved draft write ID.", 400)
    if mapping is None:
        return None, None
    if "track_uris" not in data or not valid_map(mapping, track_uris):
        return None, json_error("Invalid saved draft occurrence map.", 400)
    return mapping, None


def _save_workshop_session_body():
    data = request.get_json()
    if not isinstance(data, dict) or not data:
        return None, json_error("Request body must be JSON.", 400)

    if not isinstance(data.get("session_name", ""), str):
        return None, json_error("Session name must be text.", 400)
    session_name = data.get("session_name", "").strip()
    track_uris = data.get("track_uris", [])

    if not session_name:
        return None, json_error("Session name is required.", 400)

    if not isinstance(track_uris, list):
        return None, json_error("track_uris must be a list.", 400)
    if len(track_uris) > MAX_PLAYLIST_TRACKS:
        return None, json_error(TOO_MANY_TRACKS, 400)
    occurrence_map, error = _draft_occurrence_map(data, track_uris)
    if error is not None:
        return None, error
    return (session_name, track_uris, occurrence_map, data.get("draft_write_id")), None


@api_bp.route(
    "/workshop/<playlist_id>/sessions", methods=["POST"]
)
@require_auth_and_db(parse_body=_save_workshop_session_body)
def save_workshop_session(playlist_id, api=None, workspace=None, body=None):
    """Save the current workshop state as a named session."""
    session_name, track_uris, occurrence_map, draft_write_id = body

    try:
        ws = WorkshopSessionService.save_session(
            workspace_id=workspace.id,
            playlist_id=playlist_id,
            session_name=session_name,
            occurrence_map=occurrence_map,
            draft_write_id=draft_write_id,
            track_uris=track_uris,
            record_activity=True,
        )
        logger.info(
            f"Workspace {workspace.id} saved workshop "
            f"session '{session_name}' for playlist "
            f"{playlist_id}"
        )

        return json_success(
            f"Session '{session_name}' saved.",
            session=ws.to_dict() if ws is not None else None,
            **({"draft_write_id": draft_write_id} if draft_write_id else {}),
        )
    except StorageLimitReached as e:
        return json_error(str(e), 409)
    except WorkshopSessionConflict as e:
        return _draft_write_refusal(e)
    except WorkshopSessionLimitError as e:
        return json_error(str(e), 400)
    except WorkshopSessionError as e:
        return _session_failure(e, "Failed to save session.")


@api_bp.route(
    "/workshop/sessions/<int:session_id>", methods=["GET"]
)
@require_auth_and_db
def load_workshop_session(
    session_id, api=None, workspace=None
):
    """Load a saved workshop session by ID."""
    try:
        ws = WorkshopSessionService.get_session(
            session_id, workspace.id
        )
        return jsonify({
            "success": True,
            "session": ws.to_dict(),
        })
    except WorkshopSessionNotFoundError:
        return json_error("Saved session not found.", 404)


def _update_workshop_session_body():
    data = request.get_json()
    if not isinstance(data, dict) or not data:
        return None, json_error("Request body must be JSON.", 400)

    track_uris = data.get("track_uris")
    session_name = data.get("session_name")
    if "session_name" in data and not isinstance(session_name, str):
        return None, json_error("Session name must be text.", 400)

    if track_uris is not None and not isinstance(
        track_uris, list
    ):
        return None, json_error(
            "track_uris must be a list.", 400
        )
    if track_uris is not None and len(track_uris) > MAX_PLAYLIST_TRACKS:
        return None, json_error(TOO_MANY_TRACKS, 400)
    occurrence_map, error = _draft_occurrence_map(data, track_uris)
    if error is not None:
        return None, error
    revision, error = _draft_revision(data)
    if error is not None:
        return None, error
    return (session_name, track_uris, occurrence_map, data.get("draft_write_id"), revision), None


@api_bp.route(
    "/workshop/sessions/<int:session_id>",
    methods=["PUT"],
)
@require_auth_and_db(parse_body=_update_workshop_session_body)
def update_workshop_session(session_id, api=None, workspace=None, body=None):
    """Update an existing saved workshop session."""
    session_name, track_uris, occurrence_map, draft_write_id, revision = body

    try:
        ws = WorkshopSessionService.update_session(
            session_id=session_id,
            workspace_id=workspace.id,
            track_uris=(
                track_uris
                if track_uris is not None
                else []
            ),
            session_name=session_name,
            occurrence_map=occurrence_map,
            draft_write_id=draft_write_id,
            expected_revision=revision,
        )
        return json_success(
            f"Session '{ws.session_name}' updated." if ws is not None else "Session update confirmed.",
            session=ws.to_dict() if ws is not None else None,
            **({"draft_write_id": draft_write_id} if draft_write_id else {}),
        )
    except (WorkshopSessionNotFoundError, WorkshopSessionConflict) as e:
        return _draft_write_refusal(e)
    except WorkshopSessionError as e:
        return _session_failure(e, "Failed to update session.")


def _delete_workshop_session_body():
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return None, json_error("Request body must be JSON.", 400)
    revision, error = _draft_revision(data)
    if error is not None:
        return None, error
    write_id = data.get("draft_write_id")
    if write_id is not None and not _valid_draft_write_id(write_id):
        return None, json_error("Invalid saved draft write ID.", 400)
    return (revision, write_id), None


@api_bp.route(
    "/workshop/sessions/<int:session_id>",
    methods=["DELETE"],
)
@require_auth_and_db(parse_body=_delete_workshop_session_body)
def delete_workshop_session(
    session_id, api=None, workspace=None, body=None
):
    """Delete a saved workshop session."""
    revision, write_id = body
    try:
        WorkshopSessionService.delete_session(
            session_id, workspace.id, record_activity=True,
            expected_revision=revision, draft_write_id=write_id,
        )
        return json_success(
            "Session deleted.", **({"draft_write_id": write_id} if write_id else {}),
        )
    except (WorkshopSessionNotFoundError, WorkshopSessionConflict) as e:
        return _draft_write_refusal(e)
    except WorkshopSessionError as e:
        return _session_failure(e, "Failed to delete session.")
