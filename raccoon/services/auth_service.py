"""
Authentication service for Spotify OAuth flow.

Handles OAuth URL generation, token exchange, validation, and session management.
"""

import functools
import logging
from typing import Any, Dict, Optional, Tuple

from raccoon.services.credential_refresher import CredentialRefresher, expired_token
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.workspace_control import grant_dispatch_hooks, require_current_grant
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.deadline import SpotifyDeadlineError, remaining_seconds, spotify_deadline
from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy
from raccoon.spotify.exceptions import SpotifyRateLimitError, SpotifyRefreshUnavailable, SpotifyTokenError

logger = logging.getLogger(__name__)


class AuthenticationError(Exception):
    """Raised when authentication fails.

    ``cause`` is the failure that triggered it, if any, so the Spotify
    failure behind it can be found (``spotify_failure_of``).
    """

    def __init__(self, message: str, *, cause: Optional[BaseException] = None):
        super().__init__(message)
        self.cause = cause


class TokenValidationError(AuthenticationError):
    """Raised when token validation fails."""

    pass


class SpotifyNotConnected(Exception):
    """The signed-in workspace has no Spotify connection that can act."""


class SpotifyAppBroken(SpotifyNotConnected):
    """The signed-in workspace's Spotify connection is broken: Spotify refused
    its app, its access or its account, and only a connect can fix it."""


def token_binding(connection) -> Dict[str, Any]:
    """What a session token records about the Spotify connection it was issued for.

    The connection's credential generation rises whenever its credentials are
    replaced, so a token issued before then no longer matches.
    """
    control_generation = getattr(connection, "control_generation", 0)
    return {
        "connection_id": connection.id,
        "credential_generation": connection.credential_generation,
        "spotify_id": connection.spotify_id,
        **({"control_generation": control_generation} if control_generation else {}),
    }


def session_token(token_info: TokenInfo, binding: Dict[str, Any]) -> Dict[str, Any]:
    """A token as the session keeps it: the access token, its type and its
    expiry, and the connection it was issued for (``token_binding``).

    The refresh token is stored on the Spotify connection only.
    """
    return {
        "access_token": token_info.access_token,
        "token_type": token_info.token_type,
        "expires_at": token_info.expires_at,
        **binding,
    }


def bound_session_token(token: Any, connection) -> Optional[Dict[str, Any]]:
    """The session's token while it was issued for ``connection``'s account and
    current credentials, else None, so a reconnect never serves the old
    account's token."""
    if not AuthService.validate_session_token(token):
        return None
    binding = token_binding(connection)
    if token.get("control_generation", 0) != binding.get("control_generation", 0):
        return None
    return token if all(token.get(key) == value for key, value in binding.items()) else None


class AuthService:
    """Service for managing Spotify OAuth authentication."""

    @staticmethod
    def _auth_manager(credentials: SpotifyCredentials) -> SpotifyAuthManager:
        """Build an auth manager against the given credentials."""
        return SpotifyAuthManager(credentials)

    @staticmethod
    def get_auth_url(credentials: SpotifyCredentials, *, state: str, code_challenge: str, redirect_uri: str) -> str:
        """
        Generate the Spotify authorization URL.

        Args:
            credentials: The app's credentials, from ``credentials_for``.
            state: The state the callback must return.
            code_challenge: The PKCE challenge of the verifier the exchange will send.
            redirect_uri: The site's Spotify callback (``public_url``).

        Returns:
            The authorization URL to redirect users to.

        Raises:
            AuthenticationError: If URL generation fails.
        """
        try:
            return AuthService._auth_manager(credentials).get_auth_url(
                state=state, code_challenge=code_challenge, redirect_uri=redirect_uri
            )
        except Exception as e:
            logger.error("Failed to generate auth URL (%s)", type(e).__name__)
            raise AuthenticationError(f"Failed to generate authorization URL: {e}", cause=e) from e

    @staticmethod
    def exchange_code_for_account(
        credentials: SpotifyCredentials, code: str, *, code_verifier: str, redirect_uri: str
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """
        Exchange a connect's authorization code, then read the account it connects.

        The connect callback's own Spotify clients: the bare auth manager for
        the exchange, and a profile client with no refresh and no failure
        hook, so nothing inside them marks a connection. Every failure is
        raised as it comes, the typed ones included, for the callback to sort.

        Args:
            credentials: The app's credentials, from ``credentials_for``.
            code: The authorization code from the Spotify callback.
            code_verifier: The PKCE verifier whose challenge the authorize URL carried.
            redirect_uri: The callback the authorize URL named.

        Returns:
            The token data (access_token, refresh_token and the rest) and the
            Spotify user profile (GET /v1/me).

        Raises:
            SpotifyAppRejected: Spotify refused the app at the exchange.
            SpotifyGrantRevoked: Spotify refused the code or the verifier.
            SpotifyUserNotAllowed: The account isn't on the app's allow-list.
            TokenValidationError: The token answer lacks a required field.
        """
        token_data = AuthService._auth_manager(credentials).exchange_code(
            code, code_verifier=code_verifier, redirect_uri=redirect_uri
        ).to_dict()
        AuthService._validate_token_structure(token_data)
        # The profile proves the new consent before its cache scope exists.
        api = SpotifyAPI(TokenInfo.from_dict(token_data), auto_refresh=False)
        return token_data, api.get_current_user()

    @staticmethod
    def _validate_token_structure(token_data: Any) -> None:
        """
        Validate that token data has the required structure.

        Args:
            token_data: The token data to validate.

        Raises:
            TokenValidationError: If token structure is invalid.
        """
        if not isinstance(token_data, dict):
            raise TokenValidationError(
                f"Token data is not a dictionary: {type(token_data)}"
            )

        required_keys = ["access_token", "token_type"]
        missing_keys = [key for key in required_keys if key not in token_data]

        if missing_keys:
            raise TokenValidationError(f"Token missing required keys: {missing_keys}")

    @staticmethod
    def validate_session_token(token: Optional[Dict[str, Any]]) -> bool:
        """
        Check if a session token exists and has valid structure.

        Args:
            token: The token from session, or None.

        Returns:
            True if token is valid, False otherwise.
        """
        if not token:
            return False

        try:
            AuthService._validate_token_structure(token)
            return True
        except TokenValidationError:
            return False

    @staticmethod
    def get_authenticated_api(
        credentials: SpotifyCredentials,
        token: Optional[Dict[str, Any]],
        *,
        connection,
    ) -> SpotifyAPI:
        """
        Build an authenticated SpotifyAPI that refreshes from the stored refresh token.

        Args:
            credentials: The app's credentials, from ``credentials_for``.
            token: The session's access token, a cache. It is used only while
                it was issued for ``connection``'s account and current
                credentials (``bound_session_token``); otherwise the client
                refreshes before its first call.
            connection: The Spotify connection whose stored refresh token
                every refresh uses, and whose account the client acts as. A
                refreshed token is kept in the session, bound to it. A refusal
                from Spotify marks it broken where the client raises it
                (``SpotifyConnectionHealth.failure_hook``).

        Returns:
            An authenticated SpotifyAPI instance.

        Raises:
            AuthenticationError: If construction fails.
            SpotifyRefreshUnavailable: If the stored refresh token can't be
                reached just now. It is transient, not "signed out".
        """
        try:
            # Inject the Redis cache so responses are actually cached in
            # production (returns None when Redis is unavailable).
            from raccoon import get_spotify_grant_cache

            usable, binding = bound_session_token(token, connection), token_binding(connection)
            control_generation = binding.get("control_generation", 0)
            # Expiry is deliberately not pre-validated here. SpotifyAPI with
            # auto_refresh=True refreshes an expired token on construction and
            # on 401 retries, from the refresh token stored on the connection.
            token_info = TokenInfo.from_dict(usable) if usable else expired_token()
            hook = SpotifyConnectionHealth.failure_hook(connection)
            return SpotifyAPI(
                token_info,
                CredentialRefresher(
                    AuthService._auth_manager(credentials), binding["connection_id"],
                    client_id=credentials.client_id, credential_generation=binding["credential_generation"],
                    on_typed_failure=hook, control_generation=control_generation,
                ),
                auto_refresh=True,
                cache=get_spotify_grant_cache(connection.cache_scope),
                authenticated_user_id=binding["spotify_id"],
                on_token_refresh=functools.partial(AuthService._persist_token_to_session, binding=binding),
                on_typed_failure=hook,
                **grant_dispatch_hooks(
                    connection.workspace_id, binding["connection_id"],
                    binding["credential_generation"], control_generation,
                ),
            )
        except (SpotifyDeadlineError, SpotifyDispatchBusy, SpotifyRefreshUnavailable):
            raise
        except SpotifyRateLimitError as error:
            if remaining_seconds() is not None:
                raise
            raise AuthenticationError(f"Failed to create Spotify client: {error}", cause=error) from error
        except SpotifyTokenError as e:
            logger.error("Token initialization failed (%s)", type(e).__name__)
            raise AuthenticationError(f"Invalid or expired token: {e}", cause=e) from e
        except Exception as e:
            logger.error("Failed to create Spotify API client (%s)", type(e).__name__)
            raise AuthenticationError(f"Failed to create Spotify client: {e}", cause=e) from e

    @staticmethod
    def _persist_token_to_session(token_info: "TokenInfo", *, binding: Dict[str, Any]) -> None:
        """
        Write a refreshed access token and its expiry back to the Flask session.

        Wired as SpotifyAPI's ``on_token_refresh`` callback so a token refreshed
        mid-request is reused by subsequent requests instead of being
        discarded. The token is bound to the connection it was refreshed for.
        The refresh token is not written: the refresher has
        already stored a rotated one. No-ops outside a request context -- background
        scheduled jobs have no session to update, so they simply skip this.

        Best-effort: failures are logged and swallowed so token persistence can
        never break the request that triggered the refresh.

        Args:
            token_info: The freshly refreshed TokenInfo.
            binding: The connection it was refreshed for (``token_binding``).
        """
        from flask import has_request_context, session

        if not has_request_context():
            return

        try:
            require_current_grant(
                binding["connection_id"], binding["credential_generation"], binding.get("control_generation", 0),
            )
            session["spotify_token"] = session_token(token_info, binding)
            session.modified = True
            logger.debug("Persisted refreshed Spotify token to session")
        except Exception as e:
            logger.warning("Failed to persist refreshed token to session (%s)", type(e).__name__)

    @staticmethod
    def revoke_access_token(credentials: SpotifyCredentials, access_token: str) -> bool:
        """
        Best-effort revocation of a Spotify access token.

        Fire-and-forget: failures are logged at DEBUG and swallowed
        so the logout flow is never blocked.

        Args:
            credentials: The app's credentials, from ``credentials_for``.
            access_token: The access token to revoke.

        Returns:
            True if the provider accepted the revocation.
        """
        try:
            with spotify_deadline(2):
                return AuthService._auth_manager(credentials).revoke_token(access_token)
        except Exception as e:
            logger.debug("Token revocation skipped (%s)", type(e).__name__)
            return False
