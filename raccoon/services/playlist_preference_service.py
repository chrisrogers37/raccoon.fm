"""
Service for managing per-workspace playlist display preferences.

Handles sort ordering, hide/show toggling, pin toggling,
bulk order updates for the dashboard playlist grid, and the
shuffle method a playlist remembers.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List

from sqlalchemy.exc import NoResultFound

from raccoon.models.db import PlaylistPreference, PlaylistShuffleMethod, db
from raccoon.services.base import commit_or_stage, safe_commit
from raccoon.services.storage_limits import lock_storage_inventory
from raccoon.services.user_settings_service import UserSettingsService
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, check_spotify_under_lock

logger = logging.getLogger(__name__)


def _lock_preference_write(workspace_id: int) -> None:
    """Recheck the captured grant in the transaction that edits the inventory."""
    try:
        lock_storage_inventory(db.session, workspace_id)
        check_spotify_under_lock(db.session)
    except NoResultFound as error:
        db.session.rollback()
        raise SpotifyDispatchBlocked() from error
    except SpotifyDispatchBlocked:
        db.session.rollback()
        raise


class PlaylistPreferenceError(Exception):
    """Base error for playlist preference operations."""

    pass


class PlaylistPreferenceNotFoundError(
    PlaylistPreferenceError
):
    """Raised when a preference record is not found."""

    pass


class PlaylistPreferenceService:
    """Manages PlaylistPreference CRUD operations."""

    @staticmethod
    def get_workspace_preferences(
        workspace_id: int,
    ) -> Dict[str, PlaylistPreference]:
        """
        Get all playlist preferences for a workspace.

        Returns:
            Dict mapping spotify_playlist_id to
            PlaylistPreference.
        """
        prefs = PlaylistPreference.query.filter_by(
            workspace_id=workspace_id
        ).all()
        return {
            p.spotify_playlist_id: p for p in prefs
        }

    @staticmethod
    def save_order(
        workspace_id: int,
        ordered_playlist_ids: List[str],
        *, commit: bool = True,
    ) -> int:
        """
        Bulk upsert sort_order for an ordered list of
        playlist IDs.

        Creates preference records for playlists that don't
        have one. Updates sort_order for existing records.

        Returns:
            Number of preferences updated/created.
        """
        _lock_preference_write(workspace_id)
        existing = {
            p.spotify_playlist_id: p
            for p in PlaylistPreference.query.filter_by(
                workspace_id=workspace_id
            ).all()
        }

        count = 0
        for index, playlist_id in enumerate(
            ordered_playlist_ids
        ):
            pref = existing.get(playlist_id)
            if pref:
                pref.sort_order = index
                pref.updated_at = datetime.now(
                    timezone.utc
                )
            else:
                pref = PlaylistPreference(
                    workspace_id=workspace_id,
                    spotify_playlist_id=playlist_id,
                    sort_order=index,
                )
                db.session.add(pref)
            count += 1

        commit_or_stage(
            commit,
            f"save playlist order ({count} items) "
            f"for workspace {workspace_id}",
            PlaylistPreferenceError,
        )
        return count

    @staticmethod
    def toggle_hidden(
        workspace_id: int,
        spotify_playlist_id: str,
        *, commit: bool = True,
    ) -> bool:
        """
        Toggle the is_hidden flag for a playlist.
        Creates a preference record if one doesn't exist.

        Returns:
            The new is_hidden value.
        """
        _lock_preference_write(workspace_id)
        pref = PlaylistPreference.query.filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=spotify_playlist_id,
        ).first()

        if pref:
            pref.is_hidden = not pref.is_hidden
            pref.updated_at = datetime.now(timezone.utc)
        else:
            pref = PlaylistPreference(
                workspace_id=workspace_id,
                spotify_playlist_id=spotify_playlist_id,
                is_hidden=True,
            )
            db.session.add(pref)

        commit_or_stage(
            commit,
            f"toggle hidden for playlist "
            f"{spotify_playlist_id} (workspace {workspace_id})",
            PlaylistPreferenceError,
        )
        return pref.is_hidden

    @staticmethod
    def toggle_pinned(
        workspace_id: int,
        spotify_playlist_id: str,
        *, commit: bool = True,
    ) -> bool:
        """
        Toggle the is_pinned flag for a playlist.
        Creates a preference record if one doesn't exist.

        Returns:
            The new is_pinned value.
        """
        _lock_preference_write(workspace_id)
        pref = PlaylistPreference.query.filter_by(
            workspace_id=workspace_id,
            spotify_playlist_id=spotify_playlist_id,
        ).first()

        if pref:
            pref.is_pinned = not pref.is_pinned
            pref.updated_at = datetime.now(timezone.utc)
        else:
            pref = PlaylistPreference(
                workspace_id=workspace_id,
                spotify_playlist_id=spotify_playlist_id,
                is_pinned=True,
            )
            db.session.add(pref)

        commit_or_stage(
            commit,
            f"toggle pinned for playlist "
            f"{spotify_playlist_id} (workspace {workspace_id})",
            PlaylistPreferenceError,
        )
        return pref.is_pinned

    @staticmethod
    def reset_preferences(workspace_id: int, *, commit: bool = True) -> int:
        """
        Delete all playlist preferences for a workspace.

        Returns:
            Number of records deleted.
        """
        _lock_preference_write(workspace_id)
        count = PlaylistPreference.query.filter_by(
            workspace_id=workspace_id
        ).delete()
        commit_or_stage(
            commit,
            f"reset all playlist preferences "
            f"({count} deleted) for workspace {workspace_id}",
            PlaylistPreferenceError,
        )
        return count

    @staticmethod
    def get_shuffle_methods(workspace_id: int) -> Dict[str, Dict[str, Any]]:
        """
        Get the shuffle method each playlist remembers.

        A retired method and an option that is no longer valid are
        left out. Reading never rewrites what is stored.

        Returns:
            Dict mapping spotify_playlist_id to its method, in
            the shape of the workspace's default.
        """
        methods = {}
        for row in PlaylistShuffleMethod.query.filter_by(workspace_id=workspace_id):
            method = UserSettingsService.valid_shuffle_settings(row.algorithm, row.params)
            if method["algorithm"]:
                methods[row.spotify_playlist_id] = method
        return methods

    @staticmethod
    def save_shuffle_method(
        workspace_id: int, spotify_playlist_id: str, algorithm: str, params: Dict[str, Any]
    ) -> None:
        """Remember the shuffle method and options a playlist starts from."""
        _lock_preference_write(workspace_id)
        db.session.merge(PlaylistShuffleMethod(
            workspace_id=workspace_id, spotify_playlist_id=spotify_playlist_id,
            algorithm=algorithm, params=params,
        ))
        safe_commit(
            f"save the shuffle method of playlist {spotify_playlist_id} (workspace {workspace_id})",
            PlaylistPreferenceError,
        )

    @staticmethod
    def clear_shuffle_method(workspace_id: int, spotify_playlist_id: str) -> None:
        """Forget a playlist's shuffle method, so that it starts from the default again."""
        _lock_preference_write(workspace_id)
        PlaylistShuffleMethod.query.filter_by(
            workspace_id=workspace_id, spotify_playlist_id=spotify_playlist_id
        ).delete()
        safe_commit(
            f"clear the shuffle method of playlist {spotify_playlist_id} (workspace {workspace_id})",
            PlaylistPreferenceError,
        )

    @staticmethod
    def apply_preferences(playlists, preferences):
        """
        Apply user preferences to sort and filter a
        playlist list.

        Ordering logic:
        1. Favorited (pinned) playlists sorted by sort_order
        2. Regular playlists sorted by sort_order
        3. Unknown playlists last, in original order
        4. Hidden playlists separated into their own list

        Returns:
            Tuple of (favorites, regular, hidden).
        """
        if not preferences:
            return [], list(playlists), []

        known = []
        unknown = []
        for pl in playlists:
            pl_id = (
                pl.get("id")
                if hasattr(pl, "get")
                else getattr(pl, "id", "")
            )
            pref = preferences.get(pl_id)
            if pref:
                known.append((pl, pref))
            else:
                unknown.append(pl)

        favorites = [
            (p, pref)
            for p, pref in known
            if pref.is_pinned and not pref.is_hidden
        ]
        regular = [
            (p, pref)
            for p, pref in known
            if not pref.is_pinned and not pref.is_hidden
        ]
        hidden = [
            p for p, pref in known if pref.is_hidden
        ]

        favorites.sort(
            key=lambda pair: pair[1].sort_order
        )
        regular.sort(
            key=lambda pair: pair[1].sort_order
        )

        return (
            [p for p, _ in favorites],
            [p for p, _ in regular] + unknown,
            hidden,
        )
