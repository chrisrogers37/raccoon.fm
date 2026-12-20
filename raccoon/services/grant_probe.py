"""Detect externally revoked grants even when a workspace has no scheduled work."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, select, update
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm import Session

from raccoon.enums import BrokenReason
from raccoon.models.db import SpotifyConnection, db
from raccoon.services.base import begin_sqlite_write
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.credential_refresher import CredentialRefresher, bound_lock_wait
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.workspace_control import lock_control, withdraw_workspace
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.deadline import spotify_deadline
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked
from raccoon.spotify.exceptions import SpotifyAppRejected, SpotifyGrantRevoked

PROBE_INTERVAL = timedelta(hours=12)
RETRY_INTERVAL = timedelta(minutes=15)


@dataclass(frozen=True)
class RetainedGrant:
    connection_id: int
    workspace_id: int
    client_id: str
    generation: int
    control_generation: int
    created_at: datetime
    already_revoked: bool

    def matches(self):
        return (
            SpotifyConnection.id == self.connection_id,
            SpotifyConnection.workspace_id == self.workspace_id,
            SpotifyConnection.client_id == self.client_id,
            SpotifyConnection.credential_generation == self.generation,
            SpotifyConnection.control_generation == self.control_generation,
            SpotifyConnection.created_at == self.created_at,
        )


def claim_due(now):
    """Reserve one generation for a bounded check. A crash releases it after the retry interval."""
    with Session(db.engine) as storage, storage.begin():
        if storage.get_bind().dialect.name == "sqlite":
            begin_sqlite_write(storage)
        connection = storage.scalar(
            select(SpotifyConnection)
            .where(
                SpotifyConnection.client_id.is_not(None),
                SpotifyConnection.encrypted_refresh_token.is_not(None),
                or_(SpotifyConnection.grant_probe_at.is_(None), SpotifyConnection.grant_probe_at <= now),
            )
            .order_by(SpotifyConnection.grant_probe_at.asc().nulls_first(), SpotifyConnection.id)
            .limit(1).with_for_update(skip_locked=True)
        )
        if connection is None:
            return None
        connection.grant_probe_at = now + RETRY_INTERVAL
        return RetainedGrant(
            connection.id, connection.workspace_id, connection.client_id, connection.credential_generation,
            connection.control_generation, connection.created_at,
            connection.broken_reason == BrokenReason.ACCESS_REVOKED,
        )


def _withdraw_revoked(grant):
    with Session(db.engine) as storage, storage.begin():
        # Check before and after locking, since the owner can close or rebind while a probe is in flight.
        if storage.scalar(select(SpotifyConnection.id).where(*grant.matches())) is None:
            return
        try:
            control = lock_control(storage, grant.workspace_id)
        except NoResultFound:
            return
        current = select(SpotifyConnection.id).where(*grant.matches()).with_for_update(key_share=True)
        if control.generation == grant.control_generation and storage.scalar(current) is not None:
            withdraw_workspace(storage, grant.workspace_id, cause="provider_revoked")


def _record_rejected_app(claim, next_probe):
    with Session(db.engine) as storage, storage.begin():
        bound_lock_wait(storage)
        try:
            control = lock_control(storage, claim.workspace_id)
        except NoResultFound:
            return False
        if control.blocks_spotify or control.generation != claim.control_generation:
            return False
        connection = storage.scalar(select(SpotifyConnection).where(*claim.matches()).with_for_update(key_share=True))
        if connection is None:
            return False
        connection.grant_probe_at = next_probe
        return SpotifyConnectionHealth.mark_locked_broken(storage, connection, BrokenReason.APP_REJECTED, control)


def probe_one(*, now=None):
    now = now or datetime.now(timezone.utc)
    claim = claim_due(now)
    if claim is None:
        return False
    revoked = claim.already_revoked
    if not revoked:
        refresher = CredentialRefresher(
            SpotifyAuthManager(SpotifyCredentials(claim.client_id)), claim.connection_id,
            client_id=claim.client_id, credential_generation=claim.generation,
            control_generation=claim.control_generation, probe_retained_grant=True,
        )
        try:
            with spotify_deadline(15):
                refresher.refresh_token()
        except SpotifyGrantRevoked:
            revoked = True
        except SpotifyAppRejected:
            if _record_rejected_app(claim, now + PROBE_INTERVAL):
                report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
            return True
        except SpotifyDispatchBlocked:
            return True  # The grant changed after the probe reservation.
        except Exception:
            # Transport failure alone cannot establish withdrawal. Leave the short retry scheduled.
            report_blocking_incident(BlockingIncident.SPOTIFY_UNAVAILABLE)
            return True
    if revoked:
        _withdraw_revoked(claim)
    else:
        with Session(db.engine) as storage, storage.begin():
            storage.execute(
                update(SpotifyConnection).where(*claim.matches()).values(grant_probe_at=now + PROBE_INTERVAL)
            )
    return True
