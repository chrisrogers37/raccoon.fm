"""Context-local authorization immediately before Spotify HTTP attempts."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar

from sqlalchemy.exc import SQLAlchemyError

from raccoon.spotify.deadline import SpotifyDeadlineError, check_deadline
from raccoon.spotify.exceptions import SpotifyAuthError, SpotifyReadTransientError
from raccoon.spotify.meter import current_meter


class SpotifyDispatchBlocked(SpotifyAuthError):
    def __init__(self):
        super().__init__("Spotify access for this work has ended.")


class SpotifyDispatchBlockedBeforeSend(SpotifyDispatchBlocked):
    """Authorization failed at a boundary that precedes sending the request."""


class SpotifyDispatchBusy(SpotifyReadTransientError):
    """Another transaction kept the workspace row locked past the dispatch's wait; nothing was sent.

    It is transient: the worker puts the attempt back and defers the run, and
    the web answers 503. ``retry_after`` is the number of seconds to wait.
    ``wait_started_at`` records when the caller started trying to acquire the lock.
    """

    def __init__(self, *, retry_after, wait_started_at=None):
        super().__init__("The workspace was busy, so the Spotify request was not sent.")
        self.retry_after = retry_after
        self.wait_started_at = wait_started_at

    def for_caller(self):
        """A signed-in view asks for cancellation so broad read fallbacks cannot absorb contention."""
        return SpotifyDispatchBusyCancel(self) if _busy_cancels_request.get() else self


class SpotifyDispatchBusyCancel(BaseException):
    """A busy workspace ending a web request: it passes ``except Exception`` fallbacks to the request's one answer.

    ``busy`` is the SpotifyDispatchBusy that answers the request.
    """

    def __init__(self, busy):
        super().__init__(str(busy))
        self.busy = busy


@contextmanager
def before_spotify_send():
    """Classify denials and expired budgets around work that cannot send the request."""
    try:
        yield
    except SpotifyDispatchBlocked as error:
        raise SpotifyDispatchBlockedBeforeSend() from error
    except SpotifyDeadlineError as error:
        setattr(error, _RAISED_BY_GUARD, True)
        raise


# Set on an error the guard raises. The error keeps its type, so a database error stays one.
_RAISED_BY_GUARD = "_raised_by_spotify_dispatch_guard"


@contextmanager
def _mark_guard_errors():
    try:
        yield
    except Exception as error:
        setattr(error, _RAISED_BY_GUARD, True)
        raise


def raised_by_dispatch_guard(error):
    """Whether the dispatch guard raised ``error``, rather than Spotify or the network.

    The guard runs before a write is sent, so a write it stopped was never sent.
    A denial there is ``SpotifyDispatchBlockedBeforeSend`` and a busy workspace
    ``SpotifyDispatchBusy``; any other error the guard raised, a database error
    included, keeps its type and is recognized here.
    """
    if isinstance(error, (SpotifyDispatchBlockedBeforeSend, SpotifyDispatchBusy)):
        return True
    return getattr(error, _RAISED_BY_GUARD, False)


def is_dispatch_database_error(error):
    """Identify database failures raised by the guard before Spotify dispatch."""
    return isinstance(error, SQLAlchemyError) and raised_by_dispatch_guard(error)


_guard = ContextVar("spotify_dispatch_guard", default=None)
_locked_guard = ContextVar("spotify_locked_dispatch_guard", default=None)


@contextmanager
def guard_spotify_dispatch(check, *, under_lock=None):
    token = _guard.set(check)
    locked = _locked_guard.set(under_lock)
    try:
        yield
    finally:
        _locked_guard.reset(locked)
        _guard.reset(token)


def check_spotify_dispatch(client_check=None):
    """Run the checks before a Spotify request: the context's, then ``client_check``, a client's own."""
    with _mark_guard_errors():
        check = _guard.get()
        if check is not None:
            check()
        if client_check is not None:
            client_check()


def check_spotify_under_lock(storage):
    check = _locked_guard.get()
    if check is not None:
        check(storage)


_wire_guard = ContextVar("spotify_wire_guard", default=None)


@contextmanager
def guard_spotify_wire(reserve):
    token = _wire_guard.set(reserve)
    try:
        yield
    finally:
        _wire_guard.reset(token)


def spotify_wire_is_guarded():
    return _wire_guard.get() is not None


_busy_cancels_request = ContextVar("spotify_busy_cancels_request", default=False)


@contextmanager
def cancel_request_when_busy():
    """In this context a busy reservation raises ``SpotifyDispatchBusyCancel``, which ends the request."""
    token = _busy_cancels_request.set(True)
    try:
        yield
    finally:
        _busy_cancels_request.reset(token)


@contextmanager
def authorize_spotify_wire():
    reserve = _wire_guard.get()
    meter = current_meter()
    sending = False
    try:
        with ExitStack() as stack:
            with before_spotify_send():
                if reserve is not None:
                    with meter.timing("workspace_seconds"):
                        stack.enter_context(reserve())
                check_deadline()
            sending = True
            meter.requests += 1
            yield
    except Exception as error:
        # Rollback can replace the preflight error when a connection drops. The
        # transport still hasn't been entered, whichever exception escapes cleanup.
        if not sending:
            setattr(error, _RAISED_BY_GUARD, True)
            if isinstance(error, SpotifyDispatchBusy):
                raise error.for_caller()
        raise
