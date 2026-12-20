"""Per-owner storage limits, checked inside the inventory writer's transaction."""

from sqlalchemy import select

from raccoon.models.db import PlaylistSnapshot, WorkshopSession
from raccoon.services.base import begin_sqlite_write, lock_workspace_inventory

MAX_WORKSPACE_SNAPSHOTS = 200
MAX_WORKSPACE_SESSIONS = 50
MAX_STORED_PLAYLISTS = 50


class StorageLimitReached(Exception):
    """A save would grow an inventory that is already full."""


def lock_storage_inventory(storage, workspace_id):
    """Start SQLite's writer transaction or hold the PostgreSQL owner lock through commit."""
    if storage.get_bind().dialect.name == "sqlite":
        begin_sqlite_write(storage)
    else:
        lock_workspace_inventory(workspace_id, session=storage)


def _would_exceed(storage, rows, growth, limit):
    """Only a net increase can violate a grandfathered inventory."""
    return growth > 0 and (growth > limit or storage.scalar(rows.offset(limit - growth).limit(1)) is not None)


def check_storage_growth(storage, model, workspace_id, playlist_ids, *, row_growth):
    """Check the whole save, including any rows released by same-playlist rotations."""
    limit, label = (
        (MAX_WORKSPACE_SNAPSHOTS, "snapshots") if model is PlaylistSnapshot
        else (MAX_WORKSPACE_SESSIONS, "saved sessions")
    )
    rows = select(model.id).where(model.workspace_id == workspace_id)
    if _would_exceed(storage, rows, row_growth, limit):
        raise StorageLimitReached(f"You can store up to {limit} {label}. Delete an existing one to save another.")

    snapshots = select(PlaylistSnapshot.playlist_id).where(PlaylistSnapshot.workspace_id == workspace_id)
    sessions = select(WorkshopSession.playlist_id).where(WorkshopSession.workspace_id == workspace_id)
    requested = set(playlist_ids)
    represented = snapshots.where(PlaylistSnapshot.playlist_id.in_(requested)).union(
        sessions.where(WorkshopSession.playlist_id.in_(requested))
    )
    new_ids = requested.difference(storage.scalars(represented))
    if _would_exceed(storage, snapshots.union(sessions), len(new_ids), MAX_STORED_PLAYLISTS):
        raise StorageLimitReached(
            f"You can store snapshots and sessions for up to {MAX_STORED_PLAYLISTS} playlists. "
            "Delete all snapshots and sessions for a playlist to save a new one."
        )
