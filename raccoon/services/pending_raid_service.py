"""
Service for managing pending raid tracks.

Staged tracks live in the database until the user promotes (adds to
Spotify) or dismisses them from the workshop Track Inbox.
"""

from datetime import datetime, timezone
from typing import List

from sqlalchemy import func, select

from raccoon.enums import PendingRaidStatus
from raccoon.models.db import PendingRaidTrack, RaidPlaylistLink, db
from raccoon.services.base import safe_commit

INBOX_PAGE_SIZE = 20
INBOX_PREVIEW_SIZE = 3
_NEWEST_FIRST = (PendingRaidTrack.created_at.desc(), PendingRaidTrack.id.desc())


def _pending_query(workspace_id, *columns):
    return select(*columns).where(
        PendingRaidTrack.workspace_id == workspace_id,
        PendingRaidTrack.status == PendingRaidStatus.PENDING,
    )


def inbox_summary_query(workspace_id: int, after: str | None = None):
    """Select at most three preview rows for each destination on this page."""
    track = PendingRaidTrack
    target = track.target_playlist_id
    targets = _pending_query(workspace_id, target)
    if after is not None:
        targets = targets.where(target > after)
    candidates = targets.distinct().order_by(target).limit(INBOX_PAGE_SIZE + 1).subquery("candidates")

    # Carry the lookahead flag into the page, leaving the extra target out of ranking.
    page = select(
        candidates.c.target_playlist_id,
        (func.count().over() > INBOX_PAGE_SIZE).label("has_more"),
    ).order_by(candidates.c.target_playlist_id).limit(INBOX_PAGE_SIZE).subquery("page")
    ranked = _pending_query(
        workspace_id, track.id, target, page.c.has_more,
        func.count().over(partition_by=target).label("pending_count"),
        func.row_number().over(
            partition_by=target, order_by=_NEWEST_FIRST,
        ).label("preview_rank"),
    ).join(page, page.c.target_playlist_id == target).subquery("ranked")

    # Read display metadata only for the selected preview IDs. A missing link is valid.
    link = RaidPlaylistLink
    return select(
        ranked.c.target_playlist_id, ranked.c.pending_count, ranked.c.has_more, link.target_playlist_name,
        track.id, track.track_name, track.track_artists, track.source_name, track.source_playlist_id, track.created_at,
    ).select_from(ranked).join(
        track, (track.workspace_id == workspace_id) & (track.id == ranked.c.id),
    ).outerjoin(
        link, (link.workspace_id == workspace_id) & (link.target_playlist_id == ranked.c.target_playlist_id),
    ).where(ranked.c.preview_rank <= INBOX_PREVIEW_SIZE).order_by(ranked.c.target_playlist_id, ranked.c.preview_rank)


class PendingRaidSelectionError(ValueError):
    """Requested records are missing, dismissed, or outside the user's target."""


class PendingRaidService:
    """CRUD operations for pending raid tracks."""

    @staticmethod
    def list_pending(
        workspace_id: int,
        target_playlist_id: str,
    ) -> List[PendingRaidTrack]:
        """List all pending tracks for a playlist."""
        statement = _pending_query(workspace_id, PendingRaidTrack).where(
            PendingRaidTrack.target_playlist_id == target_playlist_id,
        ).order_by(*_NEWEST_FIRST)
        return db.session.scalars(statement).all()

    @staticmethod
    def pending_identities(workspace_id, target_playlist_id, *, for_draft=False):
        """Only staging needs artist and album membership for a later private shuffle."""
        row = PendingRaidTrack
        columns = [row.id, row.track_uri, row.created_at]
        if for_draft:
            columns.extend([row.track_album, row.track_artists, row.track_artist_names])
        statement = _pending_query(workspace_id, *columns).where(
            row.target_playlist_id == target_playlist_id,
        ).order_by(*_NEWEST_FIRST)
        return db.session.execute(statement).all()

    @staticmethod
    def inbox_summary(workspace_id: int, after: str | None = None):
        """Read destination counts and newest previews in one database snapshot."""
        destinations = {}
        next_cursor = None
        for row in db.session.execute(inbox_summary_query(workspace_id, after)):
            target = row.target_playlist_id
            if target not in destinations:
                destinations[target] = {
                    "target_playlist_id": target,
                    "target_playlist_name": (row.target_playlist_name or "").strip() or target,
                    "pending_count": row.pending_count,
                    "tracks": [],
                }
                if row.has_more:
                    next_cursor = target
            destinations[target]["tracks"].append({
                "id": row.id,
                "track_name": row.track_name,
                "track_artists": (row.track_artists or "").strip() or None,
                "source_name": (row.source_name or "").strip() or None,
                "source_playlist_id": row.source_playlist_id,
                "created_at": row.created_at.isoformat(),
            })
        return {"destinations": list(destinations.values()), "next_cursor": next_cursor}

    @staticmethod
    def get_for_finalize(workspace_id, target_playlist_id, track_ids):
        """Load exactly the captured IDs, including already promoted retries.

        Discovery source IDs on these rows are provenance, not the linked
        collection that finalization is authorized to clean up.
        """
        requested = set(track_ids)
        tracks = PendingRaidTrack.query.filter(
            PendingRaidTrack.id.in_(requested),
            PendingRaidTrack.workspace_id == workspace_id,
            PendingRaidTrack.target_playlist_id == target_playlist_id,
            PendingRaidTrack.status.in_([
                PendingRaidStatus.PENDING, PendingRaidStatus.PROMOTED,
            ]),
        ).all()
        if not requested or {track.id for track in tracks} != requested:
            raise PendingRaidSelectionError("Invalid captured track selection")
        return tracks

    @staticmethod
    def complete_finalize(tracks):
        """Transition only verified records after source removal is observed."""
        pending = [t for t in tracks if t.status == PendingRaidStatus.PENDING]
        for track in pending:
            track.status = PendingRaidStatus.PROMOTED
            track.resolved_at = datetime.now(timezone.utc)
        if pending:
            safe_commit("finalize verified pending tracks")
