"""Refresh a workspace's Spotify access token from the refresh token stored on its Spotify connection.

The connection row is the refresh token's only durable home: the session keeps none,
and the web and the worker both refresh through ``CredentialRefresher``. Spotify may
answer a refresh with a new refresh token and stop accepting the one it
replaced, so a refresh reads the stored token, refreshes and stores the new
one as one serialized step. Credential and workspace locks cover the send
and the local store. A separate refresh lock protects rotation while Spotify
answers without making account controls wait for the response.
"""

import logging
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from time import monotonic, sleep
from typing import Callable, Optional, Union

from sqlalchemy import select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from raccoon.models.db import SpotifyConnection, db
from raccoon.services.base import begin_sqlite_write, set_lock_timeout
from raccoon.services.token_service import TokenEncryptionError, TokenService
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from raccoon.spotify.deadline import spotify_deadline
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyGrantRevoked,
    SpotifyRefreshUnavailable,
    SpotifyTokenError,
)

logger = logging.getLogger(__name__)

# How long a refresh, or a save of the connection's app, waits for another
# transaction's lock on the row, in seconds. A refresh that would wait longer
# raises SpotifyRefreshUnavailable, with this as its retry_after.
LOCK_TIMEOUT_SECONDS = 10
KEPT_TOKEN_TTL_SECONDS = 120
REFRESH_DEADLINE_SECONDS = 30
# PostgreSQL's two-int advisory key space is separate from playlist locks.
_REFRESH_LOCK_NAMESPACE = 123004
_memory_refresh_lock = threading.Lock()

# The access token of a client built without one: already expired, so the
# client refreshes from the stored refresh token before its first call.
_EXPIRED_ACCESS_TOKEN = "expired_placeholder"


def expired_token() -> TokenInfo:
    """A token whose access token has expired, for a client that must refresh first."""
    return TokenInfo(access_token=_EXPIRED_ACCESS_TOKEN, token_type="Bearer", expires_at=0)


@dataclass(frozen=True)
class _CredentialVersion:
    client_id: str
    generation: int
    control_generation: int


class _KeptToken:
    """A rotated refresh token this process has not stored, and the stored ciphertext it replaces."""

    __slots__ = ("token", "replaces", "version", "marker", "deadline", "timer")

    def __init__(self, token: str, replaces: str, version: _CredentialVersion):
        self.token = token
        self.replaces = replaces
        self.version = version
        self.marker = object()
        self.deadline = monotonic() + KEPT_TOKEN_TTL_SECONDS
        self.timer = None

    def __repr__(self) -> str:
        return "<_KeptToken>"


# Rotated refresh tokens this process has not stored, by connection row id. Each is
# kept from the moment Spotify issues it, under the row lock, so the row's next
# refresh in this process uses it, one already waiting for the lock included,
# while its version and stored ciphertext still match. It is dropped after
# a successful store, a change in the grant, or the expiry timer.
_kept: dict = {}
_kept_lock = threading.Lock()


def _kept_for(connection_id: int, stored: Optional[str], version: _CredentialVersion) -> Optional[_KeptToken]:
    """The kept token for this row while it still replaces ``stored``; a stale one is dropped."""
    with _kept_lock:
        kept = _kept.get(connection_id)
        if kept is not None and (
            kept.replaces != stored or kept.version != version or monotonic() >= kept.deadline
        ):
            _drop_kept(connection_id, kept)
            kept = None
        return kept


def _drop_kept(connection_id: int, kept: _KeptToken) -> None:
    """Remove the current entry with the keeper's lock already held."""
    del _kept[connection_id]
    if kept.timer is not None:
        kept.timer.cancel()


def _expire_kept(connection_id: int, marker: object) -> None:
    with _kept_lock:
        kept = _kept.get(connection_id)
        if kept is not None and kept.marker is marker:
            _drop_kept(connection_id, kept)


def _keep(connection_id: int, kept: _KeptToken) -> None:
    with _kept_lock:
        existing = _kept.get(connection_id)
        if existing is not None:
            if existing.version == kept.version and existing.token == kept.token:
                kept.deadline = min(existing.deadline, kept.deadline)
            _drop_kept(connection_id, existing)
        # The timer holds a marker only, so it never extends the plaintext's lifetime.
        timer = threading.Timer(max(0, kept.deadline - monotonic()), _expire_kept, (connection_id, kept.marker))
        timer.daemon = True
        kept.timer = timer
        _kept[connection_id] = kept
        timer.start()


def _holds(connection_id: int, kept: _KeptToken) -> bool:
    """Whether ``kept`` is still the row's kept token, not used since by a later refresh that kept its own."""
    with _kept_lock:
        return _kept.get(connection_id) is kept and monotonic() < kept.deadline


def _forget(connection_id: int, kept: _KeptToken) -> None:
    """Drop ``kept`` while it is the row's kept token; one a later refresh kept in its place stays."""
    with _kept_lock:
        if _kept.get(connection_id) is kept:
            _drop_kept(connection_id, kept)


@contextmanager
def preserve_kept_rotation(connection: SpotifyConnection):
    """Carry an unsaved rotation forward while consent renews the same grant.

    The caller holds the rotation and row locks and commits inside this block.
    A rollback leaves the token available for the unchanged credential version.
    """
    connection_id = connection.id
    version = _CredentialVersion(connection.client_id, connection.credential_generation, connection.control_generation)
    kept = _kept_for(connection_id, connection.encrypted_refresh_token, version)
    if kept is not None:
        connection.encrypted_refresh_token = TokenService.encrypt_token(kept.token)
    yield
    if kept is not None:
        _forget(connection_id, kept)


def bound_lock_wait(storage: Session) -> None:
    """Bound PostgreSQL row lock waits or start a serialized SQLite writer.

    SQLite drops SELECT FOR UPDATE. Its credential writers must reserve the
    database before inspecting the generation or reading a refresh token.
    """
    dialect = storage.get_bind().dialect.name
    if dialect == "sqlite":
        begin_sqlite_write(storage)
    elif dialect == "postgresql":
        set_lock_timeout(storage, LOCK_TIMEOUT_SECONDS)


def _locked_stored_token(storage: Session, connection_id: int, version: _CredentialVersion) -> Optional[str]:
    """Lock and match the app and generation before reading their refresh token."""
    # FOR NO KEY UPDATE serializes credential writers without blocking foreign-key checks.
    current = storage.execute(
        select(SpotifyConnection.client_id, SpotifyConnection.credential_generation,
               SpotifyConnection.control_generation)
        .where(SpotifyConnection.id == connection_id)
        .with_for_update(key_share=True)
    ).one_or_none()
    if current is None:
        raise SpotifyTokenError(f"Connection {connection_id} has no stored refresh token")
    if current != (version.client_id, version.generation, version.control_generation):
        raise SpotifyRefreshUnavailable("The Spotify connection changed. Refresh through a new client.")
    return storage.scalar(
        select(SpotifyConnection.encrypted_refresh_token).where(SpotifyConnection.id == connection_id)
    )


@contextmanager
def _serialize_sqlite_refresh(engine):
    database = engine.url.database
    if database in (None, "", ":memory:"):
        if not _memory_refresh_lock.acquire(timeout=LOCK_TIMEOUT_SECONDS):
            raise SpotifyRefreshUnavailable("Another Spotify refresh is in progress.", retry_after=LOCK_TIMEOUT_SECONDS)
        try:
            yield
        finally:
            _memory_refresh_lock.release()
        return

    # Use a separate file so SQLite's VFS can lock its own database file,
    # including on platforms where the VFS uses flock.
    from fcntl import LOCK_EX, LOCK_NB, flock

    deadline = monotonic() + LOCK_TIMEOUT_SECONDS
    with open(f"{database}.spotify-refresh.lock", "ab") as handle:
        while True:
            try:
                flock(handle, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise SpotifyRefreshUnavailable(
                        "Another Spotify refresh is in progress.", retry_after=LOCK_TIMEOUT_SECONDS,
                    ) from None
                sleep(0.01)
        yield


@contextmanager
def serialize_refresh(engine, connection_id):
    """Serialize callers that use or retain the connection's rotating refresh token."""
    with Session(engine) as storage:
        if engine.dialect.name == "postgresql":
            with storage.begin():
                bound_lock_wait(storage)
                storage.execute(
                    text("SELECT pg_advisory_xact_lock(:namespace, :connection_id)"),
                    {"namespace": _REFRESH_LOCK_NAMESPACE, "connection_id": connection_id},
                )
                yield storage
        else:
            with _serialize_sqlite_refresh(engine):
                yield storage


@contextmanager
def _refresh_send_lock(storage):
    # Rolled-back savepoints release PostgreSQL row locks acquired after the
    # advisory lock, while the advisory lock survives until the rotation is stored.
    postgres = storage.get_bind().dialect.name == "postgresql"
    transaction = storage.begin_nested() if postgres else storage.begin()
    try:
        yield
    finally:
        if transaction.is_active:
            transaction.rollback()


def _workspace_for_refresh(storage, connection_id):
    workspace_id = storage.scalar(
        select(SpotifyConnection.workspace_id).where(SpotifyConnection.id == connection_id)
    )
    if workspace_id is None:
        raise SpotifyTokenError(f"Connection {connection_id} has no stored refresh token")
    return workspace_id


def _store(storage: Session, connection_id: int, refresh_token: str) -> None:
    storage.execute(
        update(SpotifyConnection).where(SpotifyConnection.id == connection_id).values(
            encrypted_refresh_token=TokenService.encrypt_token(refresh_token)
        )
    )


def _decrypt(stored: str, connection_id: int) -> str:
    try:
        return TokenService.decrypt_token(stored)
    except TokenEncryptionError as error:
        raise SpotifyTokenError(
            f"The stored refresh token for connection {connection_id} cannot be decrypted"
        ) from error


def refresh_unavailable(error: SQLAlchemyError, connection_id: Optional[int]) -> SpotifyRefreshUnavailable:
    """The transient refusal for a database error on the way to the stored refresh token.

    Its log line carries the error type and the row id only.
    """
    logger.warning(
        "Token refresh for connection %s could not use the database (%s)", connection_id, type(error).__name__
    )
    return SpotifyRefreshUnavailable(
        "The stored refresh token could not be read just now.", retry_after=LOCK_TIMEOUT_SECONDS,
    )


class CredentialRefresher:
    """Refresh a workspace's access token from the refresh token stored on its Spotify connection.

    ``SpotifyAPI`` takes it in place of the bare ``SpotifyAuthManager``. It
    calls only ``refresh_token`` and ``ensure_valid_token``, and the refresh
    token in the token it passes is ignored. The token it gets back carries no
    refresh token, so no client holds one.

    The probe_retained_grant option allows a consent refresh on a retained
    grant. A probe returns no access token and cannot back a resource client.

    Refreshes serialize on their own lock. The workspace and credential rows
    are locked for dispatch and again for storing a rotation. A rotation is
    stored while the grant is retained, also when another call marked the
    connection broken while Spotify answered. The access token is returned
    only if the connection is still ok after the store. A database refusal
    is transient.

    ``connection_id`` is the connection row, or a callable that finds it when a
    refresh first needs it and returns None when the workspace has none.
    The app and generation are fixed when the client is built. A later
    refresh that observes a replacement asks the caller to retry.
    ``on_typed_failure`` is called with a ``SpotifyAppRejected`` or
    ``SpotifyGrantRevoked`` once the refresh's transaction has ended.
    """

    def __init__(
        self,
        auth_manager: SpotifyAuthManager,
        connection_id: Union[Optional[int], Callable[[], Optional[int]]],
        *,
        client_id: str,
        credential_generation: int,
        control_generation: int = 0,
        probe_retained_grant: bool = False,
        on_typed_failure: Optional[Callable[[Exception], None]] = None,
    ):
        self._auth_manager = auth_manager
        self._connection_id = connection_id
        self._version = _CredentialVersion(client_id, credential_generation, control_generation)
        self._probe_retained_grant = probe_retained_grant
        self._on_typed_failure = on_typed_failure

    def ensure_valid_token(self, token_info: TokenInfo) -> TokenInfo:
        """``token_info`` while its access token is unexpired, else a refreshed token."""
        if self._probe_retained_grant:
            raise SpotifyTokenError("A consent probe cannot supply an access token.")
        if not token_info.is_expired:
            return token_info
        logger.info("Token expired, refreshing from the stored refresh token")
        return self.refresh_token(token_info)

    def refresh_token(self, token_info: Optional[TokenInfo] = None) -> TokenInfo | None:
        """Refresh with the stored refresh token, whatever ``token_info`` holds, and store a rotated one.

        Raises:
            SpotifyRefreshUnavailable: The client's connection version is stale
                or a database lock or connection failed.
            SpotifyDispatchBlocked: The connection can't act, before the send
                or after Spotify has answered.
            SpotifyAppRejected: Spotify refused the app (``invalid_client``).
            SpotifyGrantRevoked: Spotify refused the stored token (``invalid_grant``).
            SpotifyTokenError: There is no stored token, or Spotify refused
                the refresh otherwise.
        """
        try:
            fresh = self._refresh()
            return None if self._probe_retained_grant else fresh
        except (SpotifyAppRejected, SpotifyGrantRevoked) as failure:
            # The transaction has ended, so a hook that updates this row
            # doesn't wait for its lock.
            self._report(failure)
            raise

    def _row(self) -> int:
        connection_id = self._connection_id() if callable(self._connection_id) else self._connection_id
        if connection_id is None:
            raise SpotifyTokenError("There is no stored refresh token to refresh with")
        return connection_id

    def _refresh(self) -> TokenInfo:
        from raccoon.services.workspace_control import (
            lock_dispatch_control,
            require_current_grant,
            require_retained_grant,
            require_retained_grant_for_probe,
        )
        from raccoon.spotify.dispatch_guard import (
            check_spotify_dispatch,
            check_spotify_under_lock,
            guard_spotify_wire,
        )

        authorize = require_retained_grant_for_probe if self._probe_retained_grant else require_current_grant
        connection_id = rotated = None
        try:
            # The dispatch check and the row lookup read the database too.
            check_spotify_dispatch()
            connection_id = self._row()
            with serialize_refresh(db.engine, connection_id) as storage:
                postgres = storage.get_bind().dialect.name == "postgresql"
                workspace_id = _workspace_for_refresh(storage, connection_id)
                if not postgres:
                    storage.rollback()

                def locked_token(*, busy_retry_after=None):
                    lock_dispatch_control(storage, workspace_id, busy_retry_after=busy_retry_after)
                    return _locked_stored_token(storage, connection_id, self._version)

                def check_grant(check=authorize):
                    check(
                        connection_id, self._version.generation, self._version.control_generation, storage=storage,
                    )

                with _refresh_send_lock(storage):
                    stored = locked_token(busy_retry_after=LOCK_TIMEOUT_SECONDS)
                    if not stored:
                        raise SpotifyTokenError(f"Connection {connection_id} has no stored refresh token")
                    check_spotify_under_lock(storage)
                    check_grant()
                    kept = _kept_for(connection_id, stored, self._version)
                    presented = kept.token if kept is not None else _decrypt(stored, connection_id)

                @contextmanager
                def reserve():
                    with _refresh_send_lock(storage):
                        if locked_token(busy_retry_after=LOCK_TIMEOUT_SECONDS) != stored:
                            raise SpotifyRefreshUnavailable(
                                "The Spotify connection changed. Refresh through a new client.",
                            )
                        check_spotify_under_lock(storage)
                        check_grant()
                        yield

                # Preserve the operation's lease check under the short socket lock.
                # The enclosing preflight was already checked above.
                with guard_spotify_wire(reserve):
                    with spotify_deadline(REFRESH_DEADLINE_SECONDS):
                        fresh = self._auth_manager.refresh_token(replace(expired_token(), refresh_token=presented))

                if kept is not None or fresh.refresh_token != presented:
                    # A failed database reacquisition still leaves a provider rotation to store.
                    rotated = _KeptToken(fresh.refresh_token, stored, self._version)
                    _keep(connection_id, rotated)
                with (nullcontext() if postgres else storage.begin()):
                    if locked_token() != stored:
                        raise SpotifyRefreshUnavailable("The Spotify connection changed. Refresh through a new client.")
                    # Another call can have marked the connection broken since the send. Its grant is still retained.
                    check_grant(require_retained_grant)
                    if rotated is not None:
                        _store(storage, connection_id, rotated.token)
        except (SpotifyDispatchBlocked, SpotifyRefreshUnavailable, SpotifyTokenError):
            if rotated is not None:
                _forget(connection_id, rotated)
            raise
        except SQLAlchemyError as error:
            # rotated is set only once Spotify has answered, so fresh is bound whenever the refresh goes on.
            if rotated is None:
                raise refresh_unavailable(error, connection_id) from error
            self._store_again(connection_id, rotated, error)
        else:
            if rotated is not None:
                _forget(connection_id, rotated)
        if not self._probe_retained_grant:
            # Outside the store's transaction, so a refusal of the access token doesn't undo the store.
            try:
                require_current_grant(connection_id, self._version.generation, self._version.control_generation)
            except SQLAlchemyError as error:
                raise refresh_unavailable(error, connection_id) from error
        return replace(fresh, refresh_token=None)

    @staticmethod
    def _store_again(connection_id: int, rotated: _KeptToken, error: SQLAlchemyError) -> None:
        """Spotify has rotated the token and storing it failed: try once more.

        A failed retry leaves the token available in this process until its expiry.
        """
        logger.warning(
            "Storing the rotated refresh token for connection %s failed (%s); trying once more",
            connection_id, type(error).__name__,
        )
        from raccoon.services.workspace_control import lock_dispatch_control

        try:
            with serialize_refresh(db.engine, connection_id) as storage, (
                nullcontext() if storage.in_transaction() else storage.begin()
            ):
                lock_dispatch_control(storage, _workspace_for_refresh(storage, connection_id))
                if (_locked_stored_token(storage, connection_id, rotated.version) != rotated.replaces
                        or not _holds(connection_id, rotated)):
                    # A newer token was stored since, or a later refresh here used this one and kept its own.
                    _forget(connection_id, rotated)
                    return
                _store(storage, connection_id, rotated.token)
        except (SpotifyDispatchBlocked, SpotifyRefreshUnavailable, SpotifyTokenError):
            _forget(connection_id, rotated)
            raise
        except SQLAlchemyError as again:
            logger.warning(
                "Storing the rotated refresh token for connection %s failed again (%s); keeping it in this process",
                connection_id, type(again).__name__,
            )
        else:
            _forget(connection_id, rotated)

    def _report(self, failure: Exception) -> None:
        """Hand a typed failure to the hook, which can't change it."""
        if self._on_typed_failure is None:
            return
        try:
            self._on_typed_failure(failure)
        except Exception as error:
            logger.warning("The typed failure hook failed: %s", type(error).__name__)
