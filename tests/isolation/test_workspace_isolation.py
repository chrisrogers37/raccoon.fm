"""Two workspaces: each service's reads and writes return or change only its own workspace's rows.

Workspace A reads and writes; workspace B holds the same kind of row on the
same playlist ids, and must see none of A's reads and keep its rows through
A's writes.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from raccoon.enums import PendingRaidStatus
from raccoon.models.db import JobExecution, PendingRaidTrack, PlaylistSnapshot, Schedule, TrackLock, db
from raccoon.services.activity_log_service import ActivityLogService
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.pending_raid_service import PendingRaidSelectionError, PendingRaidService
from raccoon.services.playlist_pair_service import PlaylistPairNotFoundError, PlaylistPairService
from raccoon.services.playlist_preference_service import PlaylistPreferenceService
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotNotFoundError, PlaylistSnapshotService
from raccoon.services.raid_link_service import RaidLinkNotFoundError, RaidLinkService
from raccoon.services.scheduler_service import ScheduleNotFoundError, SchedulerService
from raccoon.services.track_lock_service import TrackLockService
from raccoon.services.upstream_source_service import UpstreamSourceNotFoundError, UpstreamSourceService
from raccoon.services.workshop_session_service import WorkshopSessionNotFoundError, WorkshopSessionService
from tests.workspaces import make_workspace

NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
URIS = ["spotify:track:1", "spotify:track:2"]


@pytest.fixture
def two(app_ctx):
    a, b = make_workspace("alice", "Alice"), make_workspace("bob", "Bob")
    db.session.commit()
    return SimpleNamespace(a=a.id, b=b.id)


def schedule(workspace_id, playlist="p1"):
    row = Schedule(workspace_id=workspace_id, job_type="shuffle", target_playlist_id=playlist,
                   target_playlist_name="Mix", algorithm_name="BasicShuffle")
    db.session.add(row)
    db.session.commit()
    return row.id


class TestSchedules:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        mine, theirs = schedule(two.a), schedule(two.b)

        assert [row.id for row in SchedulerService.get_workspace_schedules(two.a)] == [mine]
        for attempt in (
            lambda: SchedulerService.get_schedule(theirs, two.a),
            lambda: SchedulerService.update_schedule(theirs, two.a, is_enabled=False),
            lambda: SchedulerService.delete_schedule(theirs, two.a),
            lambda: SchedulerService.get_execution_history(theirs, two.a),
        ):
            with pytest.raises(ScheduleNotFoundError):
                attempt()
        db.session.expire_all()
        assert db.session.get(Schedule, theirs).is_enabled is True

    def test_the_latest_executions_are_only_their_own(self, two):
        mine, theirs = schedule(two.a), schedule(two.b)
        db.session.add_all([
            JobExecution(workspace_id=two.a, schedule_id=mine, status="success", started_at=NOW),
            JobExecution(workspace_id=two.b, schedule_id=theirs, status="success", started_at=NOW),
        ])
        db.session.commit()

        assert set(SchedulerService.get_latest_executions(two.a)) == {mine}


class TestSnapshots:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        mine = PlaylistSnapshotService.create_snapshot(two.a, "p1", "Mix", URIS, "manual").id
        theirs = PlaylistSnapshotService.create_snapshot(two.b, "p1", "Mix", URIS, "manual").id

        assert [row.id for row in PlaylistSnapshotService.get_snapshots(two.a, "p1")] == [mine]
        for attempt in (
            lambda: PlaylistSnapshotService.get_snapshot(theirs, two.a),
            lambda: PlaylistSnapshotService.restore_snapshot(theirs, two.a),
            lambda: PlaylistSnapshotService.delete_snapshot(theirs, two.a),
        ):
            with pytest.raises(PlaylistSnapshotNotFoundError):
                attempt()
        assert db.session.get(PlaylistSnapshot, theirs) is not None


class TestPairings:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        PlaylistPairService.create_pair(two.a, "mine", "archive-a")
        PlaylistPairService.create_pair(two.b, "theirs", "archive-b")

        assert [pair.production_playlist_id for pair in PlaylistPairService.get_pairs_for_workspace(two.a)] == ["mine"]
        assert PlaylistPairService.get_pair_for_playlist(two.a, "theirs") is None
        for attempt in (
            lambda: PlaylistPairService.update_pair(two.a, "theirs", auto_archive_on_remove=False),
            lambda: PlaylistPairService.delete_pair(two.a, "theirs"),
        ):
            with pytest.raises(PlaylistPairNotFoundError):
                attempt()
        assert PlaylistPairService.get_pair_for_playlist(two.b, "theirs").auto_archive_on_remove is True


class TestRaids:
    def test_links_are_only_their_own(self, two):
        RaidLinkService.create_link(two.a, "mine", "raid-a")
        RaidLinkService.create_link(two.b, "theirs", "raid-b")

        assert RaidLinkService.get_link_for_playlist(two.a, "theirs") is None
        for attempt in (
            lambda: RaidLinkService.update_link(two.a, "theirs", drip_count=9),
            lambda: RaidLinkService.delete_link(two.a, "theirs"),
        ):
            with pytest.raises(RaidLinkNotFoundError):
                attempt()
        assert RaidLinkService.get_link_for_playlist(two.b, "theirs").drip_count == 3

    def test_sources_are_only_their_own(self, two):
        mine = UpstreamSourceService.add_source(two.a, "target", "source-a", source_type="own").id
        theirs = UpstreamSourceService.add_source(two.b, "target", "source-b", source_type="own").id

        assert [row.id for row in UpstreamSourceService.list_sources(two.a, "target")] == [mine]
        assert [row.id for row in UpstreamSourceService.list_all_sources_for_workspace(two.a)] == [mine]
        for attempt in (
            lambda: UpstreamSourceService.get_source(theirs, two.a),
            lambda: UpstreamSourceService.delete_source(theirs, two.a),
        ):
            with pytest.raises(UpstreamSourceNotFoundError):
                attempt()
        assert UpstreamSourceService.get_source(theirs, two.b).id == theirs


class TestPreferences:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        PlaylistPreferenceService.toggle_pinned(two.a, "p1")
        PlaylistPreferenceService.toggle_hidden(two.b, "p1")

        mine = PlaylistPreferenceService.get_workspace_preferences(two.a)
        assert set(mine) == {"p1"} and mine["p1"].is_pinned and not mine["p1"].is_hidden
        PlaylistPreferenceService.reset_preferences(two.a)
        assert PlaylistPreferenceService.get_workspace_preferences(two.a) == {}
        assert PlaylistPreferenceService.get_workspace_preferences(two.b)["p1"].is_hidden


class TestLocks:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        TrackLockService.toggle_lock(two.a, "p1", URIS[0], 0)
        TrackLockService.toggle_lock(two.b, "p1", URIS[1], 1)

        assert [lock.track_uri for lock in TrackLockService.get_locks_for_playlist(two.a, "p1")] == [URIS[0]]
        assert TrackLockService.get_locked_uris(two.a, "p1") == {URIS[0]}
        TrackLockService.unlock(two.a, "p1", URIS[1])
        TrackLockService.bulk_unlock(two.a, "p1")
        assert [lock.track_uri for lock in TrackLock.query.filter_by(workspace_id=two.b)] == [URIS[1]]


class TestPendingTracks:
    def test_reads_see_only_their_own_workspace(self, two):
        rows = [
            PendingRaidTrack(workspace_id=workspace_id, target_playlist_id="target", track_uri=uri,
                             track_name=uri, status=PendingRaidStatus.PENDING)
            for workspace_id, uri in ((two.a, URIS[0]), (two.b, URIS[1]))
        ]
        db.session.add_all(rows)
        db.session.commit()
        mine, theirs = rows[0].id, rows[1].id

        assert [row.id for row in PendingRaidService.list_pending(two.a, "target")] == [mine]
        assert [row.id for row in PendingRaidService.get_for_finalize(two.a, "target", [mine])] == [mine]
        with pytest.raises(PendingRaidSelectionError):
            PendingRaidService.get_for_finalize(two.a, "target", [mine, theirs])


class TestActivity:
    def test_reads_see_only_their_own_workspace(self, two):
        ActivityLogService.log(two.a, "shuffle", "Mine")
        ActivityLogService.log(two.b, "shuffle", "Theirs")

        assert [row.description for row in ActivityLogService.get_recent(two.a)] == ["Mine"]


class TestWorkshopSessions:
    def test_reads_and_writes_see_only_their_own_workspace(self, two):
        mine = WorkshopSessionService.save_session(two.a, "p1", "Mine", URIS).id
        theirs = WorkshopSessionService.save_session(two.b, "p1", "Theirs", URIS).id

        assert [row.id for row in WorkshopSessionService.list_sessions(two.a, "p1")] == [mine]
        for attempt in (
            lambda: WorkshopSessionService.get_session(theirs, two.a),
            lambda: WorkshopSessionService.update_session(theirs, two.a, list(reversed(URIS))),
            lambda: WorkshopSessionService.delete_session(theirs, two.a),
        ):
            with pytest.raises(WorkshopSessionNotFoundError):
                attempt()
        assert WorkshopSessionService.get_session(theirs, two.b).track_uris == URIS


class TestJobHistory:
    def test_an_operation_is_read_only_by_its_own_workspace(self, two):
        repository = OperationRepository(db.engine)
        mine = repository.enqueue(kind="example", workspace_id=two.a, targets=["p1"], payload={})
        theirs = repository.enqueue(kind="example", workspace_id=two.b, targets=["p2"], payload={})

        assert repository.get_owned(two.a, mine.id)["id"] == mine.id
        assert repository.get_owned(two.a, theirs.id) is None
