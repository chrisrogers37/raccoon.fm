"""
Spotify API error handling.

Provides the api_error_handler decorator used by SpotifyAPI methods
to catch and convert unexpected exceptions.

Note: HTTP-level error handling (retries, rate limits, token refresh)
is handled by SpotifyHTTPClient. This module provides a thin wrapper
for unexpected exceptions only.
"""

import logging
from functools import wraps
from typing import Callable

from .dispatch_guard import SpotifyDispatchBlocked, is_dispatch_database_error
from .exceptions import (
    SpotifyAPIError,
    SpotifyNotFoundError,
    SpotifyRateLimitError,
    SpotifyTokenExpiredError,
)

logger = logging.getLogger(__name__)


def api_error_handler(func: Callable) -> Callable:
    """
    Decorator for handling unexpected errors in SpotifyAPI methods.

    HTTP-level errors (401, 404, 429, 5xx) and retries are handled by
    SpotifyHTTPClient. This decorator catches any remaining unexpected
    exceptions and converts them to SpotifyAPIError.
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (
            SpotifyAPIError,
            SpotifyDispatchBlocked,
            SpotifyNotFoundError,
            SpotifyRateLimitError,
            SpotifyTokenExpiredError,
        ):
            raise
        except Exception as e:
            if is_dispatch_database_error(e):
                raise
            logger.error(
                "Unexpected error in %s (%s)",
                func.__name__, type(e).__name__,
            )
            raise SpotifyAPIError("The Spotify request failed.") from e

    return wrapper
