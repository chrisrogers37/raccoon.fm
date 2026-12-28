"""
Track lock routes.

Manages per-track position locks within playlists.
Locks are set from the Workshop page and protect tracks
from shuffle, rotation, and drag-and-drop displacement.
"""

import logging
from functools import partial

from flask import jsonify, request

from raccoon.enums import ActivityType
from raccoon.routes import (
    api_bp,
    json_error,
    json_reply,
    json_success,
    log_activity,
    require_auth_and_db,
    validate_json,
)
from raccoon.schemas.track_lock_requests import (
    TrackLockBatchRequest,
    TrackLockBulkUnlockRequest,
    TrackLockToggleRequest,
)
from raccoon.services.api_response import busy_error, error_payload
from raccoon.services.playlist_lock import PlaylistBusyError
from raccoon.services.playlist_service import PlaylistAccessError
from raccoon.services.track_lock_service import (
    ObservedPinRows,
    StalePinBaseline,
    TrackLockConflict,
    TrackLockError,
    TrackLockService,
    mutate_pins,
    occurrence_date_from_spotify,
    occurrence_dates_conflict,
)
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    UnsupportedPlaylistItems,
    WorkshopCommitService,
)
from raccoon.spotify.exceptions import SpotifyError

logger = logging.getLogger(__name__)


@api_bp.route(
    "/workshop/<playlist_id>/locks",
    methods=["GET"],
)
@require_auth_and_db
def get_track_locks(
    playlist_id, api=None, workspace=None
):
    """Get all active locks for a playlist."""
    try:
        locks = (
            TrackLockService.get_locks_for_playlist(
                workspace.id, playlist_id
            )
        )
        return jsonify({
            "success": True,
            "locks": [lock.to_dict() for lock in locks],
        })
    except TrackLockError as e:
        logger.error(
            "Failed to get locks for %s: %s",
            playlist_id, e,
        )
        return json_error(
            "Failed to load track locks", 500
        )


@api_bp.route("/workshop/<playlist_id>/locks/batch", methods=["POST"])
@require_auth_and_db(parse_body=partial(validate_json, TrackLockBatchRequest))
def lock_selected_tracks(playlist_id, api=None, workspace=None, body=None):
    """Create standard locks for the whole reviewed selection or none of it."""
    reader = WorkshopCommitService(api)
    owner = workspace.spotify_connection.spotify_id
    workspace_id = workspace.id

    def read_rows():
        fresh = reader.read_complete(playlist_id, owner)
        if body.snapshot_id is not None and body.snapshot_id != fresh.snapshot_id:
            raise StalePinBaseline
        rows = ObservedPinRows(fresh.tracks, fresh.snapshot_id)
        for track in body.tracks:
            date = occurrence_date_from_spotify(track.added_at)
            if (track.added_at is not None and date is None) or (
                track.position >= len(rows.keys) or rows.keys[track.position] != (track.track_uri, date)
            ):
                raise StalePinBaseline
            if body.snapshot_id is None and rows.dated_position(track.track_uri, date) != track.position:
                raise StalePinBaseline
        return rows

    try:
        locks = mutate_pins(
            playlist_id,
            lambda observe: TrackLockService.create_standard_locks(
                workspace_id, playlist_id, observe(), [track.position for track in body.tracks],
            ),
            check_access=lambda: reader.check_access(playlist_id, owner),
            read_tracks=read_rows,
        )
    except PlaylistBusyError:
        return json_reply(busy_error())
    except (StalePinBaseline, IncompletePlaylistRead, UnsupportedPlaylistItems):
        error = StalePinBaseline()
        return json_reply((error_payload(str(error), 409, error_code=error.error_code), 409))
    except TrackLockConflict as error:
        return json_error(str(error), 409)
    except TrackLockError:
        return json_error("Failed to lock selected tracks", 500)

    log_activity(
        workspace_id=workspace_id,
        activity_type=ActivityType.TRACK_LOCK,
        description=f"Locked {len(locks)} tracks in playlist",
        playlist_id=playlist_id,
        metadata={"count": len(locks), "lock_tier": "standard"},
    )
    return json_success("Selected tracks locked", locks=locks)


@api_bp.route(
    "/workshop/<playlist_id>/locks/toggle",
    methods=["POST"],
)
@require_auth_and_db
def toggle_track_lock(
    playlist_id, api=None, workspace=None
):
    """Toggle lock tier for a track."""
    req, err = validate_json(TrackLockToggleRequest)
    if err:
        return err

    expected_snapshot_id = req.expected_snapshot_id
    observed_snapshot_id = None
    observed_tracks = None
    create_snapshot_id = None
    guarded_id = req.lock_id is not None and expected_snapshot_id is not None
    selected_added_at = req.added_at
    dated_create = req.create_only and req.added_at is not None and expected_snapshot_id is None
    spotify_user_id = workspace.spotify_connection.spotify_id

    reader = WorkshopCommitService(api)

    def check_access():
        try:
            reader.check_access(playlist_id, spotify_user_id)
        except (PlaylistAccessError, SpotifyError) as error:
            if expected_snapshot_id is not None:
                raise StalePinBaseline from error
            raise

    def verify_track(track):
        nonlocal selected_added_at
        requested = occurrence_date_from_spotify(req.added_at.isoformat()) if req.added_at is not None else None
        observed = occurrence_date_from_spotify(track.get("added_at"))
        if track["uri"] != req.track_uri or (
            occurrence_dates_conflict(requested, observed) if guarded_id else requested != observed
        ):
            raise StalePinBaseline
        if guarded_id:
            selected_added_at = observed

    def date_identifies_selection(tracks):
        observed = ObservedPinRows(tracks)
        return observed.dated_position(req.track_uri, observed.keys[req.position][1]) == req.position

    def verify_dated_create(tracks, snapshot_id=None):
        nonlocal observed_snapshot_id
        if snapshot_id is not None:
            observed_snapshot_id = snapshot_id
        if req.position >= len(tracks):
            raise StalePinBaseline
        verify_track(tracks[req.position])
        if not date_identifies_selection(tracks):
            raise StalePinBaseline

    def read_selection():
        nonlocal create_snapshot_id
        if req.lock_id is None and req.added_at is not None:
            # A dated create needs the complete same-URI group to decide
            # whether it can rely on the date across Spotify revisions.
            if not date_identifies_selection(read_tracks()):
                create_snapshot_id = expected_snapshot_id
            return
        try:
            track = reader.read_track_at(
                playlist_id, spotify_user_id, req.position, expected_snapshot_id,
            )
        except (IncompletePlaylistRead, UnsupportedPlaylistItems, PlaylistAccessError, SpotifyError) as error:
            raise StalePinBaseline from error
        verify_track(track)
        if req.lock_id is None:
            create_snapshot_id = expected_snapshot_id

    def read_tracks():
        nonlocal observed_snapshot_id, observed_tracks
        if observed_tracks is not None:
            return observed_tracks
        try:
            observed = reader.read_complete(playlist_id, spotify_user_id)
        except (IncompletePlaylistRead, UnsupportedPlaylistItems) as error:
            if expected_snapshot_id is not None or dated_create:
                raise StalePinBaseline from error
            raise TrackLockConflict(
                "Could not confirm the current track rows. Reload from Spotify and try again."
            ) from error
        except (PlaylistAccessError, SpotifyError) as error:
            if expected_snapshot_id is not None:
                raise StalePinBaseline from error
            raise
        if expected_snapshot_id is not None:
            if observed.snapshot_id != expected_snapshot_id or req.position >= len(observed.tracks):
                raise StalePinBaseline
            verify_track(observed.tracks[req.position])
        observed_snapshot_id = observed.snapshot_id
        observed_tracks = observed.tracks
        return observed_tracks

    toggle = partial(
        TrackLockService.toggle_lock,
        workspace.id,
        playlist_id,
        req.track_uri,
        req.position,
        lock_id=req.lock_id,
        create_only=req.create_only or (req.lock_id is None and expected_snapshot_id is not None),
        verify_pin_position=guarded_id,
    )

    try:
        if req.create_only and req.added_at is None and expected_snapshot_id is None:
            raise StalePinBaseline
        result = mutate_pins(
            playlist_id,
            lambda observe: toggle(
                read_tracks=observe, snapshot_id=expected_snapshot_id or observed_snapshot_id,
                create_snapshot_id=create_snapshot_id, added_at=selected_added_at,
            ),
            check_access=check_access,
            read_tracks=read_tracks,
            read_selection=read_selection if expected_snapshot_id is not None else None,
            dated_create=verify_dated_create if dated_create else None,
            workspace_id=workspace.id,
        )
        if result is None:
            log_activity(
                workspace_id=workspace.id,
                activity_type=ActivityType.TRACK_UNLOCK,
                description=(
                    "Unlocked track in playlist"
                ),
                playlist_id=playlist_id,
                metadata={
                    "track_uri": req.track_uri,
                    "position": req.position,
                },
            )
            return json_success(
                "Track unlocked",
                lock=None,
            )

        log_activity(
            workspace_id=workspace.id,
            activity_type=ActivityType.TRACK_LOCK,
            description=(
                f"Locked track "
                f"({result['lock_tier']}) "
                f"in playlist"
            ),
            playlist_id=playlist_id,
            metadata={
                "track_uri": req.track_uri,
                "position": req.position,
                "lock_tier": result["lock_tier"],
            },
        )
        return json_success(
            f"Track locked ({result['lock_tier']})",
            lock=result,
        )

    except PlaylistBusyError:
        return json_reply(busy_error())
    except StalePinBaseline as e:
        return json_reply((error_payload(str(e), 409, error_code=e.error_code), 409))
    except TrackLockConflict as e:
        return json_error(str(e), 409)
    except TrackLockError as e:
        logger.error(
            "Failed to toggle lock: %s", e
        )
        return json_error(
            "Failed to toggle track lock", 500
        )


def _bulk_unlock_body():
    data = request.get_json(silent=True)  # None, a list or a number fails below. Only an object may remove pins.
    try:
        return TrackLockBulkUnlockRequest(**data), None
    except Exception:
        return None, json_error("Invalid request.", 400)


@api_bp.route(
    "/workshop/<playlist_id>/locks/unlock-all",
    methods=["POST"],
)
@require_auth_and_db(parse_body=_bulk_unlock_body)
def unlock_all_tracks(playlist_id, api=None, workspace=None, body=None):
    return _remove_saved_locks(playlist_id, workspace, track_uris=body.track_uris)


@api_bp.route("/workshop/<playlist_id>/locks/<int:lock_id>", methods=["DELETE"])
@require_auth_and_db
def remove_saved_lock(playlist_id, lock_id, api=None, workspace=None):
    """Release a specific saved pin even when Spotify can no longer identify its row."""
    return _remove_saved_locks(playlist_id, workspace, lock_id=lock_id)


def _remove_saved_locks(playlist_id, workspace, *, track_uris=None, lock_id=None):
    try:
        count = mutate_pins(
            playlist_id, lambda _observe: TrackLockService.bulk_unlock(
                workspace.id, playlist_id, track_uris, lock_id=lock_id,
            ),
        )
        if lock_id is not None and count == 0:
            return json_success("This lock is already gone.", count=0)

        log_activity(
            workspace_id=workspace.id,
            activity_type=ActivityType.TRACK_UNLOCK,
            description=(
                f"Unlocked {count} tracks in playlist"
            ),
            playlist_id=playlist_id,
            metadata={"count": count, **({"lock_id": lock_id} if lock_id is not None else {})},
        )

        return json_success(
            f"Unlocked {count} track(s)",
            count=count,
        )

    except PlaylistBusyError:
        return json_reply(busy_error())
    except TrackLockError as e:
        logger.error(
            "Failed to bulk unlock: %s", e
        )
        return json_error(
            "Failed to unlock tracks", 500
        )
