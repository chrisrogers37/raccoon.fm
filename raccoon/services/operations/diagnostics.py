"""Worker log fields are deliberately independent of public results and private journals."""

import logging
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from time import monotonic

from sqlalchemy.exc import SQLAlchemyError

from raccoon.services.operations.control import error_chain
from raccoon.services.operations.journal import NeedsAttention, OperationAborted, OperationDeferred, ReadRetryExhausted
from raccoon.services.operations.repository import LeaseLost
from raccoon.spotify.deadline import SpotifyDeadlineError
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy
from raccoon.spotify.exceptions import (
    SpotifyPlaylistReadUnsettled,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
)
from raccoon.spotify.meter import meter_attempt

logger = logging.getLogger(__name__)
_attempt = ContextVar("operation_attempt", default=None)

# Most specific first. Never interpolate a provider message, retry key, step name or SQL.
_CAUSES = (
    (ReadRetryExhausted, "exhausted"),
    ((LeaseLost, SpotifyDispatchBlocked, SpotifyDispatchBusy, OperationAborted, OperationDeferred), None),
    (SpotifyDeadlineError, "deadline"),
    (SpotifyPlaylistReadUnsettled, "stale"),
    (SpotifyQuotaExceededError, "quota"),
    (SpotifyRateLimitError, "rate_limit"),
    (SpotifyReadTransientError, "transient_read"),
    (NeedsAttention, "needs_attention"),
    (SQLAlchemyError, "database"),
)


def _cause(error):
    # Command callbacks wrap database errors and sometimes worker control signals.
    for current in error_chain(error):
        for kind, name in _CAUSES:
            if isinstance(current, kind):
                return name
    return "other"


def _kind(lease):
    return "recovery" if lease.recovering else "initial"


def log_failure(lease, stage, error, *, proof_retained=False):
    """Describe a failed call, without claiming the operation or transaction failed."""
    # Diagnostics must not replace the original exception or change a recovery decision.
    # INFO is below the app's Sentry event and breadcrumb thresholds.
    with suppress(Exception):
        cause = _cause(error)
        if cause is None:
            return
        logger.info(
            "operation_id=%s attempt=%s stage=%s cause=%s proof_retained=%s",
            lease.operation_id, _kind(lease), stage, cause, proof_retained,
        )


def note_attempt(**facts):
    """Keep what the running attempt's last line reports: its ``runtime`` and its ``outcome``."""
    attempt = _attempt.get()
    if attempt is not None:
        attempt.update(facts)


@contextmanager
def log_attempt(lease):
    """End an attempt with one line that says where its time went, in numbers and fixed words.

    The outcome is the terminal state the attempt published, or ``deferred`` when the operation waits
    for a later attempt. One that ends with neither is ``interrupted``: its lease runs out and a later
    attempt recovers it.
    """
    started, facts = monotonic(), {"runtime": None, "outcome": "interrupted"}
    token = _attempt.set(facts)
    try:
        with meter_attempt() as spent:
            yield
    finally:
        _attempt.reset(token)
        with suppress(Exception):
            runtime = facts["runtime"]
            logger.info(
                "operation_id=%s attempt=%s outcome=%s seconds=%.1f requests=%s spotify_seconds=%.1f "
                "slowest_request_seconds=%.1f workspace_row_seconds=%.1f pause_seconds=%.1f playlist_reads=%s "
                "pages_read=%s steps_done=%s",
                lease.operation_id, _kind(lease), facts["outcome"], monotonic() - started, spent.requests,
                spent.answer_seconds, spent.slowest_seconds, spent.workspace_seconds, spent.pause_seconds,
                spent.playlist_reads, spent.pages, None if runtime is None else runtime.accepted_steps,
            )
