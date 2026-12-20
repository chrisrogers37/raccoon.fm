"""
Tests for SpotifyAuthManager and TokenInfo.

Tests cover token validation, OAuth flow, and token refresh.
"""

import json
import re
import time
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.spotify.auth import (
    DEFAULT_SCOPES,
    SpotifyAuthManager,
    TokenInfo,
    code_challenge,
    new_code_verifier,
)
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.dispatch_guard import guard_spotify_dispatch, raised_by_dispatch_guard
from raccoon.spotify.exceptions import (
    SpotifyAuthError,
    SpotifyReadTransientError,
    SpotifyTokenError,
    SpotifyTokenExpiredError,
)
from tests.netrc_server import netrc_named_server

# RFC 7636, appendix B: a verifier and its S256 challenge.
RFC_VERIFIER = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
RFC_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
REDIRECT = "http://127.0.0.1:8000/spotify/callback"

# =============================================================================
# Fixtures
# =============================================================================


@pytest.fixture
def credentials():
    """Valid SpotifyCredentials for testing."""
    return SpotifyCredentials(
        client_id="test_client_id",
    )


@pytest.fixture
def auth_manager(credentials):
    """SpotifyAuthManager instance for testing."""
    return SpotifyAuthManager(credentials)


@pytest.fixture
def valid_token_data():
    """Valid token dictionary."""
    return {
        "access_token": "test_access_token",
        "token_type": "Bearer",
        "expires_at": time.time() + 3600,
        "expires_in": 3600,
        "refresh_token": "test_refresh_token",
        "scope": "playlist-read-private",
    }


@pytest.fixture
def expired_token_data():
    """Expired token dictionary."""
    return {
        "access_token": "expired_access_token",
        "token_type": "Bearer",
        "expires_at": time.time() - 100,  # Expired
        "refresh_token": "test_refresh_token",
    }


def _mock_response(status_code=200, json_data=None):
    """Create a mock requests.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_data or {}
    resp.text = str(json_data) if json_data else ""
    return resp


# =============================================================================
# TokenInfo Tests
# =============================================================================


class TestTokenInfoFromDict:
    """Tests for TokenInfo.from_dict factory method."""

    def test_from_dict_with_valid_data(self, valid_token_data):
        """Should create TokenInfo from valid dictionary."""
        token = TokenInfo.from_dict(valid_token_data)

        assert token.access_token == "test_access_token"
        assert token.token_type == "Bearer"
        assert token.refresh_token == "test_refresh_token"
        assert not token.is_expired

    def test_from_dict_computes_expires_at_if_missing(self):
        """Should compute expires_at from expires_in if not provided."""
        data = {"access_token": "test", "token_type": "Bearer", "expires_in": 3600}

        before = time.time()
        token = TokenInfo.from_dict(data)
        after = time.time()

        # expires_at should be approximately now + 3600
        assert before + 3600 <= token.expires_at <= after + 3600

    def test_from_dict_with_missing_access_token(self):
        """Should raise SpotifyTokenError for missing access_token."""
        data = {"token_type": "Bearer"}

        with pytest.raises(SpotifyTokenError) as exc_info:
            TokenInfo.from_dict(data)
        assert "access_token" in str(exc_info.value)

    def test_from_dict_with_missing_token_type(self):
        """Should raise SpotifyTokenError for missing token_type."""
        data = {"access_token": "test"}

        with pytest.raises(SpotifyTokenError) as exc_info:
            TokenInfo.from_dict(data)
        assert "token_type" in str(exc_info.value)

    def test_from_dict_with_non_dict_input(self):
        """Should raise SpotifyTokenError for non-dict input."""
        with pytest.raises(SpotifyTokenError) as exc_info:
            TokenInfo.from_dict("not a dict")
        assert "must be a dictionary" in str(exc_info.value)

    def test_from_dict_with_none_input(self):
        """Should raise SpotifyTokenError for None input."""
        with pytest.raises(SpotifyTokenError):
            TokenInfo.from_dict(None)


class TestTokenInfoProperties:
    """Tests for TokenInfo properties."""

    def test_is_expired_false_for_valid_token(self, valid_token_data):
        """Should return False for non-expired token."""
        token = TokenInfo.from_dict(valid_token_data)
        assert token.is_expired is False

    def test_is_expired_true_for_expired_token(self, expired_token_data):
        """Should return True for expired token."""
        token = TokenInfo.from_dict(expired_token_data)
        assert token.is_expired is True

    def test_expires_in_seconds_positive_for_valid_token(self, valid_token_data):
        """Should return positive seconds for valid token."""
        token = TokenInfo.from_dict(valid_token_data)
        assert token.expires_in_seconds > 0

    def test_expires_in_seconds_negative_for_expired_token(self, expired_token_data):
        """Should return negative seconds for expired token."""
        token = TokenInfo.from_dict(expired_token_data)
        assert token.expires_in_seconds < 0

    def test_repr_holds_neither_token(self, valid_token_data):
        """Should leave the access and refresh tokens out of its repr."""
        shown = repr(TokenInfo.from_dict(valid_token_data))
        assert valid_token_data["access_token"] not in shown
        assert valid_token_data["refresh_token"] not in shown
        assert "expires_at=" in shown


class TestTokenInfoValidate:
    """Tests for TokenInfo.validate method."""

    def test_validate_success_for_valid_token(self, valid_token_data):
        """Should not raise for valid token."""
        token = TokenInfo.from_dict(valid_token_data)
        token.validate()  # Should not raise

    def test_validate_raises_for_expired_token(self, expired_token_data):
        """Should raise SpotifyTokenExpiredError for expired token."""
        token = TokenInfo.from_dict(expired_token_data)

        with pytest.raises(SpotifyTokenExpiredError):
            token.validate()


class TestTokenInfoToDict:
    """Tests for TokenInfo.to_dict method."""

    def test_to_dict_includes_required_fields(self, valid_token_data):
        """Should include all required fields."""
        token = TokenInfo.from_dict(valid_token_data)
        result = token.to_dict()

        assert "access_token" in result
        assert "token_type" in result
        assert "expires_at" in result

    def test_to_dict_includes_optional_fields_when_present(self, valid_token_data):
        """Should include optional fields when present."""
        token = TokenInfo.from_dict(valid_token_data)
        result = token.to_dict()

        assert "refresh_token" in result
        assert "scope" in result


# =============================================================================
# SpotifyAuthManager Tests
# =============================================================================


class TestSpotifyAuthManagerInit:
    """Tests for SpotifyAuthManager initialization."""

    def test_init_with_credentials(self, credentials):
        """Should initialize with credentials."""
        manager = SpotifyAuthManager(credentials)
        assert manager._credentials == credentials

    def test_init_with_custom_scopes(self, credentials):
        """Should accept custom scopes."""
        custom_scopes = ["playlist-read-private", "user-read-email"]
        manager = SpotifyAuthManager(credentials, scopes=custom_scopes)
        assert manager._scopes == custom_scopes

    def test_init_uses_default_scopes(self, credentials):
        """Should use default scopes when not provided."""
        manager = SpotifyAuthManager(credentials)
        assert manager._scopes == DEFAULT_SCOPES


class TestPkce:
    """The PKCE verifier and its S256 challenge (RFC 7636)."""

    def test_the_challenge_of_the_rfc_example_verifier_is_the_rfc_example_challenge(
        self,
    ):
        assert code_challenge(RFC_VERIFIER) == RFC_CHALLENGE

    def test_a_verifier_is_86_unreserved_characters_and_never_repeats(self):
        verifiers = {new_code_verifier() for _ in range(20)}
        assert len(verifiers) == 20
        assert all(
            re.fullmatch(r"[A-Za-z0-9_-]{86}", verifier) for verifier in verifiers
        )


def _query(url):
    return parse_qs(urlsplit(url).query)


class TestSpotifyAuthManagerGetAuthUrl:
    """Tests for get_auth_url method."""

    def test_get_auth_url_returns_url(self, auth_manager):
        """Should return a Spotify authorization URL."""
        url = auth_manager.get_auth_url(
            state="abc123", code_challenge=RFC_CHALLENGE, redirect_uri=REDIRECT
        )
        assert url.startswith("https://accounts.spotify.com/authorize?")

    def test_the_url_names_the_app_the_callback_the_scopes_and_the_state(
        self, auth_manager
    ):
        query = _query(
            auth_manager.get_auth_url(
                state="abc123", code_challenge=RFC_CHALLENGE, redirect_uri=REDIRECT
            )
        )
        assert query["client_id"] == ["test_client_id"]
        assert query["redirect_uri"] == [REDIRECT]
        assert query["response_type"] == ["code"]
        assert query["scope"] == [" ".join(DEFAULT_SCOPES)]
        assert query["state"] == ["abc123"]

    def test_the_url_carries_the_s256_challenge_and_always_shows_the_account_dialog(
        self, auth_manager
    ):
        query = _query(
            auth_manager.get_auth_url(
                state="abc123", code_challenge=RFC_CHALLENGE, redirect_uri=REDIRECT
            )
        )
        assert query["code_challenge_method"] == ["S256"]
        assert query["code_challenge"] == [RFC_CHALLENGE]
        assert query["show_dialog"] == ["true"]

    @pytest.mark.parametrize("missing", ["state", "code_challenge", "redirect_uri"])
    def test_no_url_can_be_built_without_a_state_a_challenge_and_a_redirect(
        self, auth_manager, missing
    ):
        arguments = {
            "state": "abc123",
            "code_challenge": RFC_CHALLENGE,
            "redirect_uri": REDIRECT,
        }
        del arguments[missing]
        with pytest.raises(TypeError):
            auth_manager.get_auth_url(**arguments)


class TestSpotifyAuthManagerExchangeCode:
    """Tests for exchange_code method."""

    @patch("raccoon.spotify.auth.requests.post")
    def test_exchange_code_success(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        """Should exchange code for token successfully."""
        mock_post.return_value = _mock_response(200, valid_token_data)

        token = auth_manager.exchange_code(
            "test_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
        )

        assert isinstance(token, TokenInfo)
        assert token.access_token == valid_token_data["access_token"]
        mock_post.assert_called_once()

    @patch("raccoon.spotify.auth.requests.post")
    def test_the_exchange_sends_the_client_id_and_the_verifier_in_the_body_and_nothing_in_a_header(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        mock_post.return_value = _mock_response(200, valid_token_data)

        auth_manager.exchange_code(
            "test_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
        )

        kwargs = mock_post.call_args.kwargs
        assert kwargs["data"] == {
            "grant_type": "authorization_code",
            "code": "test_code",
            "redirect_uri": REDIRECT,
            "client_id": "test_client_id",
            "code_verifier": RFC_VERIFIER,
        }
        assert "headers" not in kwargs
        assert kwargs["allow_redirects"] is False

    def test_no_code_can_be_exchanged_without_a_verifier(self, auth_manager):
        with pytest.raises(TypeError):
            auth_manager.exchange_code("test_code", redirect_uri=REDIRECT)

    def test_exchange_code_with_empty_code(self, auth_manager):
        """Should raise SpotifyAuthError for empty code."""
        with pytest.raises(SpotifyAuthError) as exc_info:
            auth_manager.exchange_code(
                "", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
            )
        assert "code is required" in str(exc_info.value)

    def test_exchange_code_with_none_code(self, auth_manager):
        """Should raise SpotifyAuthError for None code."""
        with pytest.raises(SpotifyAuthError):
            auth_manager.exchange_code(
                None, code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
            )

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @patch("raccoon.spotify.auth.requests.post")
    def test_a_redirect_from_the_token_endpoint_is_a_plain_token_error(
        self, mock_post, auth_manager, status
    ):
        mock_post.return_value = _mock_response(status)

        with pytest.raises(SpotifyTokenError) as raised:
            auth_manager.exchange_code(
                "test_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
            )
        assert type(raised.value) is SpotifyTokenError
        mock_post.return_value.json.assert_not_called()

    @patch("raccoon.spotify.auth.requests.post")
    def test_exchange_code_api_returns_error(
        self,
        mock_post,
        auth_manager,
    ):
        """Should raise SpotifyTokenError on non-200 response."""
        mock_post.return_value = _mock_response(
            400,
            {"error_description": "Invalid code"},
        )

        with pytest.raises(SpotifyTokenError, match="Invalid code"):
            auth_manager.exchange_code(
                "bad_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
            )

    @patch("raccoon.spotify.auth.requests.post")
    def test_exchange_code_network_failure(
        self,
        mock_post,
        auth_manager,
    ):
        """Should raise SpotifyTokenError on network failure."""
        mock_post.side_effect = Exception("Connection refused")

        with pytest.raises(SpotifyTokenError):
            auth_manager.exchange_code(
                "test_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
            )


class TestSpotifyAuthManagerRefreshToken:
    """Tests for refresh_token method."""

    @patch("raccoon.spotify.auth.requests.post")
    def test_refresh_token_success(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        """Should refresh token successfully."""
        token = TokenInfo.from_dict(valid_token_data)
        new_token_data = {
            **valid_token_data,
            "access_token": "new_access_token",
        }
        mock_post.return_value = _mock_response(200, new_token_data)

        new_token = auth_manager.refresh_token(token)

        assert new_token.access_token == "new_access_token"

    @patch("raccoon.spotify.auth.requests.post")
    def test_refresh_preserves_refresh_token_when_absent(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        """Should preserve original refresh_token when not in response."""
        token = TokenInfo.from_dict(valid_token_data)
        # Response without refresh_token
        new_token_data = {
            "access_token": "new_access",
            "token_type": "Bearer",
            "expires_in": 3600,
        }
        mock_post.return_value = _mock_response(200, new_token_data)

        new_token = auth_manager.refresh_token(token)

        assert new_token.refresh_token == "test_refresh_token"

    def test_refresh_token_without_refresh_token(self, auth_manager):
        """Should raise SpotifyTokenError when no refresh_token."""
        token_data = {
            "access_token": "test",
            "token_type": "Bearer",
            "expires_at": time.time() + 3600,
        }
        token = TokenInfo.from_dict(token_data)

        with pytest.raises(SpotifyTokenError) as exc_info:
            auth_manager.refresh_token(token)
        assert "no refresh_token" in str(exc_info.value)

    @patch("raccoon.spotify.auth.requests.post")
    def test_refresh_token_api_failure(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        """Should raise SpotifyTokenError on API failure."""
        token = TokenInfo.from_dict(valid_token_data)
        mock_post.return_value = _mock_response(
            400,
            {"error_description": "Invalid refresh token"},
        )

        with pytest.raises(SpotifyTokenError):
            auth_manager.refresh_token(token)

    @patch("raccoon.spotify.auth.requests.post")
    def test_refresh_token_network_error(
        self,
        mock_post,
        auth_manager,
        valid_token_data,
    ):
        """Should raise SpotifyTokenError on network error."""
        token = TokenInfo.from_dict(valid_token_data)
        mock_post.side_effect = Exception("Connection refused")

        with pytest.raises(SpotifyTokenError):
            auth_manager.refresh_token(token)

    @patch("raccoon.spotify.auth.requests.post")
    def test_a_refresh_sends_the_client_id_in_the_body_and_nothing_in_a_header(
        self, mock_post, auth_manager, valid_token_data
    ):
        mock_post.return_value = _mock_response(
            200, {"access_token": "new_access", "token_type": "Bearer"}
        )

        auth_manager.refresh_token(TokenInfo.from_dict(valid_token_data))

        kwargs = mock_post.call_args.kwargs
        assert kwargs["data"] == {
            "grant_type": "refresh_token",
            "refresh_token": "test_refresh_token",
            "client_id": "test_client_id",
        }
        assert "headers" not in kwargs
        assert kwargs["allow_redirects"] is False

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @patch("raccoon.spotify.auth.requests.post")
    def test_a_redirect_from_the_token_endpoint_is_a_plain_token_error_never_a_transient_one(
        self, mock_post, auth_manager, valid_token_data, status
    ):
        mock_post.return_value = _mock_response(status)

        with pytest.raises(SpotifyTokenError) as raised:
            auth_manager.refresh_token(TokenInfo.from_dict(valid_token_data))
        assert type(raised.value) is SpotifyTokenError
        assert not isinstance(raised.value, SpotifyReadTransientError)
        mock_post.return_value.json.assert_not_called()


class TestSpotifyAuthManagerEnsureValidToken:
    """Tests for ensure_valid_token method."""

    def test_ensure_valid_token_returns_valid_token(
        self, auth_manager, valid_token_data
    ):
        """Should return original token if not expired."""
        token = TokenInfo.from_dict(valid_token_data)

        result = auth_manager.ensure_valid_token(token)

        assert result.access_token == token.access_token

    @patch("raccoon.spotify.auth.requests.post")
    def test_ensure_valid_token_refreshes_expired_token(
        self,
        mock_post,
        auth_manager,
        expired_token_data,
    ):
        """Should refresh expired token."""
        token = TokenInfo.from_dict(expired_token_data)
        new_token_data = {
            "access_token": "new_token",
            "token_type": "Bearer",
            "expires_at": time.time() + 3600,
            "refresh_token": "new_refresh",
        }
        mock_post.return_value = _mock_response(200, new_token_data)

        result = auth_manager.ensure_valid_token(token)

        assert result.access_token == "new_token"
        assert not result.is_expired


class TestSpotifyAuthManagerRevokeToken:
    """Tests for revoke_token method (RFC 7009 best-effort)."""

    @patch("raccoon.spotify.auth.requests.post")
    def test_revoke_token_returns_true_on_200(self, mock_post, auth_manager):
        """Provider accepts revocation (HTTP 200)."""
        mock_post.return_value = _mock_response(200)

        result = auth_manager.revoke_token("test_token")

        assert result is True
        kwargs = mock_post.call_args.kwargs
        assert kwargs["data"] == {
            "token": "test_token",
            "token_type_hint": "access_token",
            "client_id": "test_client_id",
        }
        assert "headers" not in kwargs
        assert kwargs["timeout"] == 2
        assert kwargs["allow_redirects"] is False

    @patch("raccoon.spotify.auth.requests.post")
    def test_revoke_token_returns_false_on_non_200(
        self,
        mock_post,
        auth_manager,
    ):
        """Provider does not support revocation (HTTP 400/404)."""
        mock_post.return_value = _mock_response(400)

        result = auth_manager.revoke_token("test_token")

        assert result is False

    @patch("raccoon.spotify.auth.requests.post")
    def test_revoke_token_returns_false_on_network_error(
        self,
        mock_post,
        auth_manager,
    ):
        """Network error does not propagate."""
        mock_post.side_effect = Exception("Connection refused")

        result = auth_manager.revoke_token("test_token")

        assert result is False

    @patch("raccoon.spotify.auth.requests.post")
    def test_revoke_token_returns_false_on_timeout(
        self,
        mock_post,
        auth_manager,
    ):
        """Timeout does not propagate."""
        from requests.exceptions import Timeout

        mock_post.side_effect = Timeout("timed out")

        result = auth_manager.revoke_token("test_token")

        assert result is False


def test_no_token_request_carries_the_credentials_a_netrc_file_holds_for_the_host(
    auth_manager, valid_token_data, monkeypatch, tmp_path
):
    body = json.dumps(valid_token_data).encode()
    with netrc_named_server(monkeypatch, tmp_path, body) as (origin, received):
        auth_manager._TOKEN_URL = f"{origin}/api/token"
        auth_manager._REVOKE_URL = f"{origin}/api/revoke"

        token = auth_manager.exchange_code(
            "test_code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT
        )
        auth_manager.refresh_token(token)
        assert auth_manager.revoke_token(token.access_token) is True

    assert received == [
        ("/api/token", None),
        ("/api/token", None),
        ("/api/revoke", None),
    ]


def test_code_exchange_preserves_database_failure_from_dispatch_guard(auth_manager):
    failure = OperationalError(None, None, RuntimeError("database unavailable"))

    def check():
        raise failure

    with guard_spotify_dispatch(check), pytest.raises(OperationalError) as raised:
        auth_manager.exchange_code("test-code", code_verifier=RFC_VERIFIER, redirect_uri=REDIRECT)

    assert raised.value is failure
    assert raised_by_dispatch_guard(failure)
