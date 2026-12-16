"""Worker log fields are deliberately independent of public results and private journals."""

import logging
from contextlib import suppress

from sqlalchemy.exc import SQLAlchemyError

from shuffify.services.operations.journal import NeedsAttention, OperationAborted, OperationDeferred, ReadRetryExhausted
from shuffify.services.operations.repository import LeaseLost
from shuffify.spotify.deadline import SpotifyDeadlineError
from shuffify.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy
from shuffify.spotify.exceptions import (
    SpotifyPlaylistReadUnsettled,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
)

logger = logging.getLogger(__name__)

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
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        for kind, name in _CAUSES:
            if isinstance(error, kind):
                return name
        error = error.__cause__ or error.__context__ or getattr(error, "cause", None)
    return "other"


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
            lease.operation_id, "recovery" if lease.recovering else "initial", stage, cause, proof_retained,
        )
