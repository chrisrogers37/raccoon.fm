"""
Spotify authentication and token management.

Handles OAuth flow, token exchange, validation, and refresh.
This module is responsible for all authentication concerns,
separating them from data operations.
"""

import base64
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional
from urllib.parse import urlencode

import requests

from .credentials import SpotifyCredentials
from .deadline import SpotifyDeadlineError, check_deadline, remaining_timeout
from .dispatch_guard import is_dispatch_database_error, raised_by_dispatch_guard
from .endpoints import ACCOUNTS_BASE_URL
from .exceptions import (
    SpotifyAppRejected,
    SpotifyAuthError,
    SpotifyGrantRevoked,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
    SpotifyTokenError,
    SpotifyTokenExpiredError,
)
from .transport import UnchangedAuth, request_with_deadline

logger = logging.getLogger(__name__)


# The token endpoint's OAuth errors the app acts on, by their ``error`` code.
_TOKEN_FAILURES = {"invalid_client": SpotifyAppRejected, "invalid_grant": SpotifyGrantRevoked}


def _token_failure(body: Dict[str, Any], message: str) -> SpotifyTokenError:
    """The failure a refused token request raises: typed when Spotify's OAuth
    ``error`` is one the app acts on, else a plain ``SpotifyTokenError``."""
    error = body.get("error")
    failure = _TOKEN_FAILURES.get(error) if isinstance(error, str) else None
    if failure is None:
        return SpotifyTokenError(message)
    return failure(message, error=error, error_description=body.get("error_description"))


# Minimal scopes — every scope maps to a core feature.
# user-read-private is requested for user ID and display_name
# (needed for dashboard, ownership checks).
DEFAULT_SCOPES = [
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
    "user-read-private",
]


def new_code_verifier() -> str:
    """A PKCE code verifier: 86 URL-safe characters, inside RFC 7636's 43 to 128."""
    return secrets.token_urlsafe(64)


def code_challenge(verifier: str) -> str:
    """The S256 code challenge for ``verifier``: base64url(SHA-256(verifier)), unpadded (RFC 7636, 4.2)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


@dataclass
class TokenInfo:
    """
    Structured container for OAuth token information.

    Provides type-safe access to token data with validation
    and expiration checking.
    """

    access_token: str = field(repr=False)
    token_type: str
    expires_at: float
    refresh_token: Optional[str] = field(default=None, repr=False)
    scope: Optional[str] = None
    expires_in: Optional[int] = None

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TokenInfo":
        """
        Create TokenInfo from a dictionary.

        Args:
            data: Token dictionary from Spotify OAuth.

        Returns:
            TokenInfo instance.

        Raises:
            SpotifyTokenError: If required fields are missing.
        """
        if not isinstance(data, dict):
            raise SpotifyTokenError(
                f"Token data must be a dictionary, got {type(data)}"
            )

        required = ["access_token", "token_type"]
        missing = [k for k in required if k not in data]
        if missing:
            raise SpotifyTokenError(f"Token missing required fields: {missing}")

        # Handle expires_at - compute if not present
        expires_at = data.get("expires_at")
        if expires_at is None:
            expires_in = data.get("expires_in", 3600)
            expires_at = time.time() + expires_in

        return cls(
            access_token=data["access_token"],
            token_type=data["token_type"],
            expires_at=expires_at,
            refresh_token=data.get("refresh_token"),
            scope=data.get("scope"),
            expires_in=data.get("expires_in"),
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for storage/transmission."""
        result = {
            "access_token": self.access_token,
            "token_type": self.token_type,
            "expires_at": self.expires_at,
        }
        if self.refresh_token:
            result["refresh_token"] = self.refresh_token
        if self.scope:
            result["scope"] = self.scope
        if self.expires_in:
            result["expires_in"] = self.expires_in
        return result

    @property
    def is_expired(self) -> bool:
        """Check if the token has expired."""
        return self.expires_at < time.time()

    @property
    def expires_in_seconds(self) -> int:
        """Get seconds until expiration (negative if expired)."""
        return int(self.expires_at - time.time())

    def validate(self) -> None:
        """
        Validate that the token is usable.

        Raises:
            SpotifyTokenExpiredError: If the token has expired.
            SpotifyTokenError: If the token is invalid.
        """
        if not self.access_token:
            raise SpotifyTokenError("Token has no access_token")
        if self.is_expired:
            raise SpotifyTokenExpiredError(
                f"Token expired {abs(self.expires_in_seconds)} seconds ago"
            )


class SpotifyAuthManager:
    """
    Manages Spotify OAuth authentication.

    Handles authorization URL generation, token exchange,
    validation, and refresh. This class is stateless regarding
    tokens - it operates on tokens passed to it.

    Example:
        credentials = credentials_for(connection)
        auth_manager = SpotifyAuthManager(credentials)

        # Get auth URL for user to visit
        verifier = new_code_verifier()
        auth_url = auth_manager.get_auth_url(
            state=state, code_challenge=code_challenge(verifier), redirect_uri=redirect_uri
        )

        # Exchange code for token
        token_info = auth_manager.exchange_code(code, code_verifier=verifier, redirect_uri=redirect_uri)

        # Refresh if needed
        if token_info.is_expired:
            token_info = auth_manager.refresh_token(token_info)
    """

    def __init__(self, credentials: SpotifyCredentials, scopes: Optional[list] = None):
        """
        Initialize the auth manager.

        Args:
            credentials: SpotifyCredentials instance with OAuth credentials.
            scopes: Optional list of OAuth scopes. Defaults to DEFAULT_SCOPES.
        """
        self._credentials = credentials
        self._scopes = scopes or DEFAULT_SCOPES
        self._scope_string = " ".join(self._scopes)

    # Spotify OAuth endpoints
    _AUTHORIZE_URL = f"{ACCOUNTS_BASE_URL}/authorize"
    _TOKEN_URL = f"{ACCOUNTS_BASE_URL}/api/token"

    def get_auth_url(self, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        """
        Generate the Spotify authorization URL, for the code flow with PKCE.

        ``show_dialog`` makes Spotify show its account dialog every time, so a
        browser already signed in to another Spotify account can't connect it
        unseen.

        Args:
            state: The state the callback must return.
            code_challenge: The S256 challenge of the verifier the exchange will send.
            redirect_uri: The site's Spotify callback, where Spotify sends the browser back.

        Returns:
            The authorization URL to redirect users to.
        """
        params = {
            "client_id": self._credentials.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": self._scope_string,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": code_challenge,
            "show_dialog": "true",
        }
        return f"{self._AUTHORIZE_URL}?{urlencode(params)}"

    def _post_token_request(self, url: str, data: Dict[str, str], timeout: float) -> requests.Response:
        """Post to a token endpoint as a public client: the client ID in the
        body and no Authorization header, not even one from a .netrc file. A
        3xx answer is a refusal."""
        from raccoon.spotify.dispatch_guard import before_spotify_send, check_spotify_dispatch

        with before_spotify_send():
            timeout = remaining_timeout(timeout)
            check_spotify_dispatch()
        response = request_with_deadline(
            requests.post, "POST", url,
            data={**data, "client_id": self._credentials.client_id},
            auth=UnchangedAuth(),
            timeout=timeout,
            allow_redirects=False,
        )
        if 300 <= response.status_code < 400:
            raise SpotifyTokenError(f"Spotify answered the token request with HTTP {response.status_code}")
        return response

    def exchange_code(self, code: str, *, code_verifier: str, redirect_uri: str) -> TokenInfo:
        """
        Exchange an authorization code for tokens.

        Args:
            code: The authorization code from OAuth callback.
            code_verifier: The PKCE verifier whose challenge the authorize URL carried.
            redirect_uri: The callback the authorize URL named.

        Returns:
            TokenInfo with access and refresh tokens.

        Raises:
            SpotifyAuthError: If code is missing or invalid.
            SpotifyAppRejected: If Spotify refuses the app (``invalid_client``).
            SpotifyGrantRevoked: If Spotify refuses the code (``invalid_grant``).
            SpotifyTokenError: If token exchange fails otherwise.
        """
        if not code:
            raise SpotifyAuthError("Authorization code is required")

        try:
            response = self._post_token_request(
                self._TOKEN_URL,
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
                30,
            )

            if response.status_code == 429:
                try:
                    retry_after = max(0, int(response.headers.get("Retry-After")))
                except (TypeError, ValueError):
                    retry_after = None
                raise SpotifyRateLimitError("Spotify token endpoint is rate limited.", retry_after=retry_after)
            if response.status_code != 200:
                body = response.json()
                error_msg = body.get("error_description", response.text)
                raise _token_failure(body, f"Token exchange failed: {error_msg}")

            token_data = response.json()
            if not token_data:
                raise SpotifyTokenError("No token returned from Spotify")

            token_info = TokenInfo.from_dict(token_data)
            check_deadline()
            logger.info("Successfully exchanged code for token")
            return token_info

        except (SpotifyDeadlineError, SpotifyRateLimitError, SpotifyReadTransientError, SpotifyTokenError):
            raise
        except SpotifyAuthError:
            raise
        except Exception as e:
            if is_dispatch_database_error(e):
                raise
            check_deadline()
            logger.error("Token exchange failed (%s)", type(e).__name__)
            raise SpotifyTokenError(f"Token exchange failed: {e}")

    def refresh_token(self, token_info: TokenInfo) -> TokenInfo:
        """
        Refresh an expired token.

        A successful response hands rotating credentials to SpotifyAPI, which
        persists them before enforcing the completed workflow deadline.

        Args:
            token_info: The TokenInfo with a refresh_token.

        Returns:
            New TokenInfo with fresh access token.

        Raises:
            SpotifyAppRejected: If Spotify refuses the app (``invalid_client``).
            SpotifyGrantRevoked: If Spotify refuses the refresh token (``invalid_grant``).
            SpotifyTokenError: If refresh fails otherwise or no refresh_token available.

        An error the dispatch guard raises before the request is sent leaves as it is.
        """
        if not token_info.refresh_token:
            raise SpotifyTokenError("Cannot refresh: no refresh_token available")

        try:
            response = self._post_token_request(
                self._TOKEN_URL,
                {"grant_type": "refresh_token", "refresh_token": token_info.refresh_token},
                30,
            )

            if response.status_code == 429:
                try:
                    retry_after = max(0, int(response.headers.get("Retry-After")))
                except (TypeError, ValueError):
                    retry_after = None
                raise SpotifyRateLimitError("Spotify token endpoint is rate limited.", retry_after=retry_after)
            if 500 <= response.status_code < 600:
                raise SpotifyReadTransientError("Spotify token refresh is temporarily unavailable.")
            if response.status_code != 200:
                body = response.json()
                error_msg = body.get("error_description", response.text)
                raise _token_failure(body, f"Token refresh failed: {error_msg}")

            new_token_data = response.json()
            if not new_token_data:
                raise SpotifyTokenError("No token returned from refresh")

            # Spotify may not return a new refresh_token.
            # Preserve the original so we can refresh again later.
            if "refresh_token" not in new_token_data:
                new_token_data["refresh_token"] = token_info.refresh_token

            new_token_info = TokenInfo.from_dict(new_token_data)
            logger.info("Successfully refreshed token")
            return new_token_info

        except (SpotifyDeadlineError, SpotifyRateLimitError, SpotifyReadTransientError, SpotifyAuthError):
            raise
        except requests.RequestException as error:
            check_deadline()
            raise SpotifyReadTransientError("Spotify token refresh is temporarily unavailable.") from error
        except Exception as e:
            if raised_by_dispatch_guard(e):
                # Not a refusal of the token: the refresher answers a database error as unavailable.
                raise
            check_deadline()
            logger.error("Token refresh failed (%s)", type(e).__name__)
            raise SpotifyTokenError(f"Token refresh failed: {e}")

    def ensure_valid_token(self, token_info: TokenInfo) -> TokenInfo:
        """
        Ensure a token is valid, refreshing if necessary.

        Args:
            token_info: The token to validate/refresh.

        Returns:
            Valid TokenInfo (original or refreshed).

        Raises:
            SpotifyTokenError: If token cannot be made valid.
        """
        if not token_info.is_expired:
            return token_info

        logger.info("Token expired, attempting refresh")
        return self.refresh_token(token_info)

    _REVOKE_URL = f"{ACCOUNTS_BASE_URL}/api/revoke"

    def revoke_token(self, access_token: str) -> bool:
        """
        Best-effort token revocation.

        Posts to Spotify's revocation endpoint. Spotify does not
        currently support RFC 7009 — the call will return a non-200
        and be silently ignored. If Spotify adds support in the
        future, this will start working with no code change.

        Args:
            access_token: The access token to revoke.

        Returns:
            True if the revocation request succeeded, False otherwise.
        """
        try:
            response = self._post_token_request(
                self._REVOKE_URL,
                {"token": access_token, "token_type_hint": "access_token"},
                2,
            )
            # RFC 7009: 200 means revoked (or already invalid)
            if response.status_code == 200:
                logger.debug("Token revocation accepted")
                return True

            logger.debug(
                "Token revocation not supported (HTTP %d)",
                response.status_code,
            )
            return False
        except Exception as e:
            logger.debug("Token revocation failed (%s)", type(e).__name__)
            return False
