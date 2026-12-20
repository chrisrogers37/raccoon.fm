"""Spotify credentials for background work, and the errors the durable operations raise.

``JobExecutorService._get_spotify_api`` builds the Spotify client the worker uses for a workspace's
stored refresh token. ``JobExecutionError`` and ``PlaylistVerificationError`` are what the operation
executors and live actions raise.
"""

from collections import Counter
from typing import List

from raccoon.models.db import Workspace
from raccoon.services.credential_refresher import CredentialRefresher, expired_token
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.workspace_control import grant_dispatch_hooks
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.credentials import credentials_for
from raccoon.spotify.exceptions import SpotifyTokenError


class JobExecutionError(Exception):
    """Raised when a scheduled job fails to execute.

    ``cause`` is the Spotify failure that triggered it, if any, so the run's
    error code can name it (``spotify_failure_of``).
    """

    def __init__(self, *args, cause: BaseException | None = None):
        super().__init__(*args)
        self.cause = cause


class PlaylistVerificationError(JobExecutionError):
    """Raised when post-write playlist state diverges from expected.

    Compares actual URIs to expected URIs as multisets so duplicate
    track counts must also match. Callers read `missing`, `extra`,
    `playlist_id`, `phase`, and `schedule_id` directly off the instance.
    """

    def __init__(
        self,
        playlist_id: str,
        expected: List[str],
        actual: List[str],
        schedule_id: int,
        phase: str,
    ):
        self.playlist_id = playlist_id
        self.expected = expected
        self.actual = actual
        self.schedule_id = schedule_id
        self.phase = phase

        exp_counter = Counter(expected)
        act_counter = Counter(actual)
        self.missing = list((exp_counter - act_counter).elements())
        self.extra = list((act_counter - exp_counter).elements())

        super().__init__(
            f"Schedule {schedule_id}: {phase} verification failed "
            f"— expected {len(expected)} tracks, got "
            f"{len(actual)}, missing {len(self.missing)}, "
            f"extra {len(self.extra)}"
        )


class JobExecutorService:
    """Builds the Spotify client that background work uses."""

    @staticmethod
    def _get_spotify_api(workspace: Workspace) -> SpotifyAPI:
        """
        Create a SpotifyAPI client that refreshes from the workspace's stored
        refresh token.

        The client starts with an expired access token, so it refreshes
        before its first call. Every refresh, the first included, goes through
        ``CredentialRefresher``, which reads the token stored on the
        workspace's Spotify connection and stores a rotated one. A refusal
        from Spotify marks the connection broken where the client raises it
        (``SpotifyConnectionHealth.failure_hook``).

        Raises:
            JobExecutionError: If there is no stored token, or the refresh
                fails.
            SpotifyRefreshUnavailable: If the stored token can't be reached
                just now. It is transient, so the run is deferred.
        """
        connection = workspace.spotify_connection
        if connection is None or not connection.encrypted_refresh_token:
            raise JobExecutionError(
                f"Workspace {workspace.id} has no stored "
                f"refresh token. User must log in to enable "
                f"scheduled operations."
            )

        try:
            hook = SpotifyConnectionHealth.failure_hook(connection)
            credentials = credentials_for(connection)
            refresher = CredentialRefresher(
                SpotifyAuthManager(credentials), connection.id,
                client_id=credentials.client_id, credential_generation=connection.credential_generation,
                on_typed_failure=hook, control_generation=connection.control_generation,
            )

            # Inject the Redis cache (None when Redis is unavailable) so
            # background jobs share the cached playlist/user data.
            from raccoon import get_spotify_grant_cache

            return SpotifyAPI(
                expired_token(),
                refresher,
                auto_refresh=True,
                cache=get_spotify_grant_cache(connection.cache_scope),
                on_typed_failure=hook,
                **grant_dispatch_hooks(
                    workspace.id, connection.id, connection.credential_generation,
                    connection.control_generation,
                ),
            )

        except SpotifyTokenError as e:
            raise JobExecutionError("Failed to refresh the Spotify token.", cause=e) from e
