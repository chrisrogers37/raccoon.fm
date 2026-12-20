"""
Spotify credentials management.

Provides a dataclass for the Spotify app a call acts through, which does not
depend on Flask, and ``credentials_for`` for calls through a stored connection.
"""

from dataclasses import dataclass

from .exceptions import SpotifyAppUnavailable


@dataclass(frozen=True)
class SpotifyCredentials:
    """
    The Spotify app a call acts through: its client ID.

    The app is public: authorization uses PKCE, and no secret exists. The
    redirect URL is the site's, not the app's, so the calls that send it take
    it as an argument.

    Example:
        # Get them for the connection the call acts through
        credentials = credentials_for(connection)

        # Or create directly
        credentials = SpotifyCredentials(client_id='your_client_id')
    """

    client_id: str

    def __post_init__(self):
        """Validate credentials on creation."""
        if not self.client_id:
            raise ValueError("client_id is required")


def credentials_for(connection) -> SpotifyCredentials:
    """The credentials to act through ``connection``: as stored after a successful connect.

    ``connection`` is the workspace's ``SpotifyConnection``, and its client ID
    is the app the workspace saved. Its status is not looked at: connecting is
    how a broken app is fixed, so it must work whatever the status.

    Raises:
        SpotifyAppUnavailable: If there is no connection, or it holds no client ID.
    """
    client_id = getattr(connection, "client_id", None)
    if not client_id:
        raise SpotifyAppUnavailable("The workspace has no Spotify app saved")
    return SpotifyCredentials(client_id=client_id)
