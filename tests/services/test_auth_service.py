"""
Tests for AuthService.

Tests cover OAuth flow, token validation, and client creation.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from raccoon.services import (
    AuthenticationError,
    AuthService,
    TokenValidationError,
)
from raccoon.services.auth_service import bound_session_token, token_binding
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyGrantRevoked,
    SpotifyUserNotAllowed,
    spotify_failure_of,
)

CREDENTIALS = SpotifyCredentials(
    client_id="test_client_id",
)
REDIRECT = "http://127.0.0.1:8000/spotify/callback"
AUTHORIZE = {"state": "abc123", "code_challenge": "challenge", "redirect_uri": REDIRECT}
EXCHANGE = {"code_verifier": "verifier", "redirect_uri": REDIRECT}
# What the client reads from a connection, for tests that build no row.
CONNECTION = SimpleNamespace(
    id=1, workspace_id=1, credential_generation=0, control_generation=0, spotify_id="user123", cache_scope=None,
)


def stored_connection(refresh_token="stored_refresh_token"):
    """A Spotify connection holding a refresh token, for the client's refresher to read."""
    from raccoon.models.db import SpotifyConnection, db
    from raccoon.services.token_service import TokenService
    from tests.workspaces import make_workspace

    workspace = make_workspace(f"user-{db.session.query(SpotifyConnection).count()}",
                               client_id=CREDENTIALS.client_id,
                               encrypted_refresh_token=TokenService.encrypt_token(refresh_token))
    db.session.commit()
    return workspace.spotify_connection


def bound(token, connection=CONNECTION):
    """The token as the session keeps one issued for ``connection``."""
    return {**token, **token_binding(connection)}


class TestAuthServiceTokenValidation:
    """Tests for token validation methods."""

    def test_validate_session_token_with_valid_token(self, sample_token):
        """Valid token should return True."""
        assert AuthService.validate_session_token(sample_token) is True

    def test_validate_session_token_with_none(self):
        """None token should return False."""
        assert AuthService.validate_session_token(None) is False

    def test_validate_session_token_with_empty_dict(self):
        """Empty dict should return False."""
        assert AuthService.validate_session_token({}) is False

    def test_validate_session_token_missing_access_token(self):
        """Token missing access_token should return False."""
        token = {"token_type": "Bearer"}
        assert AuthService.validate_session_token(token) is False

    def test_validate_session_token_missing_token_type(self):
        """Token missing token_type should return False."""
        token = {"access_token": "some_token"}
        assert AuthService.validate_session_token(token) is False

    def test_validate_token_structure_raises_on_non_dict(self):
        """Non-dict token should raise TokenValidationError."""
        with pytest.raises(TokenValidationError) as exc_info:
            AuthService._validate_token_structure("not a dict")
        assert "not a dictionary" in str(exc_info.value)

    def test_validate_token_structure_raises_on_missing_keys(self):
        """Token with missing keys should raise TokenValidationError."""
        with pytest.raises(TokenValidationError) as exc_info:
            AuthService._validate_token_structure({"token_type": "Bearer"})
        assert "missing required keys" in str(exc_info.value)


class TestAuthServiceGetAuthUrl:
    """Tests for get_auth_url method."""

    @patch.object(AuthService, "_auth_manager")
    def test_get_auth_url_success(self, mock_manager, app_context):
        """Should return the authorization URL from the auth manager."""
        mock_instance = Mock()
        mock_instance.get_auth_url.return_value = (
            "https://accounts.spotify.com/authorize?test=1"
        )
        mock_manager.return_value = mock_instance

        url = AuthService.get_auth_url(CREDENTIALS, **AUTHORIZE)

        assert url == "https://accounts.spotify.com/authorize?test=1"
        mock_manager.assert_called_once_with(CREDENTIALS)
        mock_instance.get_auth_url.assert_called_once_with(**AUTHORIZE)

    @patch.object(AuthService, "_auth_manager")
    def test_get_auth_url_with_state(self, mock_manager, app_context):
        """Should forward the state parameter to the auth manager."""
        mock_instance = Mock()
        mock_instance.get_auth_url.return_value = (
            "https://accounts.spotify.com/authorize?test=1&state=abc123"
        )
        mock_manager.return_value = mock_instance

        url = AuthService.get_auth_url(CREDENTIALS, **AUTHORIZE)

        mock_instance.get_auth_url.assert_called_once_with(**AUTHORIZE)
        assert "state=abc123" in url

    @patch.object(AuthService, "_auth_manager")
    def test_get_auth_url_raises_on_failure(self, mock_manager, app_context):
        """Should raise AuthenticationError on failure."""
        mock_instance = Mock()
        mock_instance.get_auth_url.side_effect = Exception("Network error")
        mock_manager.return_value = mock_instance

        with pytest.raises(AuthenticationError) as exc_info:
            AuthService.get_auth_url(CREDENTIALS, **AUTHORIZE)
        assert "Failed to generate authorization URL" in str(exc_info.value)


class TestAuthServiceExchangeCodeForAccount:
    """The connect callback's exchange and profile read, through clients of its own."""

    @patch("raccoon.services.auth_service.SpotifyAPI", autospec=True)
    @patch.object(AuthService, "_auth_manager")
    def test_the_code_is_exchanged_as_the_app_then_the_account_read_with_no_refresh_and_no_hook(
        self, mock_manager, mock_api_class, app_context, sample_token, sample_user
    ):
        mock_manager.return_value.exchange_code.return_value.to_dict.return_value = sample_token
        mock_api_class.return_value.get_current_user.return_value = sample_user

        result = AuthService.exchange_code_for_account(CREDENTIALS, "auth_code_123", **EXCHANGE)

        assert result == (sample_token, sample_user)
        mock_manager.assert_called_once_with(CREDENTIALS)
        mock_manager.return_value.exchange_code.assert_called_once_with("auth_code_123", **EXCHANGE)
        assert mock_api_class.call_args.args[0].access_token == sample_token["access_token"]
        kwargs = mock_api_class.call_args.kwargs
        assert kwargs["auto_refresh"] is False
        assert "on_typed_failure" not in kwargs and len(mock_api_class.call_args.args) == 1

    @patch("raccoon.services.auth_service.SpotifyAPI", autospec=True)
    @patch.object(AuthService, "_auth_manager")
    def test_an_invalid_token_answer_is_refused_before_the_account_is_read(
        self, mock_manager, mock_api_class, app_context
    ):
        mock_manager.return_value.exchange_code.return_value.to_dict.return_value = {"invalid": "token"}

        with pytest.raises(TokenValidationError):
            AuthService.exchange_code_for_account(CREDENTIALS, "auth_code_123", **EXCHANGE)
        mock_api_class.assert_not_called()

    @pytest.mark.parametrize(
        "failing, failure",
        [
            ("exchange", SpotifyGrantRevoked("refused", error="invalid_grant")),
            ("exchange", SpotifyAppRejected("refused", error="invalid_client")),
            ("profile", SpotifyUserNotAllowed("not registered")),
        ],
        ids=["grant-revoked", "app-rejected", "user-not-allowed"],
    )
    @patch("raccoon.services.auth_service.SpotifyAPI", autospec=True)
    @patch.object(AuthService, "_auth_manager")
    def test_a_typed_failure_comes_out_as_raised(
        self, mock_manager, mock_api_class, app_context, sample_token, failing, failure
    ):
        exchange = mock_manager.return_value.exchange_code
        exchange.return_value.to_dict.return_value = sample_token
        if failing == "exchange":
            exchange.side_effect = failure
        else:
            mock_api_class.return_value.get_current_user.side_effect = failure

        with pytest.raises(type(failure)) as raised:
            AuthService.exchange_code_for_account(CREDENTIALS, "auth_code_123", **EXCHANGE)
        assert raised.value is failure


class TestAuthServiceAuthManager:
    """Each call builds its auth manager on the credentials it is given."""

    def test_auth_manager_is_built_on_the_given_credentials(self):
        with patch(
            "raccoon.services.auth_service.SpotifyAuthManager", autospec=True
        ) as manager_class:
            AuthService._auth_manager(CREDENTIALS)

        manager_class.assert_called_once_with(CREDENTIALS)


class TestAuthServiceGetAuthenticatedApi:
    """Tests for get_authenticated_api method."""

    @patch("raccoon.services.auth_service.SpotifyAuthManager")
    @patch("raccoon.services.auth_service.SpotifyAPI")
    def test_get_authenticated_api_success(
        self, mock_api_class, mock_manager_class, sample_token
    ):
        """Should return a SpotifyAPI that auto-refreshes from the stored
        refresh token and writes each refreshed access token back to the session."""
        from raccoon.services.credential_refresher import CredentialRefresher

        mock_instance = Mock()
        mock_api_class.return_value = mock_instance

        api = AuthService.get_authenticated_api(CREDENTIALS, bound(sample_token), connection=CONNECTION)

        assert api == mock_instance
        mock_manager_class.assert_called_once_with(CREDENTIALS)
        assert isinstance(mock_api_class.call_args.args[1], CredentialRefresher)
        assert mock_api_class.call_args.args[0].access_token == sample_token["access_token"]
        kwargs = mock_api_class.call_args.kwargs
        assert kwargs["on_token_refresh"].func is AuthService._persist_token_to_session
        assert kwargs["on_token_refresh"].keywords == {"binding": token_binding(CONNECTION)}
        assert kwargs["authenticated_user_id"] == "user123"
        assert kwargs["auto_refresh"] is True

    @patch("raccoon.services.auth_service.SpotifyAuthManager")
    @patch("raccoon.services.auth_service.SpotifyAPI")
    def test_get_authenticated_api_auto_refresh_is_on(
        self, mock_api_class, mock_manager_class, sample_token
    ):
        """Expiry must not be pre-validated: with a stored refresh token, the
        API refreshes an expired token on construction.
        """
        AuthService.get_authenticated_api(CREDENTIALS, bound(sample_token), connection=CONNECTION)

        assert mock_api_class.call_args.kwargs["auto_refresh"] is True

    @patch("raccoon.get_spotify_cache")
    @patch("raccoon.services.auth_service.SpotifyAuthManager")
    @patch("raccoon.services.auth_service.SpotifyAPI")
    def test_get_authenticated_api_injects_cache(
        self, mock_api_class, mock_manager_class, mock_get_cache, sample_token
    ):
        """The Redis cache is injected so requests reuse cached Spotify
        responses instead of re-fetching them."""
        sentinel = object()
        mock_get_cache.return_value = sentinel

        AuthService.get_authenticated_api(CREDENTIALS, bound(sample_token), connection=CONNECTION)

        assert mock_api_class.call_args.kwargs["cache"] is sentinel

    @patch("raccoon.services.auth_service.SpotifyAuthManager")
    @patch("raccoon.services.auth_service.SpotifyAPI")
    def test_get_authenticated_api_failure(
        self, mock_api_class, mock_manager_class, sample_token
    ):
        """Should raise AuthenticationError on construction failure."""
        mock_api_class.side_effect = Exception("API init error")

        with pytest.raises(AuthenticationError) as exc_info:
            AuthService.get_authenticated_api(CREDENTIALS, bound(sample_token), connection=CONNECTION)
        assert "Failed to create Spotify client" in str(exc_info.value)

    def test_a_refused_refresh_keeps_its_cause(self, app_context, sample_token):
        """The AuthenticationError carries the Spotify failure that caused it."""
        from raccoon.spotify.auth import SpotifyAuthManager

        refusal = SpotifyGrantRevoked("Token refresh failed: Refresh token revoked", error="invalid_grant")
        connection = stored_connection()
        expired = bound({**sample_token, "expires_at": 0}, connection)
        with patch.object(SpotifyAuthManager, "refresh_token", side_effect=refusal):
            with pytest.raises(AuthenticationError) as exc_info:
                AuthService.get_authenticated_api(CREDENTIALS, expired, connection=connection)

        assert exc_info.value.cause is refusal
        assert exc_info.value.__cause__ is refusal
        assert spotify_failure_of(exc_info.value) is refusal

    @patch("raccoon.services.auth_service.SpotifyAPI", autospec=True)
    def test_a_session_without_a_usable_access_token_gets_an_expired_one(
        self, mock_api_class, app_context, sample_token
    ):
        """The client then refreshes from the stored refresh token before its first call.

        A token issued for another connection, account or credential generation
        is not usable: a reconnect never serves the old account's token.
        """
        unusable = [
            None,
            {"access_token": "no-type"},
            sample_token,
            bound(sample_token, SimpleNamespace(id=2, credential_generation=0, spotify_id="user123")),
            bound(sample_token, SimpleNamespace(id=1, credential_generation=1, spotify_id="user123")),
            bound(sample_token, SimpleNamespace(id=1, credential_generation=0, spotify_id="someone-else")),
        ]
        for token in unusable:
            assert bound_session_token(token, CONNECTION) is None
            AuthService.get_authenticated_api(CREDENTIALS, token, connection=CONNECTION)
            assert mock_api_class.call_args.args[0].is_expired

    def test_a_database_refusal_passes_through_as_transient(self, app_context, sample_token, monkeypatch):
        """It is not "signed out": the Flask handler answers 503."""
        from sqlalchemy.exc import OperationalError

        from raccoon.services import credential_refresher
        from raccoon.spotify.exceptions import SpotifyRefreshUnavailable

        def unavailable(storage, connection_id, version):
            raise OperationalError("SELECT", {}, Exception("connection lost"))

        monkeypatch.setattr(credential_refresher, "_locked_stored_token", unavailable)
        connection = stored_connection()
        with pytest.raises(SpotifyRefreshUnavailable):
            AuthService.get_authenticated_api(
                CREDENTIALS, bound({**sample_token, "expires_at": 0}, connection), connection=connection
            )


class TestAuthServiceTokenRefreshPersistence:
    """Refreshed tokens must be written back to the session."""

    @staticmethod
    def _expired_token():
        import time

        return {
            "access_token": "expired_access",
            "token_type": "Bearer",
            "expires_at": time.time() - 100,
            "expires_in": 0,
            "refresh_token": "test_refresh_token",
        }

    @staticmethod
    def _refreshed_token_info():
        import time

        from raccoon.spotify.auth import TokenInfo

        return TokenInfo(
            access_token="refreshed_access",
            token_type="Bearer",
            expires_at=time.time() + 3600,
            refresh_token="test_refresh_token",
        )

    def test_get_authenticated_api_persists_refreshed_token_to_session(self, app):
        """When building the client triggers a token refresh, the new token
        must be written back to session['spotify_token'] so subsequent
        requests don't refresh again or fail."""
        from flask import session

        from raccoon.spotify.auth import SpotifyAuthManager

        refreshed = self._refreshed_token_info()

        with app.test_request_context():
            session["spotify_token"] = self._expired_token()

            with patch("raccoon.spotify.api.SpotifyHTTPClient"), patch.object(
                SpotifyAuthManager,
                "refresh_token",
                return_value=refreshed,
            ):
                AuthService.get_authenticated_api(
                    CREDENTIALS, session["spotify_token"], connection=stored_connection(),
                )

            assert session["spotify_token"]["access_token"] == "refreshed_access"
            assert session.modified is True

    def test_a_refresh_writes_no_refresh_token_to_the_session(self, app):
        """The session gets the refreshed access token and its expiry only:
        no refresh token, plaintext or encrypted. A rotated one is stored in
        on the Spotify connection."""
        from flask import session

        from raccoon.models.db import SpotifyConnection, db
        from raccoon.services.token_service import TokenService
        from raccoon.spotify.auth import SpotifyAuthManager

        refreshed = self._refreshed_token_info()

        with app.test_request_context():
            session["spotify_token"] = self._expired_token()
            connection = stored_connection()

            with patch("raccoon.spotify.api.SpotifyHTTPClient", autospec=True), patch.object(
                SpotifyAuthManager,
                "refresh_token",
                autospec=True,
                return_value=refreshed,
            ):
                AuthService.get_authenticated_api(CREDENTIALS, session["spotify_token"], connection=connection)

            stored = session["spotify_token"]
            row = db.session.get(SpotifyConnection, connection.id)
            db.session.refresh(row)

        assert set(stored) == {"access_token", "token_type", "expires_at", "connection_id", "credential_generation",
                               "spotify_id"}
        assert TokenService.decrypt_token(row.encrypted_refresh_token) == refreshed.refresh_token

    def test_refresh_callback_is_noop_without_request_context(self, app):
        """Background executors have no request context; a refresh during
        client creation must not raise."""
        from raccoon.spotify.auth import SpotifyAuthManager

        refreshed = self._refreshed_token_info()

        # No request context -- callback must no-op, not raise.
        with app.app_context():
            with patch("raccoon.spotify.api.SpotifyHTTPClient"), patch.object(
                SpotifyAuthManager,
                "refresh_token",
                return_value=refreshed,
            ):
                api = AuthService.get_authenticated_api(
                    CREDENTIALS, self._expired_token(), connection=stored_connection(),
                )

        # Construction succeeded and carries the refreshed token: the callback
        # no-opped outside the request context instead of raising.
        assert api.token_info.access_token == "refreshed_access"
