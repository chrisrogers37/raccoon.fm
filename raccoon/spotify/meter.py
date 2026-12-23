"""What one worker attempt spends on Spotify, in counts and seconds. It never learns what was asked for.

The transport, the dispatch guard, the retry waits and the playlist reads add to the meter of the running
attempt. Outside one, as in a web request, they add to a meter that nobody reads.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic

_running = ContextVar("spotify_meter", default=None)


@dataclass
class SpotifyMeter:
    requests: int = 0
    # From connecting to the end of the answer, over all requests, and for the slowest one.
    answer_seconds: float = 0.0
    slowest_seconds: float = 0.0
    # Waiting to reserve the workspace row, as every request does before it is sent. The row is let go while Spotify
    # is already answering, so that belongs to the answer.
    workspace_seconds: float = 0.0
    # Backing off before a request is tried again, and waiting out Spotify's read lag before a last look.
    pause_seconds: float = 0.0
    # Complete reads: a playlist that is read twice counts twice.
    playlist_reads: int = 0
    pages: int = 0

    @contextmanager
    def timing(self, name):
        """Add the time this block takes, however it ends."""
        started = monotonic()
        try:
            yield
        finally:
            setattr(self, name, getattr(self, name) + monotonic() - started)

    @contextmanager
    def request(self):
        """Time one request, less what it spent on the workspace row."""
        started, reserving = monotonic(), self.workspace_seconds
        try:
            yield
        finally:
            seconds = monotonic() - started - (self.workspace_seconds - reserving)
            self.answer_seconds += seconds
            self.slowest_seconds = max(self.slowest_seconds, seconds)


@contextmanager
def meter_attempt():
    """Run a block with a meter of its own."""
    meter = SpotifyMeter()
    token = _running.set(meter)
    try:
        yield meter
    finally:
        _running.reset(token)


def current_meter():
    return _running.get() or SpotifyMeter()
