"""Whether a workspace's Spotify connection can act: its status, and since when.

A connection acts only while its status is ok. Spotify's refusals mark it
broken where a client raises them, through the hook each client is built
with, and only a successful connect marks it ok again. Whether a workspace's
schedules are paused is never stored: a schedule runs only while its
workspace's connection is ok.
"""

import logging
from datetime import datetime, timezone
from typing import Callable, NamedTuple, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session, object_session

from raccoon.enums import ActivityType, BrokenReason, ConnectionStatus
from raccoon.models.db import Schedule, SpotifyConnection, db
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.activity_mail_fence import cancel_spotify_deliveries
from raccoon.services.connection_incidents import record_break, resolve_connection, routine_affected
from raccoon.services.credential_refresher import bound_lock_wait
from raccoon.services.workspace_control import lock_control, withdraw_workspace
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyGrantRevoked,
    SpotifyUserNotAllowed,
)

logger = logging.getLogger(__name__)

# The broken reason each of Spotify's refusals means, and what the activity log says about it.
_REASONS = (
    (SpotifyAppRejected, BrokenReason.APP_REJECTED),
    (SpotifyGrantRevoked, BrokenReason.ACCESS_REVOKED),
    (SpotifyUserNotAllowed, BrokenReason.USER_NOT_ALLOWED),
)
_DESCRIPTIONS = {
    BrokenReason.APP_REJECTED: "Spotify no longer recognises the workspace's Spotify app",
    BrokenReason.ACCESS_REVOKED: "Spotify access was removed",
    BrokenReason.USER_NOT_ALLOWED: "The Spotify account isn't on the app's list",
}


class ConnectionRef(NamedTuple):
    """A Spotify connection as a client's failure hook keeps it: its row and its workspace."""

    id: int
    workspace_id: int


def broken_reason_of(failure: BaseException) -> Optional[BrokenReason]:
    """The broken reason a refusal from Spotify means, or None for any other failure."""
    return next(
        (reason for kind, reason in _REASONS if isinstance(failure, kind)), None
    )


class SpotifyConnectionHealth:
    """The changes to a Spotify connection's status."""

    @staticmethod
    def mark_ok(connection: SpotifyConnection) -> None:
        """Mark the connection able to act: status ok, with no broken reason.

        Only a successful connect marks a connection ok, inside the
        transaction that stores the refresh token the connect received; the
        caller commits. When the status changes, the workspace's enabled
        schedules run again from their next slot: each one's
        ``definition_changed_at`` moves to now, the floor below which no slot
        is run (``scheduled_admission.eligibility_floor``), so a slot missed
        while the connection couldn't act is never made up. No other schedule
        field changes.
        """
        if connection.status != ConnectionStatus.OK:
            now = datetime.now(timezone.utc)
            connection.status = ConnectionStatus.OK
            connection.broken_reason = None
            connection.status_changed_at = now
            session = object_session(connection)
            # The caller's own changes flush at its commit, which handles
            # what the database refuses there; this update mustn't flush them.
            with session.no_autoflush:
                resolve_connection(session, connection, now)
                session.execute(
                    update(Schedule)
                    .where(
                        Schedule.workspace_id == connection.workspace_id,
                        Schedule.is_enabled.is_(True),
                    )
                    .values(definition_changed_at=now)
                )

    @staticmethod
    def mark_locked_broken(storage, connection, reason: BrokenReason, control) -> bool:
        """Apply a refusal under the connection's row lock and return whether its reason changed."""
        now = datetime.now(timezone.utc)
        activity_id = None
        changed = connection.broken_reason != reason
        if changed:
            connection.broken_reason = reason
        if changed and connection.status != ConnectionStatus.BROKEN:
            connection.status = ConnectionStatus.BROKEN
            connection.status_changed_at = now
            cancel_spotify_deliveries(storage, connection.workspace_id)
            activity_id = ActivityLogService.log(
                connection.workspace_id, ActivityType.SPOTIFY_APP_BROKEN, _DESCRIPTIONS[reason],
                metadata={"reason": reason.value}, commit=False, session=storage,
            ).id
        if routine_affected(storage, connection.workspace_id, control):
            record_break(storage, connection, reason, now, activity_id=activity_id)
        return changed

    @staticmethod
    def mark_broken(
        connection, reason: BrokenReason, generation: int, *,
        attempt_is_current: Optional[Callable[[Session], bool]] = None,
        control_generation: int | None = None,
    ) -> bool:
        """Mark the connection broken for ``reason``, unless its credentials have changed since ``generation``.

        ``connection`` is the connection's row, or a ``ConnectionRef`` to it.
        ``generation`` is the credential generation the refused client was
        built under: every connect and every new app raises the connection's,
        so a refusal from a client built before them does nothing but log a
        warning, and can't undo them.

        Locks the row for that generation, in a short transaction of its
        own that commits before this returns, so the mark outlives the
        caller's rollback. A connection that becomes broken gets its status,
        reason and ``status_changed_at``, and an activity row naming only the
        reason; one already broken gets the reason alone. It touches no
        schedule.

        Returns:
            Whether the connection is now broken for ``reason``.

        Raises:
            SQLAlchemyError: The row's lock or the database couldn't be had
                just now. Nothing is changed.
        """
        reason = BrokenReason(reason)
        with Session(db.engine) as storage, storage.begin():
            bound_lock_wait(storage)
            control = lock_control(storage, connection.workspace_id)
            if control.blocks_spotify or (control_generation is not None and control_generation != control.generation):
                return False
            if attempt_is_current is not None and not attempt_is_current(storage):
                return False
            row = storage.scalar(select(SpotifyConnection).where(
                SpotifyConnection.id == connection.id, SpotifyConnection.workspace_id == connection.workspace_id,
                SpotifyConnection.credential_generation == generation,
                SpotifyConnection.control_generation == control.generation,
            ).with_for_update(key_share=True))
            if row is None:
                logger.warning(
                    "A Spotify refusal for workspace %s came from a client built before its credentials changed;"
                    " the connection is left as it is",
                    connection.workspace_id,
                )
                return False
            SpotifyConnectionHealth.mark_locked_broken(storage, row, reason, control)
        logger.warning(
            "The Spotify connection of workspace %s is broken: %s",
            connection.workspace_id,
            reason.value,
        )
        return True

    @staticmethod
    def failure_hook(connection: SpotifyConnection) -> Callable[[BaseException], None]:
        """The typed-failure hook for a client built to act through ``connection``.

        It keeps the connection and its credential generation as they are
        when the client is built, and marks the connection broken for the
        reason a refusal from Spotify means (``mark_broken``). The HTTP client
        calls it where it raises ``SpotifyUserNotAllowed``, and the refresher
        once its row lock is released, so it never waits for a lock its own
        caller holds; either one logs and ignores an error it raises.
        """
        ref = ConnectionRef(connection.id, connection.workspace_id)
        generation = connection.credential_generation
        control_generation = connection.control_generation

        def hook(failure: BaseException) -> None:
            reason = broken_reason_of(failure)
            if reason == BrokenReason.ACCESS_REVOKED:
                with Session(db.engine) as storage, storage.begin():
                    control = lock_control(storage, ref.workspace_id)
                    current = storage.execute(select(
                        SpotifyConnection.credential_generation, SpotifyConnection.control_generation,
                    ).where(
                        SpotifyConnection.id == ref.id, SpotifyConnection.workspace_id == ref.workspace_id,
                    ).with_for_update(key_share=True)).one_or_none()
                    if current == (generation, control_generation) and control.generation == control_generation:
                        withdraw_workspace(storage, ref.workspace_id, cause="provider_revoked")
            elif reason is not None:
                SpotifyConnectionHealth.mark_broken(ref, reason, generation, control_generation=control_generation)

        return hook
