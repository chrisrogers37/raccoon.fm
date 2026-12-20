"""
Tests for SpotifyCredentials, and credentials_for, which every caller gets them from.
"""

from dataclasses import fields
from types import SimpleNamespace

import pytest

from raccoon.spotify.credentials import SpotifyCredentials, credentials_for
from raccoon.spotify.exceptions import SpotifyAppUnavailable

CLIENT_ID = "0123456789abcdef0123456789abcdef"


class TestSpotifyCredentials:
    def test_the_credentials_are_the_client_id_and_nothing_else(self):
        """The app is public (PKCE): no field holds a secret, and the redirect URL is the site's."""
        assert [field.name for field in fields(SpotifyCredentials)] == ["client_id"]
        assert SpotifyCredentials(client_id=CLIENT_ID).client_id == CLIENT_ID

    def test_credentials_are_immutable(self):
        creds = SpotifyCredentials(client_id=CLIENT_ID)

        with pytest.raises(AttributeError):
            creds.client_id = "another"

    def test_missing_client_id_raises_error(self):
        with pytest.raises(ValueError, match="client_id is required"):
            SpotifyCredentials(client_id="")


class TestCredentialsFor:
    """credentials_for: the Spotify app a workspace saved, from its connection."""

    @pytest.mark.parametrize("status", ["unchecked", "ok", "broken"])
    def test_returns_the_connections_app_whatever_its_status(self, status):
        connection = SimpleNamespace(client_id=CLIENT_ID, status=status)

        assert credentials_for(connection) == SpotifyCredentials(CLIENT_ID)

    @pytest.mark.parametrize("connection", [None, SimpleNamespace(client_id=""), SimpleNamespace(client_id=None)])
    def test_a_workspace_without_a_saved_app_has_no_app(self, connection):
        with pytest.raises(SpotifyAppUnavailable, match="no Spotify app saved"):
            credentials_for(connection)
