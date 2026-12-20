"""Pin identity across verified restoration and incremental playlist writes."""

from datetime import datetime
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from raccoon.models.db import TrackLock, db
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.worker import OperationWorker
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_dismiss_commands import inbox as inbox
from tests.services.operations.test_finalizer_commands import cleanup as cleanup
from tests.services.operations.test_restore_command import restoration as restoration
from tests.services.operations.test_routine_commands import routine as routine
from tests.services.operations.test_unarchive_command import move as move
from tests.workspaces import session_values

OLD = "2026-01-01T00:00:00Z"
NEW = "2026-02-01T00:00:00Z"


def pin(workspace_id, playlist, number, position, date=OLD):
    lock = TrackLock(workspace_id=workspace_id, spotify_playlist_id=playlist, track_uri=uri(number),
                     position=position, occurrence_added_at=datetime.fromisoformat(date))
    db.session.add(lock)
    db.session.commit()
    return lock.id


@pytest.fixture
def dates_after_writes(routine, monkeypatch):  # noqa: F811
    """Serve the supplied timestamps on subsequent Spotify playlist-items reads."""
    dates = {}
    dispatch = routine.world.dispatch

    def send(method, path, body):
        result = dispatch(method, path, body)
        if (method, path) in dates:
            routine.world.playlists[path.split("/")[2]]["track_added_at"] = dates[method, path]
        return result

    monkeypatch.setattr(routine.world, "dispatch", send)
    return dates


def test_restore_rebinds_only_survivors_proven_by_both_observations(restoration, dates_after_writes):  # noqa: F811
    target = restoration.world.playlists["target"]
    target.update(track_uris=[uri(2), uri(1), uri(1)], track_added_at=[OLD] * 3, snapshot_id="reviewed")
    survivor = pin(restoration.workspace.id, "target", 2, 0)
    ambiguous = pin(restoration.workspace.id, "target", 1, 1)
    absent_before = pin(restoration.workspace.id, "target", 3, 2)
    dates_after_writes["PUT", "/playlists/target/items"] = [NEW] * 3

    finished, completed = restoration.run_restore(restoration.enqueue_restore())
    assert finished and completed.state == "succeeded"
    assert target["track_uris"] == [uri(1), uri(2), uri(3)]
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, survivor)
        assert (saved.position, saved.occurrence_added_at) == (1, datetime.fromisoformat(NEW))
        assert storage.get(TrackLock, ambiguous) is None
        assert storage.get(TrackLock, absent_before) is None
    assert completed.journal["result"]["bookkeeping"]["locks"] == {"target": 1}


@pytest.mark.parametrize("anchored", [False, True])
def test_unarchive_keeps_proven_copies_on_append_and_removal(move, dates_after_writes, anchored):  # noqa: F811
    target, archive = move.world.playlists["target"], move.world.playlists["archive"]
    target["track_added_at"] = [OLD] * 3
    archive.update(track_uris=[uri(1), uri(6), uri(6)], track_added_at=[OLD] * 3)
    original = pin(move.workspace.id, "target", 1, 0)
    second = pin(move.workspace.id, "archive", 6, 2)
    if anchored:
        db.session.get(TrackLock, second).occurrence_snapshot_id = archive["snapshot_id"]
        db.session.commit()
    dates_after_writes["POST", "/playlists/target/items"] = [OLD] * 4
    dates_after_writes["DELETE", "/playlists/archive/items"] = [OLD] * 2

    assert move.run_move(move.enqueue_move(values=(1,))).state == "succeeded"
    assert target["track_uris"] == [uri(1), uri(2), uri(3), uri(1)]
    assert archive["track_uris"] == [uri(6), uri(6)]
    with Session(db.engine) as storage:
        for lock_id, position in ((original, 0), (second, 1)):
            saved = storage.get(TrackLock, lock_id)
            if lock_id == second and not anchored:
                assert saved is None
            else:
                assert (saved.position, saved.occurrence_added_at) == (position, datetime.fromisoformat(OLD))


@pytest.mark.parametrize("kind", ["drip", "rotate"])
@pytest.mark.parametrize("anchored", [False, True])
def test_routine_requires_revision_proof_to_keep_a_tied_dated_copy(routine, dates_after_writes, kind, anchored):
    target = routine.world.playlists["target"]
    target.update(track_uris=[uri(1), uri(2), uri(2)], track_added_at=[OLD] * 3)
    second = pin(routine.workspace.id, "target", 2, 2)
    if anchored:
        db.session.get(TrackLock, second).occurrence_snapshot_id = target["snapshot_id"]
        db.session.commit()
    if kind == "drip":
        dates_after_writes["POST", "/playlists/target/items"] = [NEW] * 2 + [OLD] * 3
        expected = [uri(4), uri(4), uri(1), uri(2), uri(2)]
    else:
        dates_after_writes["DELETE", "/playlists/target/items"] = [OLD] * 2
        expected = [uri(2), uri(2)]

    row, _ = routine.enqueue(kind, params={"target_size": 2} if kind == "rotate" else {})
    assert routine.run(row).state == "succeeded"
    assert target["track_uris"] == expected
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, second)
        if anchored:
            assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (
                len(expected) - 1, datetime.fromisoformat(OLD), target["snapshot_id"],
            )
        else:
            assert saved is None


@pytest.mark.parametrize("after_date", [None, OLD, NEW])
def test_drip_checks_the_postwrite_date_of_a_mapped_unique_row_with_no_prewrite_date(
    routine, dates_after_writes, after_date,  # noqa: F811
):
    target = routine.world.playlists["target"]
    target.update(track_uris=[uri(1), uri(2)], track_added_at=[OLD, None])
    original = pin(routine.workspace.id, "target", 2, 1)
    dates_after_writes["POST", "/playlists/target/items"] = [NEW, NEW, OLD, after_date]
    row, _ = routine.enqueue("drip")

    assert routine.run(row).state == "succeeded"
    assert target["track_uris"] == [uri(4), uri(4), uri(1), uri(2)]
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, original)
        if after_date == NEW:
            assert saved is None
        else:
            assert (saved.position, saved.occurrence_added_at) == (3, datetime.fromisoformat(OLD))


@pytest.mark.parametrize("kind", ["drip", "raid", "archive_append"])
def test_writers_cannot_grant_a_revision_to_a_replacement_with_a_missing_date(
    routine, request, dates_after_writes, kind,
):
    if kind == "archive_append":
        request.getfixturevalue("cleanup")
    resource = {"drip": "target", "raid": "collection", "archive_append": "archive"}[kind]
    playlist = routine.world.playlists[resource]
    playlist.update(track_uris=[uri(6)], track_added_at=[OLD], snapshot_id="original")
    pin_id = pin(routine.workspace.id, resource, 6, 0, OLD)
    # Spotify replaced the row with the same URI; the new timestamp is temporarily unavailable.
    playlist.update(track_added_at=[None], snapshot_id="external")
    stamps = [NEW, NEW, None] if kind == "drip" else [None, NEW, NEW]
    dates_after_writes["POST", f"/playlists/{resource}/items"] = stamps
    if kind == "archive_append":
        completed = routine.run_cleanup(routine.enqueue_cleanup("append"))
    else:
        row, _ = routine.enqueue(kind)
        completed = routine.run(row)
    assert completed.state == "succeeded", completed.journal["result"]
    assert playlist["snapshot_id"] != "external"
    position = playlist["track_uris"].index(uri(6))
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        assert saved.occurrence_added_at == datetime.fromisoformat(OLD)
        assert saved.occurrence_snapshot_id is None

    client = routine.app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(routine.workspace))
    with patch("raccoon.routes.require_auth", return_value=routine.factory(routine.workspace)):
        for observed_date in (None, NEW):
            playlist["track_added_at"][position] = observed_date
            reply = client.post(f"/api/workshop/{resource}/locks/toggle", json={
                "track_uri": uri(6), "position": position, "added_at": observed_date,
                "lock_id": pin_id, "expected_snapshot_id": playlist["snapshot_id"],
            })
            assert (reply.status_code, reply.json["error_code"]) == (409, "stale_pin_baseline")


@pytest.mark.parametrize(("source", "after_date"), [
    ("verified", None),
    ("verified", OLD),
    ("verified", NEW),
    ("plain_date", NEW),
    ("legacy", None),
    ("external_revision", None),
])
def test_drip_carries_revision_proof_when_the_mapped_date_is_ambiguous(routine, dates_after_writes, source, after_date):
    duplicate = uri(2)
    target = routine.world.playlists["target"]
    initial_date = NEW if source == "plain_date" else None
    target.update(track_uris=[duplicate, duplicate], track_added_at=[OLD, initial_date], snapshot_id="reviewed")
    client = routine.app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(routine.workspace))
    body = {"track_uri": duplicate, "position": 1}
    if source == "plain_date":
        body.update(added_at=initial_date)
    elif source != "legacy":
        body.update(added_at=None, expected_snapshot_id="reviewed")
    with patch("raccoon.routes.require_auth", return_value=routine.factory(routine.workspace)):
        reply = client.post("/api/workshop/target/locks/toggle", json=body)
    assert reply.status_code == 200, reply.json
    original = reply.json["lock"]
    assert original.get("occurrence_snapshot_id") == (
        None if source in {"legacy", "plain_date"} else "reviewed"
    )
    if source == "external_revision":
        target["snapshot_id"] = "external"
    sibling_date = NEW if source == "plain_date" else OLD
    dates_after_writes["POST", "/playlists/target/items"] = [NEW, NEW, sibling_date, after_date]

    row, _ = routine.enqueue("drip")
    assert routine.run(row).state == "succeeded"
    assert target["track_uris"] == [uri(4), uri(4), duplicate, duplicate]

    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, original["id"])
        if source in {"verified", "plain_date"}:
            assert saved.position == 3
            assert saved.occurrence_added_at == (datetime.fromisoformat(after_date) if after_date else None)
            if after_date in (None, sibling_date):
                assert saved.occurrence_snapshot_id == target["snapshot_id"] != "reviewed"
            else:
                assert saved.occurrence_snapshot_id is None
        else:
            assert saved is None

    if source == "verified" and after_date == OLD:
        # A subsequent verified prepend still knows the source row. Once both
        # copies have known, distinct dates, the pin can follow its date again.
        routine.world.playlists["collection"]["track_uris"] = [uri(7)]
        dates_after_writes["POST", "/playlists/target/items"] = [NEW, NEW, NEW, OLD, NEW]
        row, _ = routine.enqueue("drip")
        assert routine.run(row).state == "succeeded"
        assert target["track_uris"] == [uri(7), uri(4), uri(4), duplicate, duplicate]
        with Session(db.engine) as storage:
            saved = storage.get(TrackLock, original["id"])
            assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (
                4, datetime.fromisoformat(NEW), None,
            )


@pytest.mark.parametrize("kind", ["drip", "archive_append"])
def test_verified_append_cannot_certify_a_date_hidden_by_an_incomplete_duplicate_group(
    routine, request, dates_after_writes, kind,
):
    resource = "target" if kind == "drip" else "archive"
    if kind == "archive_append":
        request.getfixturevalue("cleanup")
    playlist = routine.world.playlists[resource]
    playlist.update(track_uris=[uri(6), uri(6)], track_added_at=[OLD, None], snapshot_id="external")
    pin_id = pin(routine.workspace.id, resource, 6, 0, OLD)
    dates_after_writes["POST", f"/playlists/{resource}/items"] = [OLD] * 4
    if kind == "drip":
        row, _ = routine.enqueue("drip")
        completed = routine.run(row)
    else:
        completed = routine.run_cleanup(routine.enqueue_cleanup("append"))

    assert completed.state == "succeeded", completed.journal["result"]
    assert playlist["snapshot_id"] != "external"
    with Session(db.engine) as storage:
        assert storage.get(TrackLock, pin_id) is None


def test_write_free_shuffle_preserves_legacy_pin_during_incomplete_observation(routine):
    target = routine.world.playlists["target"]
    target.update(track_uris=[uri(1)] * 3, track_added_at=[OLD, OLD, None], snapshot_id="unchanged")
    lock = TrackLock(workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=uri(1), position=1)
    db.session.add(lock)
    db.session.commit()
    pin_id = lock.id

    row, _ = routine.enqueue("shuffle")
    completed = routine.run(row)
    assert completed.state == "succeeded", completed.journal["result"]
    assert not routine.world.writes and target["snapshot_id"] == "unchanged"
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (1, None, None)


def test_scheduled_shuffle_refuses_a_pin_from_a_different_revision(routine):
    target = routine.world.playlists["target"]
    target.update(track_uris=[uri(1), uri(1), uri(2)], track_added_at=[OLD, None, OLD], snapshot_id="reviewed")
    db.session.add(TrackLock(
        workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=uri(1),
        position=1, occurrence_snapshot_id="reviewed",
    ))
    db.session.commit()
    row, command = routine.enqueue("shuffle")
    assert command.config.revision_locks == ((1, uri(1), "reviewed"),)
    target["snapshot_id"] = "external"
    completed = routine.run(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert "Remove the affected lock in Workshop" in completed.journal["result"]["message"]
    assert completed.journal["plans"] == []


@pytest.mark.parametrize("observed_date", [None, NEW])
def test_scheduled_shuffle_checks_known_date_on_matching_pin_revision(routine, observed_date):
    duplicate = uri(1)
    target = routine.world.playlists["target"]
    target.update(track_uris=[duplicate] * 3, track_added_at=[OLD, observed_date, NEW], snapshot_id="reviewed")
    db.session.add(TrackLock(
        workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=duplicate,
        position=1, occurrence_snapshot_id="reviewed", occurrence_added_at=datetime.fromisoformat(OLD),
    ))
    db.session.commit()
    row, command = routine.enqueue("shuffle")
    assert command.config.revision_lock_dates == ((1, duplicate, datetime.fromisoformat(OLD).isoformat()),)

    completed = routine.run(row)
    assert routine.world.writes == []
    if observed_date is None:
        assert completed.state == "succeeded"
    else:
        assert completed.state == "failed"
        assert completed.journal["result"]["error_code"] == "configuration_changed"
        assert completed.journal["plans"] == []


@pytest.mark.parametrize("outcome", ["same_revision", "unique_date", "lost_tie", "unproven_undated"])
def test_restore_without_a_source_map_preserves_only_proved_pins(restoration, dates_after_writes, outcome):
    target = restoration.world.playlists["target"]
    duplicate = uri(1)
    if outcome == "same_revision":
        target.update(track_uris=[duplicate, uri(2), uri(3)], track_added_at=[None, OLD, OLD],
                      snapshot_id="reviewed")
        position = 0
    else:
        sibling = NEW if outcome == "unique_date" else OLD
        selected_date = None if outcome == "unproven_undated" else OLD
        target.update(track_uris=[uri(2), duplicate, duplicate], track_added_at=[OLD, selected_date, sibling],
                      snapshot_id="reviewed")
        dates_after_writes["PUT", "/playlists/target/items"] = [OLD, OLD, NEW]
        position = 1
    lock = TrackLock(
        workspace_id=restoration.workspace.id, spotify_playlist_id="target", track_uri=duplicate,
        position=position, occurrence_snapshot_id="reviewed",
        occurrence_added_at=datetime.fromisoformat(OLD) if outcome in {"unique_date", "lost_tie"} else None,
    )
    db.session.add(lock)
    db.session.commit()
    pin_id = lock.id

    finished, completed = restoration.run_restore(restoration.enqueue_restore())
    assert finished and completed.state == "succeeded"
    assert bool(restoration.world.writes) == (outcome != "same_revision")
    assert target["track_uris"] == [duplicate, uri(2), uri(3)]
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        if outcome == "same_revision":
            assert (saved.position, saved.occurrence_snapshot_id) == (0, "reviewed")
        elif outcome == "unique_date":
            assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (
                0, datetime.fromisoformat(OLD), None,
            )
        else:
            assert saved is None


def test_workshop_already_applied_keeps_the_pin_on_the_same_revision(routine):
    duplicate = uri(1)
    order = [duplicate, duplicate, uri(2)]
    routine.world.playlists["target"].update(track_uris=order, track_added_at=[OLD, None, OLD],
                                            snapshot_id="reviewed")
    lock = TrackLock(
        workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=duplicate,
        position=1, occurrence_snapshot_id="reviewed",
    )
    db.session.add(lock)
    db.session.commit()
    pin_id = lock.id

    client = routine.app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(routine.workspace))
    admitted = client.post("/api/workshop/target/commit", json={
        "baseline_track_uris": order, "track_uris": order,
    })
    assert admitted.status_code == 202
    worker = OperationWorker(routine.app, repository=routine.repository, handlers=COMMAND_HANDLERS,
                             api_factory=routine.factory, heartbeat_interval=0)
    operation_id = admitted.json["operation_id"]
    assert worker.run_once(operation_id)
    completed = routine.repository.get(operation_id)
    assert completed.state == "succeeded"
    assert completed.journal["result"]["target_status"] == "already_applied"
    assert routine.world.writes == []
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, pin_id)
        assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (1, None, "reviewed")


@pytest.mark.parametrize("kind", ["raid", "drip", "rotate", "dismiss"])
def test_incremental_worker_moves_pin_proof_on_written_linked_playlists(
    routine, dates_after_writes, monkeypatch, request, kind,
):
    target = routine.world.playlists["target"]
    if kind == "raid":
        resource = "collection"
        before, before_dates, position = [4, 4], [OLD, None], 1
        after, after_dates, destination = [4, 4, 5, 7], [OLD, None, NEW, NEW], 1
        method = "POST"
    elif kind == "drip":
        resource = "collection"
        target["track_uris"] = [uri(4), uri(1), uri(2)]
        before, before_dates, position = [7, 4, 4], [NEW, OLD, None], 2
        after, after_dates, destination = [4, 4], [OLD, None], 1
        monkeypatch.setattr(
            "raccoon.services.operations.executors.drip.random.sample", lambda rows, count: rows[:count],
        )
        method = "DELETE"
    elif kind == "rotate":
        resource = "archive"
        before, before_dates, position = [1, 6, 6], [NEW, OLD, None], 2
        # Rotate purges the old 1, then appends a new 1. The source ordering
        # matters even though the removed and added URI is the same.
        after, after_dates, destination = [6, 6, 1], [OLD, None, NEW], 1
        dates_after_writes["DELETE", "/playlists/archive/items"] = [OLD, None]
        monkeypatch.setattr(
            "raccoon.services.operations.executors.rotate.random.sample", lambda rows, count: rows[:count],
        )
        method = "POST"
    else:
        resource = "collection"
        before, before_dates, position = [4, 6, 6], [NEW, OLD, None], 2
        after, after_dates, destination = [6, 6], [OLD, None], 1
        method = "DELETE"

    linked = routine.world.playlists[resource]
    linked.update(track_uris=[uri(value) for value in before], track_added_at=before_dates, snapshot_id="linked-before")
    dates_after_writes[method, f"/playlists/{resource}/items"] = after_dates
    linked_pin = TrackLock(
        workspace_id=routine.workspace.id, spotify_playlist_id=resource, track_uri=uri(before[position]),
        position=position, occurrence_snapshot_id="linked-before",
    )
    db.session.add(linked_pin)
    target_pin = None
    purged_pin = None
    if kind in {"raid", "dismiss"}:
        target_pin = TrackLock(
            workspace_id=routine.workspace.id, spotify_playlist_id="target", track_uri=target["track_uris"][0],
            position=0, occurrence_snapshot_id=target["snapshot_id"],
        )
        db.session.add(target_pin)
    if kind == "rotate":
        purged_pin = TrackLock(
            workspace_id=routine.workspace.id, spotify_playlist_id=resource, track_uri=uri(1),
            position=0, occurrence_snapshot_id="linked-before",
        )
        db.session.add(purged_pin)
    db.session.commit()
    linked_id = linked_pin.id
    target_id = target_pin.id if target_pin is not None else None
    purged_id = purged_pin.id if purged_pin is not None else None
    target_revision = target["snapshot_id"]

    if kind == "dismiss":
        inbox = request.getfixturevalue("inbox")
        completed = inbox.run_dismiss(inbox.enqueue_dismiss())
    else:
        row, _ = routine.enqueue(kind, params={"target_size": 2} if kind == "rotate" else None)
        completed = routine.run(row)
    assert completed.state == "succeeded", completed.journal.get("result")
    assert linked["track_uris"] == [uri(value) for value in after]
    with Session(db.engine) as storage:
        saved = storage.get(TrackLock, linked_id)
        assert (saved.position, saved.occurrence_added_at, saved.occurrence_snapshot_id) == (
            destination, None, linked["snapshot_id"],
        )
        assert saved.occurrence_snapshot_id != "linked-before"
        if target_id is not None:
            untouched = storage.get(TrackLock, target_id)
            assert (untouched.position, untouched.occurrence_snapshot_id) == (0, target_revision)
        if purged_id is not None:
            assert storage.get(TrackLock, purged_id) is None
