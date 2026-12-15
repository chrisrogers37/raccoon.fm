"""
Workshop session service for saving and loading workshop state.

Handles CRUD operations for WorkshopSession records, enabling users
to save their track arrangements and resume later.
"""

import logging
from typing import List, Optional

from sqlalchemy.exc import NoResultFound

from shuffify.enums import ActivityType
from shuffify.models.db import WorkshopSession, db
from shuffify.services.activity_log_service import ActivityLogService
from shuffify.services.base import (
    get_owned_entity,
    get_workspace_or_raise,
    safe_commit,
)
from shuffify.services.storage_limits import StorageLimitReached, check_storage_growth, lock_storage_inventory
from shuffify.spotify.dispatch_guard import SpotifyDispatchBlocked, check_spotify_under_lock

logger = logging.getLogger(__name__)

# Maximum number of saved sessions per workspace per playlist
MAX_SESSIONS_PER_PLAYLIST = 10


def _lock_session_write(workspace_id):
    """Validate the request's grant under the inventory lock shared with withdrawal."""
    try:
        lock_storage_inventory(db.session, workspace_id)
        check_spotify_under_lock(db.session)
    except NoResultFound as error:
        db.session.rollback()
        raise SpotifyDispatchBlocked() from error
    except SpotifyDispatchBlocked:
        db.session.rollback()
        raise


def _stage_session_activity(workspace_id, activity_type, description, **details):
    """Save optional audit data within the checked session write transaction."""
    try:
        with db.session.begin_nested():
            ActivityLogService.log(workspace_id, activity_type, description, commit=False, **details)
    except Exception as error:
        logger.warning("Workshop session activity could not be saved (%s)", type(error).__name__)


class WorkshopSessionError(Exception):
    """Base exception for workshop session operations."""

    pass


class WorkshopSessionNotFoundError(WorkshopSessionError):
    """Raised when a workshop session cannot be found."""

    pass


class WorkshopSessionLimitError(WorkshopSessionError):
    """Raised when workspace has too many saved sessions for a playlist."""

    pass


class WorkshopSessionService:
    """Service for managing saved workshop sessions."""

    @staticmethod
    def save_session(
        workspace_id: int,
        playlist_id: str,
        session_name: str,
        track_uris: List[str],
        *,
        record_activity: bool = False,
        occurrence_map: Optional[dict] = None,
        draft_write_id: Optional[str] = None,
    ) -> WorkshopSession:
        """
        Save a workshop session for a workspace.

        Args:
            workspace_id: The workspace's internal database ID.
            playlist_id: The Spotify playlist ID.
            session_name: A user-provided name for this saved session.
            track_uris: Ordered list of track URIs.
            record_activity: Stage an activity entry in this write transaction.

        Returns:
            The created WorkshopSession instance.

        Raises:
            WorkshopSessionError: If the workspace does not exist.
            WorkshopSessionLimitError: If the workspace already has the max
                number of sessions for this playlist.
        """
        if not session_name or not session_name.strip():
            raise WorkshopSessionError(
                "Session name cannot be empty"
            )

        session_name = session_name.strip()

        workspace = get_workspace_or_raise(
            workspace_id, WorkshopSessionError
        )

        _lock_session_write(workspace.id)
        # Check session limit per playlist
        existing_count = WorkshopSession.query.filter_by(
            workspace_id=workspace.id, playlist_id=playlist_id
        ).count()

        if existing_count >= MAX_SESSIONS_PER_PLAYLIST:
            db.session.rollback()
            raise WorkshopSessionLimitError(
                f"Maximum of {MAX_SESSIONS_PER_PLAYLIST} saved "
                f"sessions per playlist reached. "
                f"Delete an existing session first."
            )

        try:
            check_storage_growth(db.session, WorkshopSession, workspace.id, [playlist_id], row_growth=1)
        except StorageLimitReached:
            db.session.rollback()
            raise

        ws = WorkshopSession(
            workspace_id=workspace.id,
            playlist_id=playlist_id,
            session_name=session_name,
        )
        ws.track_uris = track_uris
        # Sessions are full replacements. A legacy write also clears prior proof.
        ws.occurrence_map = occurrence_map
        ws.draft_write_id = draft_write_id

        db.session.add(ws)
        if record_activity:
            _stage_session_activity(
                workspace.id, ActivityType.WORKSHOP_SESSION_SAVE, f"Saved workshop session '{session_name}'",
                playlist_id=playlist_id, metadata={"session_name": session_name, "track_count": len(track_uris)},
            )
        safe_commit(
            f"save workshop session '{session_name}' for "
            f"workspace {workspace.id}, playlist {playlist_id} "
            f"({len(track_uris)} tracks)",
            WorkshopSessionError,
        )
        return ws

    @staticmethod
    def list_sessions(
        workspace_id: int, playlist_id: str
    ) -> List[WorkshopSession]:
        """
        List all saved workshop sessions for a workspace and playlist.

        Args:
            workspace_id: The workspace's internal database ID.
            playlist_id: The Spotify playlist ID.

        Returns:
            List of WorkshopSession instances, most recent first.
        """
        workspace = get_workspace_or_raise(workspace_id)
        if not workspace:
            return []

        return (
            WorkshopSession.query.filter_by(
                workspace_id=workspace.id, playlist_id=playlist_id
            )
            .order_by(WorkshopSession.updated_at.desc())
            .all()
        )

    @staticmethod
    def get_session(
        session_id: int, workspace_id: int
    ) -> WorkshopSession:
        """
        Get a specific workshop session by ID.

        Args:
            session_id: The workshop session database ID.
            workspace_id: The workspace's internal database ID (for ownership check).

        Returns:
            WorkshopSession instance.

        Raises:
            WorkshopSessionNotFoundError: If not found or not owned.
        """
        workspace = get_workspace_or_raise(
            workspace_id, WorkshopSessionNotFoundError
        )
        return get_owned_entity(
            WorkshopSession,
            session_id,
            workspace.id,
            WorkshopSessionNotFoundError,
        )

    @staticmethod
    def update_session(
        session_id: int,
        workspace_id: int,
        track_uris: List[str],
        session_name: Optional[str] = None,
        *,
        occurrence_map: Optional[dict] = None,
        draft_write_id: Optional[str] = None,
    ) -> WorkshopSession:
        """
        Update an existing workshop session.

        Args:
            session_id: The workshop session database ID.
            workspace_id: The workspace's internal database ID (for ownership check).
            track_uris: The new ordered list of track URIs.
            session_name: Optional new name for the session.

        Returns:
            The updated WorkshopSession instance.

        Raises:
            WorkshopSessionNotFoundError: If not found or not owned.
            WorkshopSessionError: If the update fails.
        """
        ws = WorkshopSessionService.get_session(session_id, workspace_id)
        _lock_session_write(workspace_id)

        ws.track_uris = track_uris
        # Sessions are full replacements. A legacy write also clears prior proof.
        ws.occurrence_map = occurrence_map
        ws.draft_write_id = draft_write_id
        if session_name is not None:
            ws.session_name = session_name.strip()
        safe_commit(
            f"update workshop session {session_id}: "
            f"'{ws.session_name}' ({len(track_uris)} tracks)",
            WorkshopSessionError,
        )
        return ws

    @staticmethod
    def delete_session(
        session_id: int, workspace_id: int, *, record_activity: bool = False,
    ) -> bool:
        """
        Delete a saved workshop session.

        Args:
            session_id: The workshop session database ID.
            workspace_id: The workspace's internal database ID (for ownership check).
            record_activity: Stage an activity entry in this write transaction.

        Returns:
            True if deleted successfully.

        Raises:
            WorkshopSessionNotFoundError: If not found or not owned.
            WorkshopSessionError: If the deletion fails.
        """
        ws = WorkshopSessionService.get_session(
            session_id, workspace_id
        )

        _lock_session_write(workspace_id)
        db.session.delete(ws)
        if record_activity:
            _stage_session_activity(
                workspace_id, ActivityType.WORKSHOP_SESSION_DELETE, f"Deleted workshop session {session_id}",
            )
        safe_commit(
            f"delete workshop session {session_id}",
            WorkshopSessionError,
        )
        return True
