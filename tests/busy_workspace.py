"""A busy workspace in route tests: the wire reservation gives up waiting for the row, so nothing is sent."""

from functools import wraps
from unittest.mock import patch

from raccoon.spotify.dispatch_guard import SpotifyDispatchBusy, authorize_spotify_wire

# The app's one answer to a busy workspace, with Retry-After: 10.
BUSY_ANSWER = {
    "success": False,
    "error_code": "workspace_busy",
    "message": "Your workspace is busy right now. Please try again in a moment.",
    "category": "error",
}


def _gives_up(*args, **kwargs):
    raise SpotifyDispatchBusy(retry_after=10)


def busy_workspace():
    """Every reservation a view takes finds the workspace row locked past its wait."""
    return patch("raccoon.services.workspace_control.reserve_grant_dispatch", _gives_up)


def over_the_wire(read):
    """``read``, taking the wire reservation first, as the transport does before it sends."""

    @wraps(read)
    def reserved(*args, **kwargs):
        with authorize_spotify_wire():
            return read(*args, **kwargs)

    return reserved


def assert_busy_answer(response):
    assert (response.status_code, response.headers.get("Retry-After")) == (503, "10"), response.get_json()
    assert response.get_json() == BUSY_ANSWER
