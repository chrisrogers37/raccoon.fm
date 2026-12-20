"""Where Spotify lives: the base of every Spotify URL the app builds.

``SPOTIFY_BASE_URL`` points the Web API, OAuth and the public pages the
playlist scraper reads at one local origin -- the test harness's fake Spotify
-- with their paths unchanged. Only a loopback origin is accepted, because the
OAuth token endpoint receives codes and refresh tokens; anything else fails at
import (``raccoon.loopback``). Unset, every URL is the production one.
Resolved once, at import, into the constants below. See
documentation/guides/testing-harness.md.
"""

import os

from raccoon.loopback import LocalOriginError, local_origin


class SpotifyBaseURLError(LocalOriginError):
    """SPOTIFY_BASE_URL is not a bare loopback origin."""


_origin = local_origin(os.environ.get("SPOTIFY_BASE_URL"), "SPOTIFY_BASE_URL", SpotifyBaseURLError)

API_BASE_URL = f"{_origin}/v1" if _origin else "https://api.spotify.com/v1"
ACCOUNTS_BASE_URL = _origin or "https://accounts.spotify.com"
OPEN_BASE_URL = _origin or "https://open.spotify.com"
