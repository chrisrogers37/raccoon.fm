"""
Tests for JobExecutorService._get_spotify_api.

Covers how a worker's Spotify client is built from a workspace's stored
refresh token, and that a refresh token Spotify rotates is stored.
"""

import time
from unittest.mock import Mock, patch

import pytest

from raccoon.models.db import SpotifyConnection, db
from raccoon.services.executors import (
    JobExecutionError,
    JobExecutorService,
)
from raccoon.services.token_service import TokenEncryptionError, TokenService
from raccoon.spotify.auth import TokenInfo
from raccoon.spotify.exceptions import SpotifyTokenError
from tests.workspaces import new_workspace

# TestRotatedRefreshTokenIsStored stores tokens through db.session, so every
# test in this module needs the shared app_ctx fixture (tests/conftest.py).
pytestmark = pytest.mark.usefixtures("app_ctx")


@pytest.fixture
def mock_workspace():
    """Create a mock Workspace model instance with its Spotify connection."""
    workspace = Mock()
    workspace.id = 1
    workspace.spotify_connection = Mock(id=7, spotify_id="test_user", encrypted_refresh_token="encrypted_token_data")
    return workspace
    return workspace


class TestGetSpotifyApi:
    """Tests for _get_spotify_api token management."""

    @patch(
        "raccoon.services.executors.base_executor"
        ".SpotifyAPI"
    )
    @patch(
        "raccoon.services.executors.base_executor"
        ".SpotifyAuthManager"
    )
    @patch(
        "raccoon.services.executors.base_executor"
        ".credentials_for"
    )
    def test_creates_api_that_refreshes_from_the_users_row(
        self,
        mock_creds,
        mock_auth,
        mock_api_class,
        mock_workspace,
        app_context,
    ):
        """The client starts expired, so its first call refreshes, and every
        refresh goes through the refresher for this workspace's row."""
        from raccoon.services.credential_refresher import CredentialRefresher

        mock_api_instance = Mock()
        mock_api_class.return_value = mock_api_instance

        result = JobExecutorService._get_spotify_api(
            mock_workspace
        )
        token_info, refresher = mock_api_class.call_args.args
        assert token_info.is_expired and token_info.refresh_token is None
        assert isinstance(refresher, CredentialRefresher)
        assert refresher._connection_id == mock_workspace.spotify_connection.id
        assert "on_token_refresh" not in mock_api_class.call_args.kwargs
        assert result == mock_api_instance

    @patch("raccoon.get_spotify_cache")
    @patch(
        "raccoon.services.executors.base_executor.SpotifyAPI"
    )
    @patch(
        "raccoon.services.executors.base_executor"
        ".SpotifyAuthManager"
    )
    @patch(
        "raccoon.services.executors.base_executor"
        ".credentials_for"
    )
    def test_injects_spotify_cache(
        self,
        mock_creds,
        mock_auth,
        mock_api_class,
        mock_get_cache,
        mock_workspace,
        app_context,
    ):
        """The Redis cache is injected into the executor's SpotifyAPI so
        background jobs share cached playlist/workspace data."""
        mock_api_instance = Mock()
        mock_api_class.return_value = mock_api_instance
        sentinel = object()
        mock_get_cache.return_value.for_grant.return_value = sentinel

        JobExecutorService._get_spotify_api(mock_workspace)

        mock_get_cache.return_value.for_grant.assert_called_once_with(mock_workspace.spotify_connection.cache_scope)
        assert mock_api_class.call_args.kwargs["cache"] is sentinel

    def test_no_refresh_token_raises(self, mock_workspace):
        """Should raise when workspace has no stored token."""
        mock_workspace.spotify_connection.encrypted_refresh_token = None

        with pytest.raises(
            JobExecutionError,
            match="no stored refresh token",
        ):
            JobExecutorService._get_spotify_api(mock_workspace)

    def test_decrypt_failure_is_chained_without_its_text_or_the_user(self):
        """The stored token is decrypted by the first refresh, at construction."""
        workspace = new_workspace("undecryptable_user", encrypted_refresh_token="stored-ciphertext")
        db.session.add(workspace)
        db.session.commit()
        cause = TokenEncryptionError("Decryption failed: upstream-7f3c")

        with (
            patch.object(TokenService, "decrypt_token", autospec=True, side_effect=cause),
            pytest.raises(JobExecutionError) as exc_info,
        ):
            JobExecutorService._get_spotify_api(workspace)

        assert "upstream-7f3c" not in str(exc_info.value)
        assert workspace.spotify_connection.spotify_id not in str(exc_info.value)
        assert exc_info.value.__cause__.__cause__ is cause

    def test_refresh_failure_is_chained_without_its_text_or_the_user(self, mock_workspace, app_context):
        cause = SpotifyTokenError("Token refresh failed: upstream-7f3c")
        executor = "raccoon.services.executors.base_executor"

        with (
            patch(f"{executor}.credentials_for", autospec=True),
            patch(f"{executor}.SpotifyAuthManager", autospec=True),
            patch(f"{executor}.SpotifyAPI", autospec=True, side_effect=cause),
            pytest.raises(JobExecutionError) as exc_info,
        ):
            JobExecutorService._get_spotify_api(mock_workspace)

        assert "upstream-7f3c" not in str(exc_info.value)
        assert mock_workspace.spotify_connection.spotify_id not in str(exc_info.value)
        assert exc_info.value.__cause__ is cause
        assert exc_info.value.cause is cause


class TestRotatedRefreshTokenIsStored:
    """Spotify may issue a new refresh token on any refresh, and the old one
    can stop working. A job's refreshes store each new one the moment it
    arrives: at construction, on expiry before a call, and on a 401 retry.
    Storing it is the refresher's (tests/services/test_credential_refresher.py
    covers a failed store)."""

    @staticmethod
    def _token(refresh_token, expired=False):
        return TokenInfo(
            access_token="fresh_access",
            token_type="Bearer",
            expires_at=time.time() + (-1 if expired else 3600),
            refresh_token=refresh_token,
        )

    @pytest.fixture
    def workspace(self):
        workspace = new_workspace(
            spotify_id="rotating_user",
            display_name="Rotating",
            encrypted_refresh_token=TokenService.encrypt_token("refresh_v1"),
        )
        db.session.add(workspace)
        db.session.commit()
        return workspace

    def _job_api(self, workspace, *refreshes):
        """A real SpotifyAPI from _get_spotify_api with its Spotify calls
        stubbed, and the 401 callback the HTTP client would invoke.

        ``refreshes`` are the tokens Spotify answers successive refreshes
        with, the one at construction first.
        """
        with patch(
            "raccoon.services.executors.base_executor.SpotifyAuthManager",
            autospec=True,
        ) as auth_cls, patch(
            "raccoon.spotify.api.SpotifyHTTPClient", autospec=True,
        ) as http_cls:
            auth_cls.return_value.refresh_token.side_effect = list(refreshes)
            api = JobExecutorService._get_spotify_api(workspace)
            return api, http_cls.call_args.kwargs["on_token_refresh"]

    @staticmethod
    def _stored(workspace):
        db.session.expire_all()
        return db.session.get(SpotifyConnection, workspace.spotify_connection.id).encrypted_refresh_token

    def test_a_token_rotated_at_construction_is_stored(self, workspace):
        self._job_api(workspace, self._token("refresh_v2"))
        assert TokenService.decrypt_token(self._stored(workspace)) == "refresh_v2"

    def test_a_token_rotated_on_a_401_mid_job_is_stored(self, workspace):
        _, on_401 = self._job_api(workspace, self._token("refresh_v1"), self._token("refresh_v2"))
        assert TokenService.decrypt_token(self._stored(workspace)) == "refresh_v1"
        on_401()  # what the HTTP client calls when Spotify answers 401
        assert TokenService.decrypt_token(self._stored(workspace)) == "refresh_v2"

    def test_a_token_rotated_on_expiry_mid_job_is_stored(self, workspace):
        api, _ = self._job_api(workspace, self._token("refresh_v1", expired=True), self._token("refresh_v2"))
        api.get_current_user()  # finds the token expired and refreshes first
        assert TokenService.decrypt_token(self._stored(workspace)) == "refresh_v2"

    def test_each_new_token_is_stored_once(self, workspace):
        """Fernet ciphertext differs on every encryption, so a repeat write
        of the same token would show as a changed column."""
        _, on_401 = self._job_api(workspace, self._token("refresh_v2"), self._token("refresh_v2"))
        stored = self._stored(workspace)
        on_401()
        assert self._stored(workspace) == stored

    def test_the_client_holds_no_refresh_token(self, workspace):
        api, on_401 = self._job_api(workspace, self._token("refresh_v2"), self._token("refresh_v3"))
        assert api.token_info.refresh_token is None
        on_401()
        assert api.token_info.refresh_token is None


class TestMissingRefreshToken:
    """The error a job fails with reaches the worker's log, so it names the
    workspace by internal id."""

    def test_names_the_user_by_internal_id(self, mock_workspace):
        mock_workspace.spotify_connection.encrypted_refresh_token = None
        with pytest.raises(JobExecutionError) as error:
            JobExecutorService._get_spotify_api(mock_workspace)
        assert str(error.value).startswith(f"Workspace {mock_workspace.id} has no stored refresh token")
        assert mock_workspace.spotify_connection.spotify_id not in str(error.value)
