"""Share one refresh budget between the two views of the user's playlist list."""

from flask import make_response, request

from raccoon.routes import json_error, signed_in_and_connected


def playlist_refresh_requested():
    return request.args.get("refresh") == "1"


def _exempt_from_refresh_limit():
    """Only a refresh that can reach Spotify is charged: a person whose
    connection can't act gets spotify_not_connected or spotify_app_broken,
    never a 429."""
    return not (playlist_refresh_requested() and signed_in_and_connected())


def _refresh_limit_response(_limit):
    return make_response(json_error(
        "Too many playlist refreshes. Try again in a minute, or omit refresh=1 to use cached playlists.", 429
    ))


def apply_playlist_refresh_limit(app, limiter):
    refresh_limit = limiter.shared_limit(
        "10/minute", scope="playlist-list-refresh", methods=["GET", "HEAD"],
        exempt_when=_exempt_from_refresh_limit, on_breach=_refresh_limit_response,
    )
    for endpoint in ("api.library_context", "api.api_user_playlists"):
        app.view_functions[endpoint] = refresh_limit(app.view_functions[endpoint])
