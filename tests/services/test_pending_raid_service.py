"""
Tests for PendingRaidService.

Tests cover listing pending raid tracks and promoting them
when a finalize is verified.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from raccoon.enums import PendingRaidStatus
from raccoon.models.db import PendingRaidTrack, RaidPlaylistLink, Schedule, UpstreamSource, db
from raccoon.services.operations.executors.collect_storage import stage_pending
from raccoon.services.pending_raid_service import (
    PendingRaidService,
)
from tests.workspaces import saved_workspace


@pytest.fixture
def workspace(db_app):
    """Provide a test user."""
    with db_app.app_context():
        result = saved_workspace("user123", "Test User")
        yield result


@pytest.fixture
def sample_tracks():
    """Sample track dicts for staging."""
    return [
        {
            "uri": "spotify:track:t1",
            "name": "Track One",
            "artists": ["Artist A"],
            "album_name": "Album 1",
            "album_image_url": "https://img/1.jpg",
            "duration_ms": 200000,
        },
        {
            "uri": "spotify:track:t2",
            "name": "Track Two",
            "artists": ["Artist B", "Artist C"],
            "album_name": "Album 2",
            "album_image_url": "https://img/2.jpg",
            "duration_ms": 180000,
        },
        {
            "uri": "spotify:track:t3",
            "name": "Track Three",
            "artists": ["Artist A"],
            "album_name": "Album 3",
        },
    ]


def stage(workspace, target_playlist_id, tracks):
    """Stage ``tracks`` as the Collect executor does, and commit them."""
    stage_pending(db.session, workspace.id, target_playlist_id, tracks)
    db.session.commit()


# =============================================================
# List Pending
# =============================================================


class TestList:
    """Tests for PendingRaidService.list_pending."""

    def test_list_pending(self, workspace, sample_tracks):
        stage(workspace, "pl1", sample_tracks)
        pending = PendingRaidService.list_pending(
            workspace.id, "pl1"
        )
        assert len(pending) == 3

    def test_list_excludes_promoted(
        self, workspace, sample_tracks
    ):
        stage(workspace, "pl1", sample_tracks)
        # Promote one
        track = PendingRaidTrack.query.first()
        PendingRaidService.complete_finalize([track])
        pending = PendingRaidService.list_pending(
            workspace.id, "pl1"
        )
        assert len(pending) == 2


# =============================================================
# Complete Finalize
# =============================================================


class TestCompleteFinalize:
    """Tests for PendingRaidService.complete_finalize."""

    def test_complete_finalize_promotes_pending_tracks(
        self, workspace, sample_tracks
    ):
        stage(workspace, "pl1", sample_tracks)
        PendingRaidService.complete_finalize(
            PendingRaidTrack.query.all()
        )
        tracks = PendingRaidTrack.query.all()
        assert len(tracks) == 3
        for t in tracks:
            assert t.status == PendingRaidStatus.PROMOTED
            assert t.resolved_at is not None

    def test_a_retried_finalize_leaves_already_promoted_tracks_untouched(
        self, workspace, sample_tracks
    ):
        stage(workspace, "pl1", sample_tracks)
        first, *rest = PendingRaidTrack.query.order_by(PendingRaidTrack.id).all()
        PendingRaidService.complete_finalize([first])
        earlier = datetime(2026, 1, 1, tzinfo=timezone.utc)
        first.resolved_at = earlier
        db.session.commit()

        PendingRaidService.complete_finalize(PendingRaidTrack.query.all())

        assert db.session.get(PendingRaidTrack, first.id).resolved_at == earlier
        for t in rest:
            assert db.session.get(PendingRaidTrack, t.id).status == PendingRaidStatus.PROMOTED


def test_inbox_previews_keep_recorded_sources_and_workspace_target_identity(workspace):
    other_id = saved_workspace("other").id
    owner_id = workspace.id
    now = datetime(2026, 1, 3, tzinfo=timezone.utc)
    older = now - timedelta(days=1)

    def track(target, uri, created_at=now, **fields):
        return PendingRaidTrack(workspace_id=owner_id, target_playlist_id=target, track_uri=uri,
                                track_name=uri, created_at=created_at, **fields)

    shared = track("a", "shared", source_name="Recorded", source_playlist_id="s1", track_artists="Artist")
    second = track("a", "second", source_name=" ", track_artists="")
    first = track("a", "first", older)
    omitted = track("a", "oldest", older - timedelta(days=1))
    other_target = track("b", "shared")
    db.session.add_all([
        shared, second, first, omitted, other_target,
        track("a", "dismissed", status=PendingRaidStatus.DISMISSED),
        track("resolved-target", "promoted", status=PendingRaidStatus.PROMOTED),
        PendingRaidTrack(workspace_id=other_id, target_playlist_id="a", track_uri="shared", track_name="Private"),
        RaidPlaylistLink(workspace_id=other_id, target_playlist_id="b",
                         target_playlist_name="Other workspace", raid_playlist_id="foreign-stage"),
        RaidPlaylistLink(workspace_id=owner_id, target_playlist_id="a",
                         target_playlist_name="Captured", raid_playlist_id="stage"),
        Schedule(workspace_id=owner_id, target_playlist_id="a", target_playlist_name="Schedule name", job_type="raid"),
        UpstreamSource(workspace_id=owner_id, target_playlist_id="a", source_playlist_id="s1", source_name="Renamed"),
        UpstreamSource(workspace_id=owner_id, target_playlist_id="a", source_playlist_id="s2", source_name="Another"),
    ])
    db.session.commit()

    page = PendingRaidService.inbox_summary(owner_id)
    assert page["next_cursor"] is None
    a, b = page["destinations"]
    assert (a["target_playlist_id"], a["target_playlist_name"], a["pending_count"]) == ("a", "Captured", 4)
    assert [t["id"] for t in a["tracks"]] == [second.id, shared.id, first.id]
    assert [t.id for t in PendingRaidService.list_pending(owner_id, "a")[:3]] == [t["id"] for t in a["tracks"]]
    assert a["tracks"][0]["source_name"] is a["tracks"][0]["track_artists"] is None
    assert a["tracks"][1] == {
        "id": shared.id, "track_name": "shared", "track_artists": "Artist",
        "source_name": "Recorded", "source_playlist_id": "s1", "created_at": now.isoformat(),
    }
    assert (b["target_playlist_id"], b["target_playlist_name"], b["pending_count"]) == ("b", "b", 1)
    assert [t["id"] for t in b["tracks"]] == [other_target.id]

    PendingRaidService.complete_finalize(PendingRaidService.list_pending(owner_id, "a"))
    assert PendingRaidService.inbox_summary(owner_id)["destinations"] == [b]
    PendingRaidService.complete_finalize([other_target])
    assert PendingRaidService.inbox_summary(owner_id) == {"destinations": [], "next_cursor": None}


@pytest.fixture
def scaled_inbox(workspace):
    """A large first target, 20 more targets, and another owner's overlapping backlog."""
    owner_id = workspace.id
    other_id = saved_workspace("other").id
    rows = []
    for workspace_id, target_count in ((owner_id, 21), (other_id, 25)):
        for target in range(target_count):
            for item in range(1000 if target == 0 else 4):
                rows.append({
                    "workspace_id": workspace_id, "target_playlist_id": f"p{target:02}",
                    "track_uri": f"spotify:track:{item}", "track_name": f"Track {item}",
                })
    db.session.execute(PendingRaidTrack.__table__.insert(), rows)
    db.session.commit()
    return owner_id


@pytest.mark.parametrize("after,target_count,count_first", [(None, 20, 1000), ("p19", 1, 4)])
def test_summary_uses_one_statement_and_bounds_returned_rows(scaled_inbox, after, target_count, count_first):
    executed = []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        executed.append((statement, parameters))

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        page = PendingRaidService.inbox_summary(scaled_inbox, after)
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)

    assert len(executed) == 1
    # Count actual result rows from the captured query, independently of the serializer.
    assert len(db.session.connection().exec_driver_sql(*executed[0]).all()) == target_count * 3
    destinations = page["destinations"]
    assert len(destinations) == target_count
    assert [d["pending_count"] for d in destinations] == [count_first] + [4] * (target_count - 1)
    assert all(len({t["id"] for t in d["tracks"]}) == 3 for d in destinations)
    assert page["next_cursor"] == ("p19" if after is None else None)


def test_keyset_page_survives_resolving_earlier_targets_and_returns_empty_when_drained(scaled_inbox):
    first_page = PendingRaidService.inbox_summary(scaled_inbox)
    assert [d["target_playlist_id"] for d in first_page["destinations"]] == [f"p{i:02}" for i in range(20)]
    cursor = first_page["next_cursor"]
    PendingRaidService.complete_finalize(PendingRaidService.list_pending(scaled_inbox, cursor))
    last = PendingRaidService.inbox_summary(scaled_inbox, cursor)
    assert [d["target_playlist_id"] for d in last["destinations"]] == ["p20"]
    assert last["next_cursor"] is None
    assert PendingRaidService.inbox_summary(scaled_inbox)["next_cursor"] is None  # exactly 20 remain
    PendingRaidService.complete_finalize(PendingRaidService.list_pending(scaled_inbox, "p20"))
    assert PendingRaidService.inbox_summary(scaled_inbox, cursor) == {"destinations": [], "next_cursor": None}
    assert len(PendingRaidService.inbox_summary(scaled_inbox)["destinations"]) == 19
