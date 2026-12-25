"""
Playlist preference routes.

Manages per-workspace playlist display ordering, visibility and
pinning, and the shuffle method a playlist remembers.
"""

import logging

from raccoon.routes import (
    api_bp,
    json_error,
    json_success,
    require_auth_and_db,
    validate_json,
)
from raccoon.schemas.playlist_preference_requests import (
    SaveOrderRequest,
    ShuffleMethodRequest,
)
from raccoon.services.playlist_preference_service import (
    PlaylistPreferenceError,
    PlaylistPreferenceService,
)
from raccoon.services.user_settings_service import UserSettingsService

logger = logging.getLogger(__name__)


@api_bp.route(
    "/playlist-preferences/order",
    methods=["POST"],
)
@require_auth_and_db
def save_playlist_order(api=None, workspace=None):
    """Save reordered playlist IDs."""
    req, err = validate_json(SaveOrderRequest)
    if err:
        return err

    try:
        count = PlaylistPreferenceService.save_order(
            workspace.id, req.playlist_ids
        )
        return json_success(
            f"Saved order for {count} playlists",
            count=count,
        )
    except PlaylistPreferenceError as e:
        logger.error("Failed to save order: %s", e)
        return json_error(
            "Failed to save playlist order", 500
        )


@api_bp.route(
    "/playlist-preferences/"
    "<playlist_id>/toggle-hidden",
    methods=["POST"],
)
@require_auth_and_db
def toggle_playlist_hidden(
    playlist_id, api=None, workspace=None
):
    """Toggle hidden state for a playlist."""
    try:
        is_hidden = (
            PlaylistPreferenceService.toggle_hidden(
                workspace.id, playlist_id
            )
        )
        action = "hidden" if is_hidden else "shown"
        return json_success(
            f"Playlist {action}",
            is_hidden=is_hidden,
        )
    except PlaylistPreferenceError as e:
        logger.error(
            "Failed to toggle hidden: %s", e
        )
        return json_error(
            "Failed to update visibility", 500
        )


@api_bp.route(
    "/playlist-preferences/"
    "<playlist_id>/toggle-pinned",
    methods=["POST"],
)
@require_auth_and_db
def toggle_playlist_pinned(
    playlist_id, api=None, workspace=None
):
    """Toggle pinned state for a playlist."""
    try:
        is_pinned = (
            PlaylistPreferenceService.toggle_pinned(
                workspace.id, playlist_id
            )
        )
        action = (
            "added to Favorites"
            if is_pinned
            else "removed from Favorites"
        )
        return json_success(
            f"Playlist {action}",
            is_pinned=is_pinned,
            is_favorited=is_pinned,
        )
    except PlaylistPreferenceError as e:
        logger.error(
            "Failed to toggle pinned: %s", e
        )
        return json_error(
            "Failed to update pin state", 500
        )


@api_bp.route("/playlist-preferences/<playlist_id>/shuffle-method", methods=["PUT"])
@require_auth_and_db
def save_playlist_shuffle_method(playlist_id, api=None, workspace=None):
    """Remember the shuffle method and options this playlist starts from."""
    req, err = validate_json(ShuffleMethodRequest)
    if err:
        return err

    # Save only what a later read returns unchanged.
    method = UserSettingsService.valid_shuffle_settings(req.algorithm, req.params)
    if method != req.model_dump():
        return json_error("Choose a shuffle method and options it supports.", 400)
    try:
        PlaylistPreferenceService.save_shuffle_method(workspace.id, playlist_id, **method)
        return json_success("Shuffle method saved")
    except PlaylistPreferenceError as e:
        logger.error("Failed to save shuffle method: %s", e)
        return json_error("Failed to save the shuffle method", 500)


@api_bp.route("/playlist-preferences/<playlist_id>/shuffle-method", methods=["DELETE"])
@require_auth_and_db
def clear_playlist_shuffle_method(playlist_id, api=None, workspace=None):
    """Return this playlist to the default shuffle method."""
    try:
        PlaylistPreferenceService.clear_shuffle_method(workspace.id, playlist_id)
        return json_success("Shuffle method cleared")
    except PlaylistPreferenceError as e:
        logger.error("Failed to clear shuffle method: %s", e)
        return json_error("Failed to clear the shuffle method", 500)


@api_bp.route(
    "/playlist-preferences/reset",
    methods=["POST"],
)
@require_auth_and_db
def reset_playlist_preferences(
    api=None, workspace=None
):
    """Reset all playlist preferences."""
    try:
        count = (
            PlaylistPreferenceService.reset_preferences(
                workspace.id
            )
        )
        return json_success(
            f"Reset {count} playlist preferences",
            count=count,
        )
    except PlaylistPreferenceError as e:
        logger.error(
            "Failed to reset preferences: %s", e
        )
        return json_error(
            "Failed to reset preferences", 500
        )
