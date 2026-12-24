"""Caller and provider checks for routes that require a fresh playlist editor proof."""

from flask import session
from pydantic import TypeAdapter, ValidationError

from raccoon.routes import json_error
from raccoon.schemas.workshop_finalize_requests import PlaylistID
from raccoon.services.auth_service import bound_session_token
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyNotFoundError, SpotifyUserNotAllowed


def playlist_editor_request_error(playlist_id, workspace):
    """Bind the provider path and the database workspace to this signed-in request.

    The session's access token must have been issued for the workspace's
    Spotify account and its current credentials.
    """
    try:
        TypeAdapter(PlaylistID).validate_python(playlist_id)
    except ValidationError:
        return json_error("Invalid playlist ID.", 400)
    if bound_session_token(session.get("spotify_token"), workspace.spotify_connection) is None:
        return json_error("Please log in again.", 401)


def read_editor_playlist(api, playlist_id, spotify_id, *, with_snapshot=False):
    """Return fresh target metadata and prove non-owner membership with the caller's token."""
    try:
        if with_snapshot:
            playlist = api.get_playlist(playlist_id, skip_cache=True)
            snapshot = playlist.get("snapshot_id") if isinstance(playlist, dict) else None
            if not isinstance(snapshot, str) or not snapshot or playlist.get("id") != playlist_id:
                return None, json_error("Spotify could not confirm the playlist version.", 502)
        else:
            playlist = api.get_playlist_summary(playlist_id)
            if not isinstance(playlist, dict) or playlist.get("id") != playlist_id:
                return None, json_error("Spotify could not confirm the requested playlist.", 502)
        owner = playlist.get("owner")
        if not isinstance(owner, dict):
            return None, json_error("Spotify could not confirm playlist access.", 502)
        if owner.get("id") != spotify_id:
            if playlist.get("collaborative") is not True:
                raise SpotifyForbiddenError("Not a collaborative playlist")
            # The mark says nothing about this account, so read the item count too. A total of zero counts.
            items = api.get_playlist_items_raw(playlist_id, fields="total", limit=1)
            total = items.get("total") if isinstance(items, dict) else None
            if type(total) is not int or total < 0:
                return None, json_error("Spotify could not confirm playlist access.", 502)
    except SpotifyUserNotAllowed:
        raise
    except (SpotifyForbiddenError, SpotifyNotFoundError):
        return None, json_error("This playlist is unavailable or you cannot edit it.", 403)
    return playlist, None
