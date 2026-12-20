"""Forced playlist reads share a per-user limit before Spotify client construction."""

import time
from unittest.mock import call, create_autospec, patch

import pytest

from raccoon.models.db import db
from raccoon.services import AuthService
from raccoon.spotify.api import SpotifyAPI
from tests.workspaces import make_workspace, session_values

PATHS = ("/api/library", "/api/user-playlists")
SHARED_IP = {"REMOTE_ADDR": "192.0.2.10"}
OTHER_IP = {"REMOTE_ADDR": "198.51.100.20"}


@pytest.mark.parametrize("first_pair_method", ["GET", "HEAD"])
def test_shared_refresh_budget(signed_in_limiter_client, first_pair_method):
    alice = signed_in_limiter_client("alice")
    alice_second_session = signed_in_limiter_client("alice")
    bob = signed_in_limiter_client("bob")
    spotify = create_autospec(SpotifyAPI, instance=True)
    spotify.get_user_playlists.return_value = []
    start = time.time()
    with (
        patch.object(AuthService, "get_authenticated_api", autospec=True, return_value=spotify) as build_client,
        patch("time.time", return_value=start) as now,
    ):
        for path in PATHS:
            assert alice.get(path, environ_base=SHARED_IP).status_code == 200
            assert alice.options(path + "?refresh=1", environ_base=SHARED_IP).status_code == 200
        assert spotify.get_user_playlists.call_args_list == [call(skip_cache=False)] * 2
        build_client.reset_mock()
        spotify.reset_mock()

        for method in (first_pair_method, "GET", "GET", "GET", "GET"):
            for path in PATHS:
                allowed = alice.open(path + "?refresh=1", method=method, environ_base=SHARED_IP)
                assert allowed.status_code == 200
        assert spotify.get_user_playlists.call_args_list == [call(skip_cache=True)] * 10
        assert build_client.call_count == 10

        now.return_value = start + 30
        for path in PATHS:
            blocked = alice_second_session.get(path + "?refresh=1", environ_base=OTHER_IP)
            assert blocked.status_code == 429
            assert blocked.json["success"] is False
            assert blocked.json["error_code"] == "rate_limited"
            assert "refresh=1" in blocked.json["message"]
            assert 30 <= int(blocked.headers["Retry-After"]) <= 31
            assert alice.head(path + "?refresh=1", environ_base=SHARED_IP).status_code == 429
        assert build_client.call_count == spotify.get_user_playlists.call_count == 10

        spotify.reset_mock()
        for path in PATHS:
            for query in ("", "?refresh=0", "?refresh=true"):
                assert alice.get(path + query, environ_base=SHARED_IP).status_code == 200
        assert spotify.get_user_playlists.call_args_list == [call(skip_cache=False)] * 6

        assert bob.get(PATHS[1] + "?refresh=1", environ_base=SHARED_IP).status_code == 200
        spotify.get_user_playlists.assert_called_with(skip_cache=True)
        now.return_value = start + 61
        assert alice.get(PATHS[0] + "?refresh=1", environ_base=OTHER_IP).status_code == 200
        spotify.get_user_playlists.assert_called_with(skip_cache=True)


@pytest.mark.parametrize("session", ["empty", "spotify-profile-only", "not-connected"])
def test_signed_out_refresh_keeps_auth_response(limiter_app, session):
    """A session that is signed out, or names only a Spotify account, is refused and never charged.

    A signed-in person whose workspace has no Spotify connection that can act
    is refused as not connected, and isn't charged either: never a 429.
    """
    client = limiter_app.test_client()
    if session == "spotify-profile-only":
        with client.session_transaction() as stored:
            stored["user_data"] = {"id": "alice"}
    elif session == "not-connected":
        with limiter_app.app_context():
            workspace = make_workspace("alice", "Alice", encrypted_refresh_token=None)
            db.session.commit()
            signed_in = session_values(workspace)
        with client.session_transaction() as stored:
            stored.update(signed_in)
    error_code, message = (
        ("spotify_not_connected", "Connect Spotify to continue.")
        if session == "not-connected"
        else ("authentication_required", "Please log in first.")
    )

    with patch.object(AuthService, "get_authenticated_api", autospec=True) as build_client:
        for path in PATHS * 6:
            response = client.get(path + "?refresh=1", environ_base=SHARED_IP)
            assert response.status_code == 401
            assert response.json["error_code"] == error_code
            assert response.json["message"] == message
            if session == "not-connected":
                assert response.json["retryable"] is False
        build_client.assert_not_called()
