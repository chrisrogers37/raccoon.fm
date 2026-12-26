"""
Tests for RaidSyncService.

Tests cover watch/unwatch operations, raid status retrieval,
schedule management, and the _find_raid_schedule helper.
"""

from unittest.mock import patch

import pytest

from raccoon.enums import JobType
from raccoon.models.db import Schedule, UpstreamSource, db
from raccoon.schemas.playlist_setup_requests import DRIP_COUNT_RANGE, RAID_COUNT_RANGE
from raccoon.services.raid_sync_service import (
    RaidSyncError,
    RaidSyncService,
)
from raccoon.services.scheduler_service import (
    SchedulerService,
)
from raccoon.services.upstream_source_service import (
    UpstreamSourceNotFoundError,
    UpstreamSourceService,
)
from tests.playlist_setup_fixtures import TARGET, add_routine, add_source
from tests.workspaces import saved_workspace, workspace_of

# An id no workspace in these tests has.
MISSING_WORKSPACE_ID = 987654


def owner_id(spotify_id="user123"):
    """The id of the workspace a signed-in Spotify account is connected to."""
    return workspace_of(spotify_id).id


@pytest.fixture
def workspace(db_app):
    """Provide a test user."""
    with db_app.app_context():
        result = saved_workspace("user123", "Test User")
        yield result


# =============================================================================
# Watch Playlist
# =============================================================================


class TestWatchPlaylist:
    """Tests for RaidSyncService.watch_playlist."""

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_creates_source_and_schedule(
        self, mock_add_job, workspace
    ):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
            source_playlist_name="Source One",
        )
        assert result["source"] is not None
        assert result["schedule"] is not None
        assert result["source"]["source_playlist_id"] == "source1"

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_no_schedule(self, mock_add_job, workspace):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
            auto_schedule=False,
        )
        assert result["source"] is not None
        assert result["schedule"] is None

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_second_source_appends(
        self, mock_add_job, workspace
    ):
        RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
        )
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source2",
        )
        schedule = result["schedule"]
        assert "source1" in schedule["source_playlist_ids"]
        assert "source2" in schedule["source_playlist_ids"]

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_same_source_idempotent(
        self, mock_add_job, workspace
    ):
        RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
        )
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
        )
        schedule = result["schedule"]
        ids = schedule["source_playlist_ids"]
        assert ids.count("source1") == 1

    def test_watch_invalid_user_raises(self, db_app):
        with db_app.app_context():
            with pytest.raises(RaidSyncError, match="User not found"):
                RaidSyncService.watch_playlist(
                    workspace_id=MISSING_WORKSPACE_ID,
                    target_playlist_id="t1",
                    target_playlist_name="T",
                    source_playlist_id="s1",
                )

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_custom_schedule_value(
        self, mock_add_job, workspace
    ):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
            schedule_value="weekly",
        )
        assert (
            result["schedule"]["schedule_value"] == "weekly"
        )

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_returns_expected_keys(
        self, mock_add_job, workspace
    ):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="My Playlist",
            source_playlist_id="source1",
        )
        assert "source" in result
        assert "schedule" in result


# =============================================================================
# Unwatch Playlist
# =============================================================================


class TestUnwatchPlaylist:
    """Tests for RaidSyncService.unwatch_playlist."""

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_unwatch_removes_source(
        self, mock_add_job, workspace
    ):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="T",
            source_playlist_id="source1",
        )
        source_id = result["source"]["id"]

        RaidSyncService.unwatch_playlist(
            workspace_id=owner_id(),
            source_id=source_id,
            target_playlist_id="target1",
        )

        sources = UpstreamSourceService.list_sources(
            owner_id(), "target1"
        )
        assert len(sources) == 0

    @patch("raccoon.scheduler.add_job_for_schedule")
    @patch("raccoon.scheduler.remove_job_for_schedule")
    def test_unwatch_last_source_deletes_schedule(
        self, mock_remove, mock_add, workspace
    ):
        result = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="T",
            source_playlist_id="source1",
        )
        source_id = result["source"]["id"]

        RaidSyncService.unwatch_playlist(
            workspace_id=owner_id(),
            source_id=source_id,
            target_playlist_id="target1",
        )

        schedule = RaidSyncService._find_raid_schedule(
            workspace.id, "target1"
        )
        assert schedule is None

    def test_unwatch_nonexistent_raises(self, workspace):
        with pytest.raises(UpstreamSourceNotFoundError):
            RaidSyncService.unwatch_playlist(
                workspace_id=owner_id(),
                source_id=9999,
                target_playlist_id="target1",
            )

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_unwatch_updates_remaining(
        self, mock_add_job, workspace
    ):
        r1 = RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="T",
            source_playlist_id="source1",
        )
        RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="T",
            source_playlist_id="source2",
        )

        RaidSyncService.unwatch_playlist(
            workspace_id=owner_id(),
            source_id=r1["source"]["id"],
            target_playlist_id="target1",
        )

        schedule = RaidSyncService._find_raid_schedule(
            workspace.id, "target1"
        )
        assert schedule is not None
        assert "source2" in schedule.source_playlist_ids
        assert "source1" not in schedule.source_playlist_ids

    @pytest.mark.parametrize(("job_type", "enabled"), [
        (JobType.RAID, True), (JobType.RAID_AND_SHUFFLE, True), (JobType.RAID_AND_DRIP, False),
    ])
    def test_unwatching_one_of_three_sources_leaves_the_routine_as_it_was(self, workspace, job_type, enabled):
        gone = add_source(workspace, "source1")
        add_source(workspace, "source2")
        add_source(workspace, query="new instrumental")
        # A routine saved on its page lists no source of its own, because it reads every saved one.
        before = add_routine(workspace, job_type, [], enabled=enabled, kind="cron", value="0 9 * * *").to_dict()

        RaidSyncService.unwatch_playlist(workspace.id, gone.id, TARGET)

        db.session.expire_all()
        routine = db.session.get(Schedule, before["id"])
        assert routine is not None and routine.to_dict() == before
        assert {source.source_playlist_id for source in UpstreamSource.query} == {"source2", None}

    def test_unwatching_a_listed_source_changes_nothing_but_the_list(self, workspace):
        gone = add_source(workspace, "source1")
        add_source(workspace, "source2")
        before = add_routine(workspace, JobType.RAID, ["source1"], enabled=False).to_dict()

        RaidSyncService.unwatch_playlist(workspace.id, gone.id, TARGET)

        db.session.expire_all()
        after = db.session.get(Schedule, before["id"]).to_dict()
        assert after == {**before, "source_playlist_ids": [], "updated_at": after["updated_at"]}

    @pytest.mark.parametrize(("others", "listed", "goes"), [
        ([], [], True),
        ([], ["source1"], True),
        ([], ["source1", "its-own"], False),
        (["source2"], [], False),
        (["source2"], ["source1"], False),
    ])
    def test_the_status_names_the_routine_exactly_when_unwatching_deletes_it(self, workspace, others, listed, goes):
        source = add_source(workspace, "source1")
        for playlist_id in others:
            add_source(workspace, playlist_id)
        routine_id = add_routine(workspace, JobType.RAID_AND_SHUFFLE, listed).id

        named = RaidSyncService.get_raid_status(workspace.id, TARGET)["last_source_routine"]
        RaidSyncService.unwatch_playlist(workspace.id, source.id, TARGET)

        db.session.expire_all()
        assert named == ({"id": routine_id, "job_type": "raid_and_shuffle", "others": None} if goes else None)
        assert (db.session.get(Schedule, routine_id) is None) is goes

    def test_with_two_collect_routines_the_named_one_is_the_one_that_goes(self, workspace):
        source = add_source(workspace, "source1")
        first = add_routine(workspace, JobType.RAID_AND_SHUFFLE, []).id
        second = add_routine(workspace, JobType.RAID, []).id

        named = RaidSyncService.get_raid_status(workspace.id, TARGET)["last_source_routine"]
        RaidSyncService.unwatch_playlist(workspace.id, source.id, TARGET)

        assert named["id"] == first
        assert [routine.id for routine in Schedule.query] == [second]


# =============================================================================
# Get Raid Status
# =============================================================================


class TestGetRaidStatus:
    """Tests for RaidSyncService.get_raid_status."""

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_status_with_sources_and_schedule(
        self, mock_add_job, workspace
    ):
        RaidSyncService.watch_playlist(
            workspace_id=owner_id(),
            target_playlist_id="target1",
            target_playlist_name="T",
            source_playlist_id="source1",
        )

        status = RaidSyncService.get_raid_status(
            owner_id(), "target1"
        )
        assert status["source_count"] == 1
        assert status["has_schedule"] is True
        assert status["is_schedule_enabled"] is True
        assert len(status["sources"]) == 1

    def test_status_empty(self, workspace):
        status = RaidSyncService.get_raid_status(
            owner_id(), "target1"
        )
        assert status["source_count"] == 0
        assert status["has_schedule"] is False
        assert status["last_source_routine"] is None
        assert status["sources"] == []
        assert status["raid_count_range"] == list(RAID_COUNT_RANGE)
        assert status["drip_count_range"] == list(DRIP_COUNT_RANGE)

    def test_status_unknown_user(self, db_app):
        with db_app.app_context():
            status = RaidSyncService.get_raid_status(
                MISSING_WORKSPACE_ID, "target1"
            )
            assert status["source_count"] == 0
            assert status["has_schedule"] is False
            assert status["last_source_routine"] is None
            assert status["raid_count_range"] == list(RAID_COUNT_RANGE)
            assert status["drip_count_range"] == list(DRIP_COUNT_RANGE)


# =============================================================================
# Watch transactions
# =============================================================================


class TestWatchTransactions:
    """A failed schedule write must not leave a changed source set behind."""

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_create_failure_rolls_back_source(self, _job, workspace):
        with patch.object(SchedulerService, "create_schedule", side_effect=RuntimeError("write failed")):
            with pytest.raises(RuntimeError, match="write failed"):
                RaidSyncService.watch_playlist(
                    owner_id(), "target_atomic", "Target", "source_new",
                )

        sources = UpstreamSource.query.filter_by(workspace_id=workspace.id, target_playlist_id="target_atomic")
        assert sources.count() == 0
        assert Schedule.query.filter_by(workspace_id=workspace.id, target_playlist_id="target_atomic").count() == 0

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_watch_existing_schedule_failure_preserves_source_set(self, _job, workspace):
        first = RaidSyncService.watch_playlist(
            owner_id(), "target_atomic", "Target", "source_old",
        )
        with patch.object(SchedulerService, "update_schedule", side_effect=RuntimeError("write failed")):
            with pytest.raises(RuntimeError, match="write failed"):
                RaidSyncService.watch_playlist(
                    owner_id(), "target_atomic", "Target", "source_new",
                )

        db.session.expire_all()
        sources = UpstreamSource.query.filter_by(workspace_id=workspace.id, target_playlist_id="target_atomic").all()
        assert [source.source_playlist_id for source in sources] == ["source_old"]
        schedule = db.session.get(Schedule, first["schedule"]["id"])
        assert schedule.source_playlist_ids == ["source_old"]

    @patch("raccoon.scheduler.add_job_for_schedule")
    def test_unwatch_schedule_failure_preserves_source(self, _job, workspace):
        RaidSyncService.watch_playlist(owner_id(), "target_atomic", "Target", "source_old")
        second = RaidSyncService.watch_playlist(owner_id(), "target_atomic", "Target", "source_new")
        with patch.object(SchedulerService, "update_schedule", side_effect=RuntimeError("write failed")):
            with pytest.raises(RuntimeError, match="write failed"):
                RaidSyncService.unwatch_playlist(
                    owner_id(), second["source"]["id"], "target_atomic",
                )

        db.session.expire_all()
        sources = UpstreamSource.query.filter_by(workspace_id=workspace.id, target_playlist_id="target_atomic").all()
        assert {source.source_playlist_id for source in sources} == {"source_old", "source_new"}
        schedule = RaidSyncService._find_raid_schedule(workspace.id, "target_atomic")
        assert schedule.source_playlist_ids == ["source_old", "source_new"]


# =============================================================================
# _find_raid_schedule
# =============================================================================


class TestFindRaidSchedule:
    """Tests for RaidSyncService._find_raid_schedule."""

    def test_finds_raid_schedule(self, workspace):
        SchedulerService.create_schedule(
            workspace_id=workspace.id,
            job_type=JobType.RAID,
            target_playlist_id="target1",
            target_playlist_name="T",
            schedule_type="interval",
            schedule_value="daily",
            source_playlist_ids=["s1"],
        )
        result = RaidSyncService._find_raid_schedule(
            workspace.id, "target1"
        )
        assert result is not None
        assert result.job_type == JobType.RAID

    def test_returns_none_when_no_schedule(self, workspace):
        result = RaidSyncService._find_raid_schedule(
            workspace.id, "nonexistent"
        )
        assert result is None
