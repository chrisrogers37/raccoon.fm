"""Account storage policy through the authenticated Flask routes and a real local worker."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    PlaylistSnapshot,
    WorkshopSession,
    Workspace,
    WorkspaceSettings,
    db,
)
from raccoon.services.execution_result_service import serialize_execution_detail
from raccoon.services.operations.bookkeeping import OperationBookkeeping
from raccoon.services.workshop_commit_service import WorkshopCommitService
from raccoon.spotify.exceptions import SpotifyForbiddenError
from tests.mutable_spotify import MutableSpotify, uri
from tests.queued_operations import post_and_run
from tests.routes.test_routine_policy import sign_in
from tests.services.operations.test_crash_recovery import Crash, expire_lease
from tests.services.operations.test_routine_commands import routine as routine
from tests.workspaces import new_workspace

SNAPSHOTS, SESSIONS, PLAYLISTS = 200, 50, 50
FULL = f"You can store up to {SNAPSHOTS} snapshots. Delete an existing one to save another."
REFUSED = {"status": "failed", "error_code": "snapshot_failed", "reason": FULL}


def seed(workspace_id, model, playlists):
    for playlist in playlists:
        if model is PlaylistSnapshot:
            row = model(workspace_id=workspace_id, playlist_id=playlist, playlist_name=playlist, track_count=1)
        else:
            row = model(workspace_id=workspace_id, playlist_id=playlist, session_name="Draft")
        row.track_uris = [uri(1)]
        db.session.add(row)
    db.session.commit()


def save(client, model, playlist):
    if model is PlaylistSnapshot:
        return client.post(f"/api/playlist/{playlist}/snapshots", json={"playlist_name": playlist, "track_uris": []})
    return client.post(f"/api/workshop/{playlist}/sessions", json={"session_name": "Draft", "track_uris": []})


def record_url(model, row_id):
    return ("/api/snapshots/" if model is PlaylistSnapshot else "/api/workshop/sessions/") + str(row_id)


def delete_record(client, model, row_id):
    url = record_url(model, row_id)
    if model is PlaylistSnapshot:
        return client.delete(url)
    return client.delete(url, json={"expected_revision": db.session.get(WorkshopSession, row_id).version})


@pytest.fixture
def accounts(limiter_app, sample_token, monkeypatch):
    spotify = MutableSpotify(SimpleNamespace(spotify_id="alice"), target=[uri(2)])
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: spotify)
    with limiter_app.app_context():
        alice, bob = (new_workspace(spotify_id=name, display_name=name) for name in ("alice", "bob"))
        db.session.add_all([alice, bob])
        db.session.flush()
        db.session.add(WorkspaceSettings(workspace_id=alice.id, max_snapshots_per_playlist=10))
        db.session.commit()
        yield alice.id, sign_in(limiter_app, "alice"), sign_in(limiter_app, "bob"), spotify
        db.session.remove()
        db.engine.dispose()


@pytest.mark.parametrize("model,limit", [(PlaylistSnapshot, SNAPSHOTS), (WorkshopSession, SESSIONS)])
def test_record_capacity_is_per_owner_and_deletion_frees_one(accounts, model, limit):
    owner, alice, bob, _ = accounts
    seed(owner, model, [f"p{i // 10}" for i in range(limit - 1)])
    assert save(alice, model, "target").status_code == 200
    ids = {row.id for row in model.query.all()}
    activity = ActivityLog.query.count()
    refusal = save(alice, model, "another")
    assert refusal.status_code == 409 and str(limit) in refusal.json["message"]
    assert {row.id for row in model.query.all()} == ids and ActivityLog.query.count() == activity
    assert save(bob, model, "another").status_code == 200
    assert delete_record(alice, model, min(ids)).status_code == 200
    assert save(alice, model, "another").status_code == 200
    assert model.query.filter_by(workspace_id=owner).count() == limit


@pytest.mark.parametrize("model", [PlaylistSnapshot, WorkshopSession])
def test_playlist_capacity_counts_union_and_last_deletion(accounts, model):
    owner, alice, bob, _ = accounts
    seed(owner, PlaylistSnapshot, [f"p{i}" for i in range(25)])
    seed(owner, WorkshopSession, [f"p{i}" for i in range(25, PLAYLISTS - 1)])
    assert save(alice, PlaylistSnapshot, "shared").status_code == 200
    assert save(alice, WorkshopSession, "shared").status_code == 200
    first, second = (m.query.filter_by(playlist_id="shared").one().id for m in (PlaylistSnapshot, WorkshopSession))
    refused = save(alice, model, "another")
    assert refused.status_code == 409 and "50 playlists" in refused.json["message"]
    assert save(bob, model, "another").status_code == 200
    assert alice.delete(record_url(PlaylistSnapshot, first)).status_code == 200
    assert save(alice, model, "another").status_code == 409
    assert delete_record(alice, WorkshopSession, second).status_code == 200
    assert save(alice, model, "another").status_code == 200


def test_legacy_overages_allow_session_edit_snapshot_rotation_and_restore(accounts):
    owner, alice, _, spotify = accounts
    seed(owner, WorkshopSession, ["draft"] + [f"legacy{i}" for i in range(SESSIONS)])
    seed(owner, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS)] + ["target"])
    draft = record_url(WorkshopSession, WorkshopSession.query.first().id)
    review = alice.get(draft)
    assert review.status_code == 200
    edited = alice.put(draft, json={
        "session_name": "Edited", "track_uris": [], "expected_revision": review.json["session"]["revision"],
    })
    assert edited.json["session"]["session_name"] == "Edited"
    assert save(alice, WorkshopSession, "draft").status_code == 409
    assert save(alice, PlaylistSnapshot, "target").status_code == 409
    oldest = PlaylistSnapshot.query.filter_by(playlist_id="p0").order_by(PlaylistSnapshot.id).first().id
    assert save(alice, PlaylistSnapshot, "p0").status_code == 200
    assert db.session.get(PlaylistSnapshot, oldest) is None
    saved = PlaylistSnapshot.query.filter_by(playlist_id="target").one().id
    url = record_url(PlaylistSnapshot, saved)
    assert alice.get(url).json["snapshot"]["track_uris"] == [uri(1)]
    result = post_and_run(alice, spotify, url + "/restore")
    assert result.operation["state"] == "succeeded"
    assert spotify.writes == [("update", "target", [uri(1)])]
    assert PlaylistSnapshot.query.count() == SNAPSHOTS + 1
    assert alice.delete(url).status_code == 200
    revision = edited.json["session"]["revision"]
    assert alice.delete(draft, json={"expected_revision": revision}).status_code == 200
    # Deleting only the excess row leaves each inventory exactly full.
    assert save(alice, PlaylistSnapshot, "p19new").status_code == save(alice, WorkshopSession, "p0").status_code == 409


def test_workshop_commit_replays_saved_provider_outcome_with_refused_snapshot(accounts):
    owner, alice, _, spotify = accounts
    seed(owner, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS)])
    url = "/api/workshop/target/commit"
    options = {"json": {"baseline_track_uris": [uri(2)], "track_uris": [uri(3)]},
               "headers": {"Idempotency-Key": "workshop-at-capacity"}}
    applied = post_and_run(alice, spotify, url, **options)
    result = applied.get_json()
    assert applied.operation["state"] == "succeeded" and result["target_status"] == "saved"
    assert result["bookkeeping"]["snapshot"] == "failed"
    assert result["message"] == (
        "Playlist saved to Spotify! No snapshot of the previous order was stored. "
        "You can store up to 200 snapshots. Delete an existing one to save another."
    )
    assert result["current_track_uris"] == [uri(3)]
    replay = post_and_run(alice, spotify, url, **options)
    assert replay.operation == applied.operation
    assert spotify.writes == [("update", "target", [uri(3)])]
    assert JobExecution.query.count() == 1 and PlaylistSnapshot.query.count() == SNAPSHOTS


def test_restore_at_capacity_says_that_no_snapshot_was_stored_and_can_be_undone(accounts):
    owner, alice, _, spotify = accounts
    seed(owner, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS - 1)] + ["target"])
    saved = PlaylistSnapshot.query.filter_by(playlist_id="target").one().id
    restored = post_and_run(alice, spotify, record_url(PlaylistSnapshot, saved) + "/restore").get_json()
    assert restored["success"] is True and spotify.playlists["target"] == [uri(1)]
    assert restored["message"] == (
        "Playlist restored successfully. No snapshot of the previous order was stored. "
        "You can store up to 200 snapshots. Delete an existing one to save another."
    )
    # The page would read a failed entry here as a change that is still unresolved.
    assert [(item["kind"], item["status"]) for item in restored["operation"]["bookkeeping"]] == [
        ("session_history", "complete"),
    ]
    assert PlaylistSnapshot.query.count() == SNAPSHOTS
    undone = post_and_run(alice, spotify, "/api/undo/target").get_json()
    assert undone["message"] == "Playlist restored successfully." and spotify.playlists["target"] == [uri(2)]


def test_failed_rotation_keeps_original_snapshots_and_refuses_insert(accounts):
    owner, alice, _, _ = accounts
    seed(owner, PlaylistSnapshot, ["target"] * 10)
    ids = [row.id for row in PlaylistSnapshot.query.order_by(PlaylistSnapshot.id)]
    db.session.execute(text("CREATE TRIGGER refuse_trim BEFORE DELETE ON playlist_snapshots "
                            "BEGIN SELECT RAISE(ABORT, 'test trim failure'); END"))
    db.session.commit()
    assert save(alice, PlaylistSnapshot, "target").status_code == 500
    assert [row.id for row in PlaylistSnapshot.query.order_by(PlaylistSnapshot.id)] == ids


def test_direct_workshop_save_at_capacity_keeps_verified_order(accounts):
    owner, alice, _, spotify = accounts
    seed(owner, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS)])
    service = WorkshopCommitService(spotify)
    with alice.session_transaction() as history:
        workspace = db.session.get(Workspace, owner)
        first = service.commit("target", workspace, history, [uri(2)], [uri(3)])
        again = service.commit("target", workspace, history, [uri(2)], [uri(3)])
    assert (first.target_status, again.target_status) == ("saved", "already_applied")
    assert spotify.writes == [("update", "target", [uri(3)])]
    assert PlaylistSnapshot.query.count() == SNAPSHOTS


def test_crash_after_collect_and_refused_drip_snapshots_never_repeats_provider_append(routine, monkeypatch):
    seed(routine.workspace.id, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS)])
    row, _ = routine.enqueue("raid_and_drip", direct=True)
    local = routine.repository.local_step
    receipts = []

    def interrupt(lease, name, callback, **options):
        value = local(lease, name, callback, **options)
        if name == "routine.drip.snapshots.v1":
            receipts.extend(value)
            raise Crash()
        return value

    with monkeypatch.context() as patch:
        patch.setattr(routine.repository, "local_step", interrupt)
        with pytest.raises(Crash):
            routine.run(row)
    assert len(routine.world.writes) == 1
    assert receipts and all(item == REFUSED for item in receipts)
    collect = routine.world.writes[0]
    assert collect[:2] == ("POST", "/playlists/collection/items")
    expire_lease(routine.repository, row.id)
    assert routine.run(row).state == "succeeded"
    assert len(routine.world.writes) == 3 and routine.world.writes.count(collect) == 1
    assert PlaylistSnapshot.query.count() == SNAPSHOTS


@pytest.mark.parametrize(("error", "reason"), [(None, None), (RuntimeError("private detail"), "")])
def test_a_run_names_a_missing_snapshot_and_keeps_an_unexpected_error_private(routine, monkeypatch, error, reason):
    if error is not None:
        def refuse(*args, **kwargs):
            raise error

        monkeypatch.setattr(OperationBookkeeping, "auto_snapshots", refuse)
    row, _ = routine.enqueue("raid", direct=True)
    done = routine.run(row)
    assert done.state == "succeeded"
    collect, = serialize_execution_detail(done.result_json)["steps"]
    assert collect.get("missing_snapshot") == reason
    assert "private detail" not in str([done.journal, done.result_json])


def test_a_step_that_was_taken_back_does_not_name_its_missing_snapshot(routine, monkeypatch):
    seed(routine.workspace.id, PlaylistSnapshot, [f"p{i // 10}" for i in range(SNAPSHOTS)])
    row, _ = routine.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    dispatch, refusals = routine.world.dispatch, [SpotifyForbiddenError("Refused")]

    def refuse_the_last_write(method, path, body):
        if len(routine.world.writes) == 3 and refusals:
            raise refusals.pop()
        return dispatch(method, path, body)

    monkeypatch.setattr(routine.world, "dispatch", refuse_the_last_write)
    done = routine.run(row)
    assert done.journal["runtime"]["local_steps"]["routine.rotate.snapshots.v1"] == [REFUSED]
    swap, = serialize_execution_detail(done.result_json)["steps"]
    assert (done.state, swap["status"]) == ("rolled_back", "restored") and "missing_snapshot" not in swap


@pytest.mark.parametrize("initial_rotation", [False, True])
def test_multi_destination_snapshot_refusal_preserves_every_original_row(routine, initial_rotation):
    owner = routine.workspace.id
    # One free slot for two requested snapshots, or one destination that can rotate at a full cap.
    count = SNAPSHOTS - 1
    playlists = [f"p{i // 10}" for i in range(count)]
    if initial_rotation:
        db.session.add(WorkspaceSettings(workspace_id=owner, max_snapshots_per_playlist=1))
        playlists.append("collection")
    seed(owner, PlaylistSnapshot, playlists)
    before = {row.id for row in PlaylistSnapshot.query.all()}
    row, _ = routine.enqueue("raid", direct=True)
    done = routine.run(row)
    assert done.state == "succeeded"
    receipts = done.journal["runtime"]["local_steps"]["routine.raid.snapshots.v1"]
    assert receipts == [REFUSED] * 2
    collect, = serialize_execution_detail(done.result_json)["steps"]
    assert (collect["status"], collect["missing_snapshot"]) == ("complete", FULL)
    assert {row.id for row in PlaylistSnapshot.query.all()} == before
    assert len(routine.world.writes) == 1


def test_rotation_keeps_new_save_when_previous_writer_clock_was_ahead(accounts):
    owner, alice, _, _ = accounts
    seed(owner, PlaylistSnapshot, ["target"] * 10)
    PlaylistSnapshot.query.update({"created_at": datetime.now(timezone.utc) + timedelta(hours=1)})
    db.session.commit()
    response = save(alice, PlaylistSnapshot, "target")
    assert response.status_code == 200
    url = record_url(PlaylistSnapshot, response.json["snapshot"]["id"])
    assert alice.get(url).status_code == 200 and PlaylistSnapshot.query.count() == 10


@pytest.mark.parametrize("rotating", ["target", "collection"])
def test_worker_projects_whole_set_after_lowered_playlist_setting(routine, rotating):
    owner = routine.workspace.id
    # Even this grandfathered owner can save: 15 old records rotate down to 10 and the other destination adds one.
    seed(owner, PlaylistSnapshot, [rotating] * 15 + [f"p{i // 10}" for i in range(SNAPSHOTS - 10)])
    db.session.add(WorkspaceSettings(workspace_id=owner, max_snapshots_per_playlist=10))
    db.session.commit()
    row, _ = routine.enqueue("raid", direct=True)
    assert routine.run(row).state == "succeeded"
    assert PlaylistSnapshot.query.count() == SNAPSHOTS + 1
    assert PlaylistSnapshot.query.filter_by(playlist_id=rotating).count() == 10
    saved = PlaylistSnapshot.query.filter_by(job_execution_id=row.id).all()
    assert {s.playlist_id for s in saved} == {"target", "collection"}
