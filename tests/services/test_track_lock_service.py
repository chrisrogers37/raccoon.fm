"""
Tests for TrackLockService.

Covers toggle_lock, unlock, bulk_unlock,
get_locks_for_playlist, get_locked_positions,
get_locked_uris, update_positions_after_reorder,
and safe_reconcile_positions.
"""

from datetime import datetime, timedelta, timezone

import pytest

from raccoon.enums import LockTier
from raccoon.models.db import TrackLock, db
from raccoon.services.track_lock_service import (
    TrackLockService,
)
from tests.workspaces import new_workspace


@pytest.fixture
def workspace(app_ctx):
    """Create a test user."""
    workspace = new_workspace(
        spotify_id="lock_svc_user",
        display_name="Lock User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


@pytest.fixture
def other_user(app_ctx):
    """Create another test user."""
    workspace = new_workspace(
        spotify_id="other_lock_user",
        display_name="Other User",
    )
    db.session.add(workspace)
    db.session.commit()
    return workspace


PLAYLIST_ID = "playlist_abc"
TRACK_A = "spotify:track:trackA"
TRACK_B = "spotify:track:trackB"
TRACK_C = "spotify:track:trackC"


def add_lock(workspace, track_uri, position, tier):
    """Arrange a lock row directly; a standard lock expires on schedule."""
    expires_at = None
    if tier == LockTier.STANDARD:
        expires_at = datetime.now(timezone.utc) + timedelta(
            days=TrackLock.STANDARD_EXPIRY_DAYS
        )
    db.session.add(
        TrackLock(
            workspace_id=workspace.id,
            spotify_playlist_id=PLAYLIST_ID,
            track_uri=track_uri,
            position=position,
            lock_tier=tier,
            expires_at=expires_at,
        )
    )
    db.session.commit()


class TestToggleLock:
    """Tests for toggle_lock (cycle: unlocked -> standard -> super -> unlocked)."""

    def test_first_toggle_creates_standard_lock(
        self, app_ctx, workspace
    ):
        result = TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        assert result is not None
        assert result["lock_tier"] == LockTier.STANDARD
        assert result["position"] == 0
        assert result["expires_at"] is not None

    def test_second_toggle_upgrades_to_super(
        self, app_ctx, workspace
    ):
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        result = TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        assert result is not None
        assert result["lock_tier"] == LockTier.SUPER
        assert result["expires_at"] is None

    def test_third_toggle_unlocks(
        self, app_ctx, workspace
    ):
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        result = TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        assert result is None

        assert TrackLockService.get_locked_uris(
            workspace.id, PLAYLIST_ID
        ) == set()

    def test_toggle_expired_lock_creates_new_standard(
        self, app_ctx, workspace
    ):
        """Toggling an expired lock should start fresh."""
        lock = TrackLock(
            workspace_id=workspace.id,
            spotify_playlist_id=PLAYLIST_ID,
            track_uri=TRACK_A,
            position=0,
            lock_tier=LockTier.STANDARD,
            expires_at=datetime.now(timezone.utc)
            - timedelta(days=1),
        )
        db.session.add(lock)
        db.session.commit()

        result = TrackLockService.toggle_lock(
            workspace.id, PLAYLIST_ID, TRACK_A, 0
        )
        assert result is not None
        assert result["lock_tier"] == LockTier.STANDARD


class TestUnlock:
    """Tests for unlock and bulk_unlock."""

    def test_unlock_existing(self, app_ctx, workspace):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        removed = TrackLockService.unlock(
            workspace.id, PLAYLIST_ID, TRACK_A
        )
        assert removed is True
        assert TrackLockService.get_locked_uris(
            workspace.id, PLAYLIST_ID
        ) == set()

    def test_unlock_nonexistent_returns_false(
        self, app_ctx, workspace
    ):
        removed = TrackLockService.unlock(
            workspace.id, PLAYLIST_ID, TRACK_A
        )
        assert removed is False

    def test_bulk_unlock_all(self, app_ctx, workspace):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)
        count = TrackLockService.bulk_unlock(
            workspace.id, PLAYLIST_ID
        )
        assert count == 2

    def test_bulk_unlock_specific(self, app_ctx, workspace):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)
        count = TrackLockService.bulk_unlock(
            workspace.id, PLAYLIST_ID, [TRACK_A]
        )
        assert count == 1
        assert TrackLockService.get_locked_uris(
            workspace.id, PLAYLIST_ID
        ) == {TRACK_B}


class TestGetLocks:
    """Tests for query methods."""

    def test_get_locks_excludes_expired(
        self, app_ctx, workspace
    ):
        add_lock(workspace, TRACK_A, 0, LockTier.SUPER)
        # Create an expired lock directly
        expired_lock = TrackLock(
            workspace_id=workspace.id,
            spotify_playlist_id=PLAYLIST_ID,
            track_uri=TRACK_B,
            position=1,
            lock_tier=LockTier.STANDARD,
            expires_at=datetime.now(timezone.utc)
            - timedelta(days=1),
        )
        db.session.add(expired_lock)
        db.session.commit()

        locks = TrackLockService.get_locks_for_playlist(
            workspace.id, PLAYLIST_ID
        )
        assert len(locks) == 1
        assert locks[0].track_uri == TRACK_A

    def test_get_locked_positions(
        self, app_ctx, workspace
    ):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 3, LockTier.SUPER)
        positions = TrackLockService.get_locked_positions(
            workspace.id, PLAYLIST_ID
        )
        assert positions == {0: TRACK_A, 3: TRACK_B}

    def test_get_locked_uris(self, app_ctx, workspace):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)
        uris = TrackLockService.get_locked_uris(
            workspace.id, PLAYLIST_ID
        )
        assert uris == {TRACK_A, TRACK_B}

    def test_locks_isolated_between_users(
        self, app_ctx, workspace, other_user
    ):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        assert TrackLockService.get_locked_uris(
            other_user.id, PLAYLIST_ID
        ) == set()


class TestUpdatePositions:
    """Tests for update_positions_after_reorder."""

    def test_updates_positions(self, app_ctx, workspace):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)

        # Reverse order
        new_order = [TRACK_B, TRACK_A]
        updated = (
            TrackLockService.update_positions_after_reorder(
                workspace.id, PLAYLIST_ID, new_order
            )
        )
        assert updated == 2

        positions = TrackLockService.get_locked_positions(
            workspace.id, PLAYLIST_ID
        )
        assert positions == {0: TRACK_B, 1: TRACK_A}

    @pytest.mark.parametrize(("saved_position", "expected_position"), [(0, 0), (2, 2), (1, None), (4, None)])
    def test_reconciles_duplicate_uris_from_the_existing_position(self, app_ctx, workspace, saved_position,
                                                                   expected_position):
        add_lock(workspace, TRACK_A, saved_position, LockTier.STANDARD)

        updated = TrackLockService.update_positions_after_reorder(
            workspace.id, PLAYLIST_ID, [TRACK_A, TRACK_B, TRACK_A],
        )

        expected = {} if expected_position is None else {expected_position: TRACK_A}
        assert updated == len(expected)
        assert TrackLockService.get_locked_positions(workspace.id, PLAYLIST_ID) == expected

    def test_deletes_orphaned_locks(
        self, app_ctx, workspace
    ):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)

        # Track B removed from playlist
        new_order = [TRACK_A]
        TrackLockService.update_positions_after_reorder(
            workspace.id, PLAYLIST_ID, new_order
        )

        assert TrackLockService.get_locked_uris(
            workspace.id, PLAYLIST_ID
        ) == {TRACK_A}

    def test_no_locks_returns_zero(
        self, app_ctx, workspace
    ):
        updated = (
            TrackLockService.update_positions_after_reorder(
                workspace.id, PLAYLIST_ID,
                [TRACK_A, TRACK_B],
            )
        )
        assert updated == 0


class TestSafeReconcilePositions:
    """The bookkeeping wrapper a verified save calls reconciles like the plain call."""

    def test_reconciles_positions_like_update_positions_after_reorder(
        self, app_ctx, workspace
    ):
        add_lock(workspace, TRACK_A, 0, LockTier.STANDARD)
        add_lock(workspace, TRACK_B, 1, LockTier.SUPER)

        TrackLockService.safe_reconcile_positions(
            workspace.id, PLAYLIST_ID, [TRACK_B, TRACK_A]
        )

        positions = TrackLockService.get_locked_positions(
            workspace.id, PLAYLIST_ID
        )
        assert positions == {0: TRACK_B, 1: TRACK_A}
