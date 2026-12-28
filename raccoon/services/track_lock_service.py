"""
Service for managing per-track position locks within playlists.

Supports two lock tiers:
- Standard: auto-expires after 30 days.
- Super: permanent until manually removed.

Locked tracks are protected from shuffle reordering,
rotation swap-outs, and manual drag-and-drop in the Workshop.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from typing import Callable, Dict, List, Optional, Sequence, Set

from sqlalchemy.exc import OperationalError

from raccoon.enums import LockTier
from raccoon.models.db import TrackLock, db
from raccoon.services.base import commit_or_stage, lock_not_available, safe_commit
from raccoon.services.playlist_lock import (
    MUTATION_TIMEOUT_S,
    PlaylistBusyError,
    locked_commit_target,
    playlist_configuration_lock,
    playlist_lock,
)

logger = logging.getLogger(__name__)

STANDARD_EXPIRY_DAYS = TrackLock.STANDARD_EXPIRY_DAYS


class TrackLockError(Exception):
    """Base error for track lock operations."""

    pass


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def occurrence_date_from_spotify(value: Optional[str]) -> Optional[datetime]:
    """Normalize Spotify's optional addition timestamp for occurrence matching."""
    if not isinstance(value, str):
        return None
    try:
        return _utc(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        return None


def occurrence_date_is_unique(date, sibling_dates):
    """A date identifies a copy only when every same-URI row has a known date."""
    return date is not None and None not in sibling_dates and sibling_dates.count(date) == 1


def occurrence_dates_conflict(stored_date, observed_date):
    return stored_date is not None and observed_date is not None and stored_date != observed_date


def has_occurrence_pins(locks):
    return any(lock.occurrence_added_at is not None or lock.occurrence_snapshot_id is not None for lock in locks)


def pin_slots_need_observation(locks):
    """A saved slot alone cannot resolve an occurrence pin or competing legacy locks."""
    return has_occurrence_pins(locks) or len({lock.position for lock in locks}) != len(locks)


def _positions_by_value(values):
    positions = {}
    for index, value in enumerate(values):
        positions.setdefault(value, []).append(index)
    return positions


def _unique_dated_slot(positions, uri, date):
    matches = positions.get((uri, date), ())
    if date is None or (uri, None) in positions or len(matches) != 1:
        return None
    return matches[0]


class ObservedPinRows:
    """Index a complete Spotify observation once for occurrence matching."""

    def __init__(self, tracks, snapshot_id=None):
        self.keys = [(track["uri"], occurrence_date_from_spotify(track.get("added_at"))) for track in tracks]
        self.snapshot_id = snapshot_id
        self._positions = _positions_by_value(self.keys)

    def dated_position(self, uri, date):
        return _unique_dated_slot(self._positions, uri, date)

    def pin_position(self, position, uri, date, revision):
        if revision is None and date is not None:
            return self.dated_position(uri, date)
        if not 0 <= position < len(self.keys) or self.keys[position][0] != uri:
            return None
        if revision is not None and (
            revision != self.snapshot_id or occurrence_dates_conflict(date, self.keys[position][1])
        ):
            return None
        return position

    def resolve_locks(self, locks):
        """Map current slots to pin identities, refusing overlapping claims."""
        positions = {}
        legacy_slots = None
        mixed = has_occurrence_pins(locks)
        for lock in locks:
            stored_date, revision = lock.occurrence_added_at, lock.occurrence_snapshot_id
            date = _utc(stored_date) if isinstance(stored_date, datetime) else occurrence_date_from_spotify(stored_date)
            position = self.pin_position(lock.position, lock.track_uri, date, revision)
            if mixed and stored_date is None and revision is None and lock.created_at is not None:
                if legacy_slots is None:
                    legacy_slots = _positions_by_value(uri for uri, _ in self.keys)
                    dates = [date for _, date in self.keys]
                    dated_uris = {uri for uri, date in self.keys if date is not None}
                if lock.track_uri in dated_uris:
                    position = TrackLockService._legacy_before_slot(lock, legacy_slots[lock.track_uri], dates)
            if position is None or (stored_date is not None and date is None):
                if stored_date is None and revision is None:
                    continue  # An unmatched legacy slot remains best-effort.
                raise TrackLockConflict("Remove the affected lock in Workshop, then pin the copy you want.")
            if position in positions:
                raise TrackLockConflict(
                    "Two locks match the same copy. Remove the affected lock in Workshop and retry."
                )
            positions[position] = (lock.track_uri, date, revision)
        return positions


class TrackLockConflict(TrackLockError):
    """The request names a pin that is gone or belongs to another row."""


class StalePinBaseline(TrackLockConflict):
    """The Spotify revision or selected row could not be verified."""

    error_code = "stale_pin_baseline"

    def __init__(self):
        super().__init__("This playlist changed. Reload from Spotify and try again.")


class _RowObservationRequired(Exception):
    """The pin mutation needs a complete Spotify observation."""


def _defer_row_observation():
    raise _RowObservationRequired


@dataclass(frozen=True)
class _CollectLease:
    operation_id: int
    owner: str

    def matches(self, operation) -> bool:
        return (operation.id, operation.lease_owner) == (self.operation_id, self.owner)


def _collect_rows(repository, operation, playlist_id):
    from raccoon.services.operations.commands.routine_facts import plan_key
    from raccoon.services.operations.planner import TRACK_ADDED_AT

    before = repository.prepared_before_observation(db.session, operation.id, plan_key("raid"), playlist_id)
    if not isinstance(before, dict) or not isinstance(before.get("snapshot_id"), str) or not before["snapshot_id"]:
        return None
    uris, dates = before.get("track_uris"), before.get(TRACK_ADDED_AT)
    if not isinstance(uris, list) or not isinstance(dates, list) or len(uris) != len(dates):
        return None
    rows = [{"uri": uri, "added_at": date} for uri, date in zip(uris, dates, strict=True)]
    return rows, before["snapshot_id"]


class _SpotifyReadRequired(Exception):
    """The pin mutation reached its first Spotify read, and its caller's access is not checked yet."""


def _require_access_check():
    raise _SpotifyReadRequired


def mutate_pins(playlist_id, mutate, *, check_access=None, read_selection=None, read_tracks=None, **options):
    """Serialize pin changes with writers and read-only Collect reservations.

    Everyone who edits the playlist shares its execution lock. Most changes read only the database. One that
    needs Spotify gives the lock back, runs ``check_access`` and starts over, so an account that cannot edit
    the playlist never keeps the others waiting. Its read under the lock authorizes again.
    """
    if check_access is not None:
        try:
            return _mutate_pins(
                playlist_id, mutate, read_selection=read_selection and _require_access_check,
                read_tracks=read_tracks and _require_access_check, **options,
            )
        except _SpotifyReadRequired:
            check_access()
    return _mutate_pins(playlist_id, mutate, read_selection=read_selection, read_tracks=read_tracks, **options)


def _mutate_pins(playlist_id, mutate, *, read_selection, read_tracks, dated_create=None, workspace_id=None):
    from raccoon.services.operations.commands.routine_schemas import is_read_only_collect_reservation
    from raccoon.services.operations.repository import OperationRepository

    repository = OperationRepository()
    with playlist_lock(playlist_id, timeout_s=0) as execution_acquired:
        observation_started = datetime.now(timezone.utc)

        def attempt(observe=None, *, check_only=False, observed=False, collect_lease=None):
            with playlist_configuration_lock(playlist_id, timeout_s=MUTATION_TIMEOUT_S) as acquired:
                if not acquired:
                    raise PlaylistBusyError
                try:
                    check_completed = observed and (collect_lease is not None or db.engine.dialect.name == "sqlite")
                    active = repository.fence_started_overlap(
                        db.session, [playlist_id], completed_since=observation_started if check_completed else None,
                    )
                    collect = active[0] if len(active) == 1 and is_read_only_collect_reservation(
                        active[0], playlist_id,
                    ) else None
                    if collect_lease is not None:
                        if (collect is None or collect.workspace_id != workspace_id
                                or not collect_lease.matches(collect)):
                            raise PlaylistBusyError
                        return mutate(observe)
                    if execution_acquired and not active:
                        if not check_only:
                            return mutate(observe)
                        return None
                    if not observed and collect is not None:
                        if check_only:
                            if dated_create is None or collect.workspace_id != workspace_id:
                                raise PlaylistBusyError
                            proof = _collect_rows(repository, collect, playlist_id)
                            if proof is None:
                                return _CollectLease(collect.id, collect.lease_owner)
                            dated_create(*proof)
                        try:
                            return mutate(_defer_row_observation)
                        except _RowObservationRequired:
                            raise PlaylistBusyError from None
                    raise PlaylistBusyError
                except OperationalError as error:
                    sqlite_code = getattr(error.orig, "sqlite_errorcode", 0) & 0xff
                    if lock_not_available(error) or sqlite_code in (SQLITE_BUSY, SQLITE_LOCKED):
                        raise PlaylistBusyError from error
                    raise
                finally:
                    db.session.rollback()

        # Release the configuration lock and transaction across Spotify reads.
        # A live Collect supplies the execution reservation when we cannot hold it.
        if dated_create is not None:
            preflight = attempt(check_only=True)
            collect_lease = preflight if isinstance(preflight, _CollectLease) else None
            if preflight is not None and collect_lease is None:
                return preflight
            rows = read_tracks()
            dated_create(rows)
            return attempt(lambda: rows, observed=True, collect_lease=collect_lease)
        if read_selection is not None:
            attempt(check_only=True)
            read_selection()
        try:
            return attempt(
                _defer_row_observation if read_tracks is not None else None,
                observed=read_selection is not None,
            )
        except _RowObservationRequired:
            rows = read_tracks()
            return attempt(lambda: rows, observed=True)


class TrackLockService:
    """Manages per-track position locks."""

    @staticmethod
    def _active_filter():
        """SQLAlchemy filter clause for non-expired locks."""
        now = datetime.now(timezone.utc)
        return db.or_(
            TrackLock.expires_at.is_(None),
            TrackLock.expires_at > now,
        )

    @staticmethod
    @locked_commit_target("playlist_id")
    def create_standard_locks(workspace_id: int, playlist_id: str, rows: ObservedPinRows, positions: Sequence[int]):
        """Create only. A second request must never cycle tiers or relocate a sibling lock."""
        now = datetime.now(timezone.utc)
        pins = []
        for position in positions:
            uri, date = rows.keys[position]
            pins.append(TrackLock(
                workspace_id=workspace_id, spotify_playlist_id=playlist_id,
                track_uri=uri, position=position, lock_tier=LockTier.STANDARD,
                created_at=now, expires_at=now + timedelta(days=STANDARD_EXPIRY_DAYS),
                occurrence_added_at=date,
                occurrence_snapshot_id=None if rows.dated_position(uri, date) == position else rows.snapshot_id,
            ))

        saved = TrackLock.query.filter_by(workspace_id=workspace_id, spotify_playlist_id=playlist_id).all()
        active = [lock for lock in saved if lock.is_active]
        selected = {(pin.track_uri, pin.position) for pin in pins}
        if any((lock.track_uri, lock.position) in selected for lock in active):
            raise TrackLockConflict("A selected position is already locked. Refresh locks and try again.")

        # A dated pin can follow a copy away from its saved slot. Also refuse
        # to change how a legacy pin resolves by introducing the first dated pin.
        before = rows.resolve_locks(active)
        after = rows.resolve_locks(active + pins)
        if len(after) != len(active) + len(pins) or not before.items() <= after.items():
            raise TrackLockConflict("Check existing locks in Workshop before locking these tracks.")

        expired = [lock for lock in saved if (lock.track_uri, lock.position) in selected]
        if expired:
            for lock in expired:
                db.session.delete(lock)
            db.session.flush()
        db.session.add_all(pins)
        db.session.flush()
        result = [pin.to_dict() for pin in pins]
        safe_commit("lock selected tracks", TrackLockError)
        return result

    @staticmethod
    @locked_commit_target("playlist_id")
    def toggle_lock(
        workspace_id: int,
        playlist_id: str,
        track_uri: str,
        position: int,
        lock_id: Optional[int] = None,
        added_at: Optional[datetime] = None,
        *,
        create_only: bool = False,
        verify_pin_position: bool = False,
        snapshot_id: Optional[str] = None,
        create_snapshot_id: Optional[str] = None,
        read_tracks: Optional[Callable[[], Sequence[dict]]] = None,
        commit: bool = True,
    ) -> Optional[Dict]:
        """
        Cycle lock tier: unlocked -> standard -> super -> unlocked.

        ``lock_id`` names the pin being cycled. ``create_only`` requests a new
        pin, even when its date is unknown. Legacy callers can cycle by slot.
        ``added_at`` is the row's Spotify added_at, kept so the pin finds
        the same copy after a refresh. An explicit ID must name an active pin
        for that URI and agree with its stored date when both dates are known.
        With a verified playlist revision, the ID must also match the selected
        slot and date. An unstamped pin uses the observed legacy matching rule.
        A creation needs a fresh observation when a sibling pin might
        already hold the requested row or a stale pin occupies its slot.

        Returns:
            Dict with new lock state, or None if unlocked.
        """
        query = TrackLock.query.filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=playlist_id,
            track_uri=track_uri,
        )
        occurrence_date = _utc(added_at) if added_at is not None else None
        if lock_id is not None:
            existing = query.filter_by(id=lock_id).first()
            if existing is None or existing.is_expired:
                if verify_pin_position:
                    raise StalePinBaseline
                raise TrackLockConflict(
                    "That pin changed or was removed. Refresh locks and try again."
                )
            if verify_pin_position:
                stored_date = existing.occurrence_added_at
                if existing.occurrence_snapshot_id is not None:
                    if (
                        existing.occurrence_snapshot_id != snapshot_id or existing.position != position
                        or occurrence_dates_conflict(stored_date, occurrence_date)
                    ):
                        raise StalePinBaseline
                elif stored_date is not None and stored_date != occurrence_date:
                    raise StalePinBaseline
                else:
                    if read_tracks is None:
                        raise StalePinBaseline
                    observed = ObservedPinRows(read_tracks())
                    if stored_date is None:
                        dates = {pos: date for pos, (uri, date) in enumerate(observed.keys) if uri == track_uri}
                        matched = TrackLockService._legacy_before_slot(existing, dates, dates)
                    else:
                        matched = observed.dated_position(track_uri, stored_date)
                    if matched != position or observed.keys[matched][1] != occurrence_date:
                        raise StalePinBaseline
            if (
                occurrence_date is not None
                and existing.occurrence_added_at is not None
                and occurrence_date != existing.occurrence_added_at
            ):
                raise TrackLockConflict(
                    "That pin belongs to a different copy of this track. "
                    "Refresh locks and try again."
                )
        elif create_only or occurrence_date is not None:
            existing = TrackLockService._occurrence_slot(
                query.all(), track_uri, position, occurrence_date, read_tracks,
                create_only=create_only, snapshot_id=snapshot_id,
            )
        else:
            existing = query.filter_by(position=position).first()

        if existing is None or (lock_id is None and existing.is_expired):
            if existing is not None:
                db.session.delete(existing)
                db.session.flush()
            return TrackLockService._create_lock(
                workspace_id, playlist_id, track_uri,
                position, LockTier.STANDARD, occurrence_date,
                snapshot_id=create_snapshot_id or (snapshot_id if create_only and occurrence_date is None else None),
                commit=commit,
            )

        if existing.lock_tier == LockTier.STANDARD:
            existing.lock_tier = LockTier.SUPER
            existing.expires_at = None
            commit_or_stage(
                commit,
                "upgrade lock to super for "
                f"{track_uri} in {playlist_id}",
                TrackLockError,
            )
            return existing.to_dict()

        # Super lock -> unlock
        db.session.delete(existing)
        commit_or_stage(
            commit,
            f"unlock {track_uri} in {playlist_id}",
            TrackLockError,
        )
        return None

    @staticmethod
    def _occurrence_slot(pins, track_uri, position, requested_date, read_tracks, *, create_only, snapshot_id):
        """Return the pin to cycle, or free the slot for a verified creation."""
        conflict = (
            "That pin could not be matched to the current playlist. "
            "Reload from Spotify and try again."
        )
        already_pinned = "That copy is already pinned. Refresh locks and try again."
        existing = next((pin for pin in pins if pin.position == position), None)
        if existing is not None and existing.is_active:
            if existing.occurrence_snapshot_id is not None:
                if snapshot_id == existing.occurrence_snapshot_id:
                    raise TrackLockConflict(already_pinned)
                if snapshot_id is None and read_tracks is not None:
                    read_tracks()
                raise TrackLockConflict(conflict)
            if requested_date is None:
                raise TrackLockConflict(conflict)
        stale = existing is not None and (
            existing.occurrence_added_at != requested_date
            if existing.occurrence_added_at is not None
            else requested_date is not None and read_tracks is not None and requested_date > existing.created_at
        )
        active_at_slot = existing is not None and existing.is_active and not stale
        if active_at_slot and create_only:
            raise TrackLockConflict(already_pinned)
        if active_at_slot and (existing.occurrence_added_at is not None or read_tracks is None):
            return existing

        candidates = [
            pin for pin in pins
            if pin is not existing and pin.is_active and (
                pin.occurrence_snapshot_id != snapshot_id if pin.occurrence_snapshot_id is not None else (
                    requested_date is None or pin.occurrence_added_at == requested_date
                    or (pin.occurrence_added_at is None and requested_date <= pin.created_at)
                )
            )
        ]
        if not stale and not candidates and not active_at_slot:
            return existing

        if read_tracks is None:
            raise TrackLockConflict(conflict)
        dates = {}
        slots_by_date = {}
        for pos, track in enumerate(read_tracks()):
            if track["uri"] == track_uri:
                date = occurrence_date_from_spotify(track.get("added_at"))
                dates[pos] = date
                slots_by_date.setdefault(date, []).append(pos)
        if position not in dates or dates[position] != requested_date:
            raise TrackLockConflict(conflict)
        if active_at_slot:
            if TrackLockService._legacy_before_slot(existing, dates.keys(), dates) != position:
                raise TrackLockConflict(conflict)
            return existing

        for pin in candidates:
            if pin.occurrence_snapshot_id is not None:
                raise TrackLockConflict(conflict)
            if pin.occurrence_added_at is not None:
                matches = slots_by_date.get(pin.occurrence_added_at, [])
                pinned_position = TrackLockService._matching_slot(matches) if None not in slots_by_date else None
            else:
                pinned_position = TrackLockService._legacy_before_slot(
                    pin, dates.keys(), dates,
                )
            if pinned_position == position:
                raise TrackLockConflict(already_pinned)
            if pinned_position is None and create_only:
                raise TrackLockConflict(conflict)

        if stale and existing.is_active:
            TrackLockService._free_stale_slot(existing, pins, dates, conflict)
            return None
        return existing

    @staticmethod
    def _free_stale_slot(lock, pins, dates, conflict):
        """Move an active stale pin to its observed row, or delete an orphan."""
        matches = [
            pos for pos, date in dates.items()
            if date is not None and (
                date == lock.occurrence_added_at
                if lock.occurrence_added_at is not None
                else date <= lock.created_at
            )
        ]
        if not matches and None not in dates.values():
            db.session.delete(lock)
        elif (
            len(matches) != 1
            or None in dates.values()
        ):
            raise TrackLockConflict(conflict)
        else:
            destination = matches[0]
            occupant = next((pin for pin in pins if pin.position == destination), None)
            if occupant is not None:
                if occupant.is_active:
                    raise TrackLockConflict(conflict)
                db.session.delete(occupant)
                # Release the occupied slot before issuing the position update.
                db.session.flush()
            lock.position = destination
            lock.occurrence_added_at = dates[destination]
        db.session.flush()

    @staticmethod
    def _create_lock(
        workspace_id: int,
        playlist_id: str,
        track_uri: str,
        position: int,
        tier: str,
        added_at: Optional[datetime] = None,
        *,
        snapshot_id: Optional[str] = None,
        commit: bool = True,
    ) -> Dict:
        """Create a new TrackLock record."""
        now = datetime.now(timezone.utc)
        expires_at = None
        if tier == LockTier.STANDARD:
            expires_at = now + timedelta(
                days=STANDARD_EXPIRY_DAYS
            )

        lock = TrackLock(
            workspace_id=workspace_id,
            spotify_playlist_id=playlist_id,
            track_uri=track_uri,
            position=position,
            lock_tier=tier,
            created_at=now,
            expires_at=expires_at,
            occurrence_added_at=added_at,
            occurrence_snapshot_id=snapshot_id,
        )
        db.session.add(lock)
        commit_or_stage(
            commit,
            f"create {tier} lock for {track_uri} "
            f"at pos {position} in {playlist_id}",
            TrackLockError,
        )
        return lock.to_dict()

    @staticmethod
    @locked_commit_target("playlist_id")
    def unlock(
        workspace_id: int,
        playlist_id: str,
        track_uri: str,
    ) -> bool:
        """
        Remove a lock for a specific track.

        Returns:
            True if a lock was removed, False if none existed.
        """
        count = TrackLock.query.filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=playlist_id,
            track_uri=track_uri,
        ).delete()
        safe_commit(
            f"unlock {track_uri} in {playlist_id}",
            TrackLockError,
        )
        return count > 0

    @staticmethod
    @locked_commit_target("playlist_id")
    def bulk_unlock(
        workspace_id: int,
        playlist_id: str,
        track_uris: Optional[List[str]] = None,
        *,
        lock_id: Optional[int] = None,
        lock_ids: Optional[List[int]] = None,
        commit: bool = True,
    ) -> int:
        """
        Unlock multiple (or all) tracks in a playlist.

        Args:
            track_uris: Restrict to matching track URIs.
            lock_id: Restrict to one saved pin.
            lock_ids: Restrict to these active saved pins. An empty list matches nothing.

        Returns:
            Number of locks removed.
        """
        query = TrackLock.query.filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=playlist_id,
        )
        if lock_id is not None:
            query = query.filter_by(id=lock_id)
        if lock_ids is not None:
            query = query.filter(TrackLock.id.in_(lock_ids), TrackLockService._active_filter())
        if track_uris is not None:
            query = query.filter(
                TrackLock.track_uri.in_(track_uris)
            )
        count = query.delete(
            synchronize_session="fetch"
        )
        commit_or_stage(
            commit,
            f"bulk unlock {count} tracks in {playlist_id}",
            TrackLockError,
        )
        return count

    @staticmethod
    def get_locks_for_playlist(
        workspace_id: int,
        playlist_id: str,
    ) -> List[TrackLock]:
        """Return all active (non-expired) locks for a playlist."""
        return TrackLock.query.filter(
            TrackLock.workspace_id == workspace_id,
            TrackLock.spotify_playlist_id == playlist_id,
            TrackLockService._active_filter(),
        ).all()

    @staticmethod
    def get_locked_positions(
        workspace_id: int,
        playlist_id: str,
    ) -> Dict[int, str]:
        """
        Return {position: track_uri} for all active locks.

        Used by shuffle algorithms to know which positions
        are immovable.
        """
        locks = TrackLockService.get_locks_for_playlist(
            workspace_id, playlist_id,
        )
        return {lock.position: lock.track_uri for lock in locks}

    @staticmethod
    def get_observed_locked_positions(workspace_id, playlist_id, tracks, snapshot_id):
        """Resolve locks against the current playlist using their observed identity."""
        locks = TrackLockService.get_locks_for_playlist(workspace_id, playlist_id)
        if not pin_slots_need_observation(locks):
            # Routine execution uses the saved slots for legacy-only playlists.
            return {lock.position: lock.track_uri for lock in locks}
        pins = ObservedPinRows(tracks, snapshot_id).resolve_locks(locks)
        return {position: uri for position, (uri, _, _) in pins.items()}

    @staticmethod
    def get_locked_uris(
        workspace_id: int,
        playlist_id: str,
    ) -> Set[str]:
        """
        Return set of track URIs that are actively locked.

        Used by rotation to exclude locked tracks from
        the eligible swap-out pool.
        """
        locks = TrackLockService.get_locks_for_playlist(
            workspace_id, playlist_id,
        )
        return {lock.track_uri for lock in locks}

    @staticmethod
    def update_positions_after_reorder(
        workspace_id: int,
        playlist_id: str,
        new_uri_order: List[str],
        *,
        session=None,
        commit=True,
        sources: Optional[List[Optional[int]]] = None,
        before_uris: Optional[List[str]] = None,
        before_added_at: Optional[List[Optional[str]]] = None,
        after_added_at: Optional[List[Optional[str]]] = None,
        before_snapshot_id: Optional[str] = None,
        after_snapshot_id: Optional[str] = None,
    ) -> int:
        """Resolve pins in the prewrite observation, then follow their source rows.

        URI-only callers retain the unique-URI and exact-slot rules. With verified
        before and after observations but no sources, a URI unique on both sides
        can follow its verified replacement date. When pins converge on one slot,
        keep a single pin and delete the others.
        """
        if session is not None and commit:
            raise ValueError("An explicit track-lock session requires commit=False.")
        storage = session if session is not None else db.session
        locks = storage.query(TrackLock).filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=playlist_id,
        ).all()

        if not locks:
            return 0
        if before_snapshot_id and before_snapshot_id == after_snapshot_id and before_uris == new_uri_order:
            # Spotify confirmed the order never changed. Incomplete dates on a
            # read cannot remove a pin, transfer it, or strengthen its identity.
            return len(locks)

        after_slots = _positions_by_value(new_uri_order)
        before_slots = _positions_by_value(before_uris) if before_uris is not None else {}
        before_dates = (
            [occurrence_date_from_spotify(value) for value in before_added_at]
            if before_uris is not None and before_added_at is not None else None
        )
        after_dates = (
            [occurrence_date_from_spotify(value) for value in after_added_at] if after_added_at is not None else None
        )
        before_slots_by_date = (
            _positions_by_value(zip(before_uris, before_dates)) if before_dates is not None else {}
        )
        new_by_old = None
        if sources is not None and before_uris is not None:
            new_by_old = {
                old: new for new, old in enumerate(sources) if old is not None
            }
        after_slots_by_date = (
            _positions_by_value(zip(new_uri_order, after_dates))
            if new_by_old is None and after_dates is not None else {}
        )

        winners = {}
        for lock in locks:
            uri = lock.track_uri
            dated = lock.occurrence_added_at is not None
            anchored = lock.occurrence_snapshot_id is not None
            old_pos, old_date = lock.position, None
            if anchored:
                # A revision-bound pin identifies a slot within one revision.
                # A verified source mapping or a unique date on both sides can
                # carry that row to another revision.
                if lock.occurrence_snapshot_id == after_snapshot_id:
                    if (
                        not 0 <= old_pos < len(new_uri_order) or new_uri_order[old_pos] != uri
                        or (after_dates is not None
                            and occurrence_dates_conflict(lock.occurrence_added_at, after_dates[old_pos]))
                    ):
                        continue
                elif (
                    lock.occurrence_snapshot_id != before_snapshot_id or not after_snapshot_id
                    or before_uris is None or not 0 <= old_pos < len(before_uris) or before_uris[old_pos] != uri
                    or (before_dates is not None
                        and occurrence_dates_conflict(lock.occurrence_added_at, before_dates[old_pos]))
                ):
                    continue
                elif new_by_old is None:
                    if before_dates is None or after_dates is None:
                        continue
                    old_date = before_dates[old_pos]
                    old_siblings = [before_dates[pos] for pos in before_slots[uri]]
                    new_siblings = [after_dates[pos] for pos in after_slots.get(uri, [])]
                    if (
                        lock.occurrence_added_at not in (None, old_date)
                        or not occurrence_date_is_unique(old_date, old_siblings)
                        or not occurrence_date_is_unique(old_date, new_siblings)
                    ):
                        continue
            elif before_dates is not None:
                if dated:
                    old_pos = _unique_dated_slot(before_slots_by_date, uri, lock.occurrence_added_at)
                    if old_pos is None and new_by_old is not None:
                        # A mapped unique row survives an incremental edit even when
                        # Spotify omits its date. Keep the stored date until verified.
                        slots = before_slots.get(uri, [])
                        if len(slots) == 1 and before_dates[slots[0]] is None:
                            old_pos = slots[0]
                else:
                    old_pos = TrackLockService._legacy_before_slot(
                        lock, before_slots.get(uri, []), before_dates,
                    )
                if old_pos is None:
                    continue
                old_date = before_dates[old_pos]
            elif new_by_old is not None:
                old_pos = TrackLockService._matching_slot(before_slots.get(uri, []), None if dated else lock.position)

            new_date = None
            if anchored and lock.occurrence_snapshot_id == after_snapshot_id:
                new_pos = old_pos
                new_date = after_dates[new_pos] if after_dates is not None else None
            elif new_by_old is not None:
                new_pos = new_by_old.get(old_pos)
                if new_pos is None or new_uri_order[new_pos] != uri:
                    continue
                if after_dates is not None:
                    new_date = after_dates[new_pos]
                    if dated and not anchored and old_date is None and new_date not in (None, lock.occurrence_added_at):
                        # The missing prewrite date offered no evidence for rebinding this pin.
                        continue
            elif before_dates is not None and after_dates is not None:
                remaining = after_slots.get(uri, [])
                if len(before_slots[uri]) == len(remaining) == 1:
                    new_pos = remaining[0]
                    new_date = after_dates[new_pos]
                elif dated:
                    new_pos = _unique_dated_slot(after_slots_by_date, uri, old_date)
                    new_date = old_date
                else:
                    matches = after_slots_by_date.get((uri, old_date), [])
                    if len(matches) != len(before_slots_by_date[(uri, old_date)]):
                        # A change in indistinguishable copies cannot prove survival.
                        continue
                    new_pos = TrackLockService._matching_slot(matches, old_pos)
                    new_date = old_date
            else:
                remaining = after_slots.get(uri, [])
                if dated and after_dates is not None:
                    new_pos = _unique_dated_slot(after_slots_by_date, uri, lock.occurrence_added_at)
                else:
                    new_pos = TrackLockService._matching_slot(remaining, None if dated else old_pos)
            if new_pos is None:
                continue

            new_snapshot = None
            if anchored or (
                new_by_old is not None and old_date is not None and after_snapshot_id and (dated or new_date)
            ):
                # Mapping a slot proves where its row went. Bind a new revision
                # only when the pin also identified that row before the write.
                siblings = [after_dates[pos] for pos in after_slots[uri]] if after_dates is not None else []
                if not occurrence_date_is_unique(new_date, siblings):
                    new_snapshot = after_snapshot_id

            key = (uri, new_pos)
            # Prefer a live pin, then verified row identity, then the pin
            # already at the destination when only URI information is available.
            priority = (
                lock.is_active, dated or anchored, lock.position == new_pos,
                lock.lock_tier == LockTier.SUPER, -lock.id,
            )
            previous = winners.get(key)
            if previous is None or priority > previous[0]:
                winners[key] = (priority, lock.id, new_date, new_snapshot)

        positions = {
            lock_id: (pos, date, revision) for (_, pos), (_, lock_id, date, revision) in winners.items()
        }
        # Delete before parking movers on unused negative slots so the
        # unique slot constraint holds through swaps and merges.
        movers = []
        for lock in locks:
            new_pos, _, _ = positions.get(lock.id, (None, None, None))
            if new_pos is None:
                storage.delete(lock)
                logger.info(
                    "Deleted lock for %s at %s in %s: row removed, ambiguous or already pinned",
                    lock.track_uri, lock.position, playlist_id,
                )
            elif lock.position != new_pos:
                movers.append(lock)
        storage.flush()
        for lock in movers:
            lock.position = -lock.id
        storage.flush()
        for lock in locks:
            new_pos, date, revision = positions.get(lock.id, (None, None, None))
            if new_pos is None:
                continue
            lock.position = new_pos
            if date is not None:
                lock.occurrence_added_at = date
            lock.occurrence_snapshot_id = revision

        updated = len(positions)
        if commit:
            safe_commit(
                f"reconcile lock positions in {playlist_id} "
                f"({updated} updated)",
                TrackLockError,
            )
        else:
            storage.flush()
        return updated

    @staticmethod
    def _legacy_before_slot(lock, slots, dates):
        known = [pos for pos in slots if dates[pos] is not None]
        if not known:
            return TrackLockService._matching_slot(slots, lock.position)
        if len(known) != len(slots):
            # An undated sibling might also have been present when the pin was made.
            return None
        created_at = lock.created_at
        if isinstance(created_at, str):
            created_at = occurrence_date_from_spotify(created_at)
        if created_at is None:
            return None
        predating = [pos for pos in known if dates[pos] <= created_at]
        if len(predating) == 1:
            return predating[0]
        if lock.position in predating and len({dates[pos] for pos in predating}) == 1:
            return lock.position
        return None

    @staticmethod
    def _matching_slot(slots, position=None):
        if len(slots) == 1:
            return slots[0]
        return position if position in slots else None

    # ---------------------------------------------------------
    # Graceful-fallback helper for callers that should never
    # crash when the lock update fails.
    # ---------------------------------------------------------

    @staticmethod
    def safe_reconcile_positions(
        workspace_id: int,
        playlist_id: str,
        new_uris: List[str],
        **row_identity,
    ) -> None:
        """update_positions_after_reorder with graceful fallback."""
        try:
            TrackLockService.update_positions_after_reorder(
                workspace_id, playlist_id, new_uris, **row_identity
            )
        except Exception as e:
            db.session.rollback()
            logger.warning(
                "Failed to reconcile locks after "
                "reorder for %s: %s",
                playlist_id, e,
            )
