"""
Tests for DashboardService data aggregation.

These tests require a Flask app context with SQLAlchemy configured.
"""

from datetime import datetime, timedelta, timezone

import pytest

from raccoon.services.dashboard_service import (
    DashboardError,  # noqa: F401
    DashboardService,
)
from tests.workspaces import new_workspace


@pytest.fixture
def workspace(app_context):
    """Create a test user in the database."""
    from raccoon.models.db import (
        ActivityLog,
        JobExecution,
        Schedule,
        SpotifyConnection,
        User,
        Workspace,
        db,
    )

    # Clean up
    ActivityLog.query.delete()
    JobExecution.query.delete()
    Schedule.query.delete()
    SpotifyConnection.query.delete()
    Workspace.query.delete()
    User.query.delete()
    db.session.commit()

    workspace = new_workspace(
        spotify_id="dashboard_test_user",
        display_name="Dashboard Tester",
    )
    db.session.add(workspace)
    db.session.commit()
    yield workspace
    # Cleanup
    ActivityLog.query.delete()
    JobExecution.query.delete()
    Schedule.query.delete()
    SpotifyConnection.query.delete()
    Workspace.query.delete()
    User.query.delete()
    db.session.commit()


@pytest.fixture
def sample_schedule(workspace, app_context):
    """Create a sample schedule for the test user."""
    from raccoon.services.scheduler_service import (
        SchedulerService,
    )

    return SchedulerService.create_schedule(
        workspace_id=workspace.id,
        job_type="shuffle",
        target_playlist_id="pl_dash_test",
        target_playlist_name="Dashboard Test Playlist",
        schedule_type="interval",
        schedule_value="daily",
        algorithm_name="BasicShuffle",
    )


@pytest.fixture
def sample_activities(workspace, app_context):
    """Create sample activity log entries."""
    from raccoon.enums import ActivityType
    from raccoon.services.activity_log_service import (
        ActivityLogService,
    )

    activities = []
    activities.append(
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Shuffled 'My Playlist'",
            playlist_id="pl_1",
            playlist_name="My Playlist",
        )
    )
    activities.append(
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SHUFFLE,
            description="Shuffled 'Another Playlist'",
            playlist_id="pl_2",
            playlist_name="Another Playlist",
        )
    )
    activities.append(
        ActivityLogService.log(
            workspace_id=workspace.id,
            activity_type=ActivityType.SCHEDULE_CREATE,
            description="Created schedule for 'Test'",
        )
    )
    return activities


class TestQuickStats:
    """Tests for quick stats calculation."""

    def test_empty_stats_for_new_user(
        self, workspace, app_context
    ):
        """Should return zeroed stats with no activity."""
        stats = DashboardService.get_quick_stats(
            workspace.id
        )
        assert stats["total_shuffles"] == 0
        assert stats["total_scheduled_runs"] == 0
        assert stats["total_snapshots"] == 0
        assert stats["active_schedule_count"] == 0

    def test_active_schedule_count(
        self, workspace, sample_schedule, app_context
    ):
        """Should count active schedules."""
        stats = DashboardService.get_quick_stats(
            workspace.id
        )
        assert stats["active_schedule_count"] == 1

    def test_shuffle_count(
        self,
        workspace,
        sample_activities,
        app_context,
    ):
        """Should count shuffle activities."""
        stats = DashboardService.get_quick_stats(
            workspace.id
        )
        assert stats["total_shuffles"] == 2


class TestActivitySince:
    """Tests for "N things happened since your last visit"."""

    def test_counts_only_what_came_after_the_timestamp(self, workspace, sample_activities, app_context):
        now = datetime.now(timezone.utc)
        assert DashboardService.count_activity_since(workspace.id, now - timedelta(hours=1)) == 3
        assert DashboardService.count_activity_since(workspace.id, now + timedelta(hours=1)) == 0

    def test_stops_at_the_limit(self, workspace, sample_activities, app_context):
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        assert DashboardService.count_activity_since(workspace.id, since, limit=2) == 2

    def test_leaves_out_the_users_own_log_ins_and_outs(self, workspace, sample_activities, app_context):
        """Logging in and out are recorded as activity, but they are no news to the user."""
        from raccoon.enums import ActivityType
        from raccoon.services.activity_log_service import ActivityLogService

        for kind in (ActivityType.LOGIN, ActivityType.LOGOUT):
            ActivityLogService.log(workspace_id=workspace.id, activity_type=kind, description=kind)
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        assert DashboardService.count_activity_since(workspace.id, since) == 3


class TestRecentExecutions:
    """Tests for recent job execution retrieval."""

    def test_empty_when_no_executions(
        self, workspace, app_context
    ):
        """Should return empty list with no executions."""
        result = (
            DashboardService.get_recent_executions(
                workspace.id
            )
        )
        assert result == []

    def test_returns_executions_with_schedule_name(
        self, workspace, sample_schedule, app_context
    ):
        """Should include schedule_name in execution dicts."""
        from raccoon.models.db import JobExecution, db

        execution = JobExecution(
            workspace_id=sample_schedule.workspace_id,
            schedule_id=sample_schedule.id,
            status="success",
            tracks_added=5,
            tracks_total=50,
        )
        db.session.add(execution)
        db.session.commit()

        result = (
            DashboardService.get_recent_executions(
                workspace.id
            )
        )
        assert len(result) == 1
        assert result[0]["schedule_name"] == (
            "Dashboard Test Playlist"
        )
        assert result[0]["job_type"] == "shuffle"

    def test_respects_limit(
        self, workspace, sample_schedule, app_context
    ):
        """Should respect the limit parameter."""
        from raccoon.models.db import JobExecution, db

        for i in range(5):
            execution = JobExecution(
                workspace_id=sample_schedule.workspace_id,
                schedule_id=sample_schedule.id,
                status="success",
                tracks_added=i,
                tracks_total=50,
            )
            db.session.add(execution)
        db.session.commit()

        result = (
            DashboardService.get_recent_executions(
                workspace.id, limit=2
            )
        )
        assert len(result) == 2
