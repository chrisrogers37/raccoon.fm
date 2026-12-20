"""Spotify refusals and outages through the signed-in playlist read routes."""

from unittest.mock import Mock

import pytest

from raccoon.models.db import BlockingIncidentAlert, PlaylistPair, db
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyForbiddenError,
    SpotifyGrantRevoked,
    SpotifyReadRejectedError,
    SpotifyReadTransientError,
    SpotifyUserNotAllowed,
)
from tests.workspaces import workspace_of

EXTERNAL_URL = {"url": "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"}


@pytest.mark.parametrize(("path", "body", "spotify_call", "forbidden_status"), [
    ("/api/workshop/load-external-playlist", {"query": "jazz"}, "search_playlists", 403),
    ("/api/workshop/search", {"query": "jazz"}, "search_tracks", 403),
    ("/api/playlist/target/pair/archive-tracks", None, "get_playlist_items_raw", 403),
    ("/api/library", None, "get_user_playlists", 403),
    ("/api/user-playlists", None, "get_user_playlists", 403),
    ("/api/routines", None, "get_user_playlists", 403),
    ("/api/playlist/target/setup/context", None, "get_playlist_summary", 403),
    ("/api/playlist/target/setup/playlists", None, "get_user_playlists", 403),
    ("/api/workshop/target", None, "get_playlist_summary", 404),
    ("/api/workshop/target", None, "get_playlist", 404),
    ("/api/workshop/load-external-playlist", EXTERNAL_URL, "get_playlist", 403),
    ("/api/playlist/target/raid-add-url", EXTERNAL_URL, "get_playlist_summary", 403),
    ("/api/playlist/target/raid-add-url", EXTERNAL_URL, "get_playlist", 403),
], ids=["playlist-search", "track-search", "archive-tracks", "library", "user-playlists",
        "routines", "setup-context", "setup-playlists", "workshop-target-access", "workshop-playlist",
        "external-playlist-url", "raid-target-access", "raid-source-metadata"])
@pytest.mark.parametrize(("failure", "status", "incident"), [
    (SpotifyForbiddenError, None, None),
    (SpotifyReadRejectedError, 400, None),
    (SpotifyReadTransientError, 500, "spotify_unavailable"),
    (SpotifyGrantRevoked, 401, None),
    (SpotifyAppRejected, 401, "spotify_unavailable"),
    (SpotifyUserNotAllowed, 401, "spotify_unavailable"),
])
def test_playlist_read_refusals_stay_quiet_and_outages_queue_spotify_incidents(
    auth_client, monkeypatch, path, body, spotify_call, forbidden_status, failure, status, incident,
):
    workspace = workspace_of("user123")
    db.session.add(PlaylistPair(
        workspace_id=workspace.id, production_playlist_id="target", archive_playlist_id="archive",
    ))
    db.session.commit()
    api = Mock(spec=SpotifyAPI)
    api.get_playlist_summary.return_value = {"id": "target", "owner": {"id": "user123"}}
    getattr(api, spotify_call).side_effect = failure("fixture provider failure")
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: api)

    response = auth_client.get(path) if body is None else auth_client.post(path, json=body)

    assert getattr(api, spotify_call).called
    # Setup carries its existing 502 spotify_unavailable envelope for an upstream outage.
    if "/setup/" in path and failure is SpotifyReadTransientError:
        assert response.status_code == 502
        assert response.json["error_code"] == "spotify_unavailable"
    else:
        assert response.status_code == (status or forbidden_status)
    assert response.json["success"] is False
    assert list(db.session.scalars(db.select(BlockingIncidentAlert.incident_code))) == ([incident] if incident else [])
