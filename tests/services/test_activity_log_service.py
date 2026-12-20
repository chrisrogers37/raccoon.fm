"""
Tests for ActivityLogService.

Tests cover log creation, the recent-activity query, error
handling, and the non-blocking guarantee.
"""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from raccoon.enums import ActivityType
from raccoon.models.db import ActivityLog, Workspace, db
from raccoon.services.activity_log_service import (
    ActivityLogService,
)
from tests.workspaces import new_workspace


@pytest.fixture
def app_ctx(db_app):
    """Provide app context with a test user."""
    with db_app.app_context():
        workspace = new_workspace(
            spotify_id="activity_test_user",
            display_name="Activity Test User",
        )
        db.session.add(workspace)
        db.session.commit()
        yield workspace


class TestActivityLogServiceLog:
    """Tests for the log() method."""

    def test_log_basic_activity(self, app_ctx):
        """Should create an activity log entry."""
        workspace = app_ctx
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Shuffled 'My Playlist'",
        )

        assert result is not None
        assert result.activity_type == "shuffle"
        assert (
            result.description == "Shuffled 'My Playlist'"
        )
        assert result.workspace_id == workspace.id

    def test_log_with_playlist_context(self, app_ctx):
        """Should store playlist ID and name."""
        workspace = app_ctx
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=(
                ActivityType.WORKSHOP_COMMIT
            ),
            description="Committed changes",
            playlist_id="pl_123",
            playlist_name="My Playlist",
        )

        assert result.playlist_id == "pl_123"
        assert result.playlist_name == "My Playlist"

    def test_log_with_metadata(self, app_ctx):
        """Should store JSON metadata."""
        workspace = app_ctx
        meta = {
            "algorithm": "basic",
            "track_count": 42,
        }
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Shuffled",
            metadata=meta,
        )

        assert result.metadata_json == meta

    def test_log_truncates_long_description(
        self, app_ctx
    ):
        """Should truncate descriptions over 500 chars."""
        workspace = app_ctx
        long_desc = "x" * 600
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description=long_desc,
        )

        assert len(result.description) == 500

    def test_log_returns_none_on_db_error(self, app_ctx):
        """Should return None (not raise) on DB error."""
        with patch.object(
            db.session,
            "commit",
            side_effect=Exception("DB error"),
        ):
            result = ActivityLogService.log(
                workspace_id=app_ctx.id,
                activity_type=ActivityType.SHUFFLE,
                description="Should not crash",
            )
            assert result is None

    def test_a_staged_log_joins_the_callers_transaction(self, app_ctx):
        """commit=False adds and flushes the row; the caller commits or rolls back."""
        with patch.object(db.session, "commit") as commit:
            result = ActivityLogService.log(
                workspace_id=app_ctx.id,
                activity_type=ActivityType.PLAYLIST_SETUP_SAVE,
                description="x" * 600,
                metadata={"changes": []},
                commit=False,
            )
        commit.assert_not_called()
        assert result.id is not None and len(result.description) == 500
        assert ActivityLog.query.one().metadata_json == {"changes": []}
        db.session.rollback()
        assert ActivityLog.query.count() == 0

    def test_a_staged_log_lets_its_error_propagate(self, app_ctx):
        """Unlike a committed log, a staged one is part of its caller's transaction."""
        with patch.object(db.session, "flush", side_effect=RuntimeError("DB error")), \
                pytest.raises(RuntimeError, match="DB error"):
            ActivityLogService.log(
                workspace_id=app_ctx.id,
                activity_type=ActivityType.SHUFFLE,
                description="Staged",
                commit=False,
            )

    def test_log_sets_created_at(self, app_ctx):
        """Should auto-set created_at to UTC now."""
        workspace = app_ctx
        before = datetime.now(timezone.utc)
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.LOGIN,
            description="Logged in",
        )
        after = datetime.now(timezone.utc)

        assert result is not None
        assert result.created_at >= before
        assert result.created_at <= after

    def test_log_all_activity_types(self, app_ctx):
        """Should accept every ActivityType value."""
        workspace = app_ctx
        for at in ActivityType:
            result = ActivityLogService.log(
                workspace_id=workspace.id,
                activity_type=at,
                description=f"Testing {at.value}",
            )
            assert result is not None

    def test_log_nullable_fields(self, app_ctx):
        """Should allow None for optional fields."""
        workspace = app_ctx
        result = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.LOGOUT,
            description="Logged out",
            playlist_id=None,
            playlist_name=None,
            metadata=None,
        )

        assert result is not None
        assert result.playlist_id is None
        assert result.playlist_name is None
        assert result.metadata_json is None


class TestActivityLogServiceGetRecent:
    """Tests for the get_recent() method."""

    def test_get_recent_empty(self, app_ctx):
        """Should return empty list when no activities."""
        result = ActivityLogService.get_recent(
            app_ctx.id
        )
        assert result == []

    def test_get_recent_returns_ordered(self, app_ctx):
        """Should return most recent first."""
        workspace = app_ctx
        for i in range(5):
            ActivityLogService.log(
                workspace_id=workspace.id,
                activity_type=ActivityType.SHUFFLE,
                description=f"Shuffle {i}",
            )

        results = ActivityLogService.get_recent(workspace.id)
        assert len(results) == 5
        assert results[0].description == "Shuffle 4"

    def test_get_recent_respects_limit(self, app_ctx):
        """Should return at most 'limit' entries."""
        workspace = app_ctx
        for i in range(10):
            ActivityLogService.log(
                workspace_id=workspace.id,
                activity_type=ActivityType.SHUFFLE,
                description=f"Shuffle {i}",
            )

        results = ActivityLogService.get_recent(
            workspace.id, limit=3
        )
        assert len(results) == 3

    def test_get_recent_filters_by_type(self, app_ctx):
        """Should filter by activity_type."""
        workspace = app_ctx
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="A shuffle",
        )
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.LOGIN,
            description="A login",
        )
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Another shuffle",
        )

        results = ActivityLogService.get_recent(
            workspace.id,
            activity_type=ActivityType.SHUFFLE,
        )
        assert len(results) == 2
        assert all(
            r.activity_type == "shuffle"
            for r in results
        )

    def test_get_recent_isolates_users(self, app_ctx):
        """Should only return activities for user."""
        user1 = app_ctx
        user2 = new_workspace(
            spotify_id="other_activity_user",
            display_name="Other",
        )
        db.session.add(user2)
        db.session.commit()

        ActivityLogService.log(
            workspace_id=user1.id,
            activity_type=ActivityType.SHUFFLE,
            description="User 1 shuffle",
        )
        ActivityLogService.log(
            workspace_id=user2.id,
            activity_type=ActivityType.SHUFFLE,
            description="User 2 shuffle",
        )

        results = ActivityLogService.get_recent(
            user1.id
        )
        assert len(results) == 1
        assert (
            results[0].description == "User 1 shuffle"
        )

    def test_get_recent_nonexistent_user(self, app_ctx):
        """Should return empty for unknown user."""
        results = ActivityLogService.get_recent(99999)
        assert results == []


class TestActivityLogModel:
    """Tests for the ActivityLog model itself."""

    def test_to_dict(self, app_ctx):
        """Should serialize to dict correctly."""
        workspace = app_ctx
        activity = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Test shuffle",
            playlist_id="pl_1",
            playlist_name="Test Playlist",
            metadata={"key": "value"},
        )

        d = activity.to_dict()
        assert d["activity_type"] == "shuffle"
        assert d["description"] == "Test shuffle"
        assert d["playlist_id"] == "pl_1"
        assert d["playlist_name"] == "Test Playlist"
        assert d["metadata"] == {"key": "value"}
        assert "created_at" in d
        assert "id" in d

    def test_repr(self, app_ctx):
        """Should have a useful repr."""
        workspace = app_ctx
        activity = ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Test",
        )

        r = repr(activity)
        assert "ActivityLog" in r
        assert "shuffle" in r

    def test_user_relationship(self, app_ctx):
        """Should be accessible via user.activities."""
        workspace = app_ctx
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Test",
        )

        refreshed = db.session.get(Workspace, workspace.id)
        assert refreshed.activities.count() == 1

    def test_cascade_delete(self, app_ctx):
        """Activities deleted when user is deleted."""
        workspace = app_ctx
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Test",
        )
        assert (
            ActivityLog.query.filter_by(
                workspace_id=workspace.id
            ).count()
            == 1
        )

        db.session.delete(workspace)
        db.session.commit()

        assert (
            ActivityLog.query.filter_by(
                workspace_id=workspace.id
            ).count()
            == 0
        )
