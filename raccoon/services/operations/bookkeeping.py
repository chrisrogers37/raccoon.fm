"""Existing local side effects staged in a fenced operation transaction."""

import logging
from copy import deepcopy

from raccoon.models.db import JobExecution, TrackLock
from raccoon.schemas.requests import check_row_sources
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.operations.planner import TRACK_ADDED_AT, apply_action_rows
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotService
from raccoon.services.storage_limits import StorageLimitReached
from raccoon.services.track_lock_service import TrackLockService

logger = logging.getLogger(__name__)


def verified_lock_rows(before, after, *, sources=None, prepend=(), append=(), remove=()):
    """Use complete observations and, when available, the writer's frozen row edits."""
    old, new = before["track_uris"], after["track_uris"]
    old_dates, new_dates = before.get(TRACK_ADDED_AT), after.get(TRACK_ADDED_AT)
    snapshots = {"before_snapshot_id": before.get("snapshot_id"), "after_snapshot_id": after.get("snapshot_id")}
    if old_dates is not None and len(old_dates) != len(old):
        old_dates = None
    if new_dates is not None and len(new_dates) != len(new):
        new_dates = None

    if prepend or append or remove:
        # These writers remove every copy of the selected URIs and insert at an end.
        removed = set(remove)
        kept = [i for i, uri in enumerate(old) if uri not in removed]
        if [*prepend, *(old[i] for i in kept), *append] == new:
            sources = [None] * len(prepend) + kept + [None] * len(append)
    try:
        check_row_sources(old, new, sources)
    except ValueError:
        logger.warning("Verified playlist order did not match its saved source mapping")
        sources = None
    return {**snapshots, "before_uris": old, "before_added_at": old_dates,
            "after_added_at": new_dates, "sources": sources}


def with_missing_snapshot(message, receipt):
    """A verified change's message. It says so when the receipt shows that its snapshot could not be stored."""
    if not receipt or receipt.get("status") != "failed":
        return message
    return f"{message} No snapshot of the previous order was stored. {receipt.get('reason', '')}".rstrip()


class OperationBookkeeping:
    """Use only inside repository.local_step; these helpers never commit or call Spotify."""

    def __init__(self, session, workspace_id, operation_id):
        self.session = session
        self.workspace_id = workspace_id
        self.operation_id = operation_id

    def optional(self, callback, *, fallback=None):
        """Roll back an optional effect while retaining a durable authored failure receipt."""
        from raccoon.services.operations.control import propagate_control
        from raccoon.services.state_service import StaleHistoryError

        try:
            with self.session.begin_nested():
                return callback()
        except StaleHistoryError:
            raise
        except Exception as error:
            propagate_control(error)
            logger.warning("Optional operation bookkeeping was unavailable", exc_info=True)
            receipt = deepcopy(fallback)
            if isinstance(error, StorageLimitReached):
                # Written for the account's owner. Any other error stays in the log.
                for item in filter(None, receipt if isinstance(receipt, list) else [receipt]):
                    item["reason"] = str(error)
            return receipt

    def snapshot(self, playlist_id, playlist_name, track_uris, snapshot_type, trigger_description=None, *, auto=False):
        """Capture and prune snapshots atomically, tagging the accepted operation's ID."""
        if auto and (not track_uris or not PlaylistSnapshotService.is_auto_snapshot_enabled(
            self.workspace_id, session=self.session,
        )):
            return None
        snapshot = PlaylistSnapshotService.create_snapshot(
            self.workspace_id, playlist_id, playlist_name, list(track_uris), snapshot_type,
            trigger_description=trigger_description, job_execution_id=self.operation_id,
            session=self.session, commit=False,
        )
        return snapshot.to_dict()

    def auto_snapshots(self, destinations, snapshot_type, description):
        """Stage a routine step's whole snapshot set; skipped destinations retain their empty receipt."""
        if not PlaylistSnapshotService.is_auto_snapshot_enabled(self.workspace_id, session=self.session):
            return [None] * len(destinations)
        snapshots = PlaylistSnapshotService.create_snapshots(
            self.workspace_id, [item for item in destinations if item[2]], snapshot_type, description,
            self.operation_id, session=self.session, commit=False,
        )
        by_playlist = {row.playlist_id: row.to_dict() for row in snapshots}
        return [by_playlist.get(key) for key, _, _ in destinations]

    def activity(self, activity_type, description, *, playlist_id=None, playlist_name=None, metadata=None):
        """Record the existing activity DTO in the same transaction as its step receipt."""
        activity = ActivityLogService.log(
            self.workspace_id, activity_type, description, playlist_id=playlist_id, playlist_name=playlist_name,
            metadata={**deepcopy(metadata or {}), "operation_id": self.operation_id},
            session=self.session, commit=False,
        )
        return activity.to_dict()

    def prepared_lock_rows(self, plan_key, before, after):
        """Reconstruct each written playlist's source rows from its frozen actions."""
        pinned = {
            playlist for playlist, in self.session.query(TrackLock.spotify_playlist_id).filter(
                TrackLock.workspace_id == self.workspace_id, TrackLock.spotify_playlist_id.in_(after),
            ).distinct()
        }
        if not pinned:
            return {}
        operation = self.session.get(JobExecution, self.operation_id)
        plan = operation.journal.get("runtime", {}).get("prepared", {}).get(plan_key, {})
        rows_by_resource = {}
        for action in plan.get("actions", ()):
            resource = action["resource"]
            if resource not in pinned:
                continue
            if resource not in rows_by_resource:
                rows_by_resource[resource] = [(uri, pos) for pos, uri in enumerate(before[resource]["track_uris"])]
            rows_by_resource[resource] = apply_action_rows(rows_by_resource[resource], action)

        identity = {}
        for resource, rows in rows_by_resource.items():
            observed = after[resource]
            sources = [source for _, source in rows] if [uri for uri, _ in rows] == observed["track_uris"] else None
            identity[resource] = verified_lock_rows(before[resource], observed, sources=sources)
        return identity

    def reconcile_prepared_locks(self, plan_key, applied):
        after = applied["after"]
        identities = self.prepared_lock_rows(plan_key, applied["before"], after)
        return self.reconcile_linked_locks(after, identities)

    def reconcile_linked_locks(self, after, identities):
        return {
            resource: self.reconcile_locks(resource, after[resource]["track_uris"], **identity)
            for resource, identity in identities.items()
        }

    def reconcile_locks(self, playlist_id, track_uris, **row_identity):
        """Reconcile pins with any verified row provenance in the same transaction."""
        return TrackLockService.update_positions_after_reorder(
            self.workspace_id, playlist_id, list(track_uris), session=self.session, commit=False,
            **row_identity,
        )
