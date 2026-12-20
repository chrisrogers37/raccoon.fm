"""A sign-in and a Spotify connect write no personal data to the logs.

They run the real callbacks, user, token and login history code. Only
Google's token endpoint and Spotify's token and profile endpoints are stood in
for.
"""

import time
from unittest.mock import patch

import pytest
from cryptography.fernet import Fernet

from raccoon.models.db import ActivityLog, LoginHistory
from raccoon.services.token_service import TokenService
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from tests.google_sign_in import unsigned_id_token
from tests.routes.test_core_routes import start_connect

CLIENT_IP = "203.0.113.77"
GOOGLE_SUB = "google-sub-5d41"
EMAIL = "marker-5d41@example.com"
SPOTIFY_ID = "spotify-user-5d41"
DISPLAY_NAME = "Marker Display Name 5d41"
APP = "5d415d415d415d415d415d415d415d41"


@pytest.fixture
def token_encryption():
    """A connect stores the refresh token only while encryption is set up."""
    TokenService.reset()
    TokenService.initialize(Fernet.generate_key().decode())
    yield
    TokenService.reset()


@pytest.fixture
def spotify():
    """Spotify's token and profile endpoints."""
    token = TokenInfo(
        access_token="access-5d41",
        token_type="Bearer",
        expires_at=time.time() + 3600,
        refresh_token="refresh-5d41",
    )
    with (
        patch.object(SpotifyAuthManager, "exchange_code", autospec=True, return_value=token),
        patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True) as http,
    ):
        http.return_value.get.return_value = {
            "id": SPOTIFY_ID,
            "display_name": DISPLAY_NAME,
            "images": [],
        }
        yield


def _sign_in(client):
    with client.session_transaction() as sess:
        sess["google_state"] = "state-5d41"
    token = unsigned_id_token("state-5d41", sub=GOOGLE_SUB, email=EMAIL, name=DISPLAY_NAME)
    with patch("raccoon.services.google_oidc.exchange_code", return_value=token):
        return client.get(
            "/auth/google/callback?code=code-5d41&state=state-5d41",
            environ_base={"REMOTE_ADDR": CLIENT_IP},
        )


def _connect_spotify(client):
    saved = client.put("/api/workspace/spotify-app", json={"dashboard_url": f"https://developer.spotify.com/dashboard/{APP}"})
    assert saved.status_code == 200
    state = start_connect(client)["state"]
    return client.get(
        "/spotify/callback", query_string={"code": "code-5d41", "state": state},
        environ_base={"REMOTE_ADDR": CLIENT_IP},
    )


def test_a_sign_in_logs_no_ip_address_email_google_subject_or_display_name(
    db_app, token_encryption, spotify, shuffify_logs, monkeypatch
):
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    with db_app.test_client() as client:
        assert _sign_in(client).status_code == 302  # creates the person
        assert _sign_in(client).status_code == 302  # updates the person
        assert _connect_spotify(client).status_code == 302

    # The lines that carried personal data still run.
    for line in (
        "Created new user",
        "Updated existing user",
        "Success: save sign-in",
        "Success: record login for user_id=",
        "authenticated successfully",
        "Retrieved user",
        "Staged a Spotify app for workspace",
        "Stored encrypted refresh token for connection",
        "Connected Spotify to workspace",
    ):
        assert line in shuffify_logs.text
    for value in (CLIENT_IP, EMAIL, GOOGLE_SUB, SPOTIFY_ID, DISPLAY_NAME, APP):
        assert value not in shuffify_logs.text
    # Login history keeps the address in its table.
    assert [row.ip_address for row in LoginHistory.query.all()] == [CLIENT_IP, CLIENT_IP]
    # The activity names no one either.
    activity = " ".join(row.description for row in ActivityLog.query.all())
    assert "Signed in with Google" in activity
    for value in (EMAIL, DISPLAY_NAME):
        assert value not in activity
