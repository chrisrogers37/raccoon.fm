"""Both dismissal admissions freeze only owned rows before any provider work."""

import pytest
from sqlalchemy.orm import Session

from raccoon.models.db import ActivityLog, JobExecution, PendingRaidTrack, RaidPlaylistLink, db
from raccoon.services.operations.commands.dismissal import pending_dismiss
from raccoon.worker import OperationWorker
from tests.services.operations.test_dismiss_commands import inbox as inbox
from tests.services.operations.test_routine_commands import routine as routine
from tests.workspaces import session_values, workspace_of


@pytest.mark.parametrize("change", ["missing", "replaced", "relinked", "unlinked", "new_link"])
def test_reviewed_dismissal_refuses_a_changed_find_or_source_before_admission(auth_client, change):
    workspace = workspace_of("user123")
    tracks = [
        PendingRaidTrack(workspace_id=workspace.id, target_playlist_id="target",
                         track_uri=f"spotify:track:{index:022d}", track_name="Track", status="pending")
        for index in (1, 2)
    ]
    link = RaidPlaylistLink(workspace_id=workspace.id, target_playlist_id="target", raid_playlist_id="source")
    db.session.add_all([*tracks, link])
    db.session.commit()
    review = {"track_uris": [row.track_uri for row in tracks],
              "collection": {"id": link.id, "playlist_id": link.raid_playlist_id}}
    body = {"track_ids": [row.id for row in tracks], "reviewed_selection": review}
    if change == "missing":
        tracks[1].status = "dismissed"
    elif change == "replaced":
        tracks[1].track_uri = f"spotify:track:{99:022d}"
    elif change == "relinked":
        link.raid_playlist_id = "replacement"
    elif change == "unlinked":
        db.session.delete(link)
    else:
        review["collection"] = None
    db.session.commit()
    reply = auth_client.post("/api/playlist/target/pending-raids/dismiss", json=body,
                             headers={"Idempotency-Key": "reviewed-dismiss"})
    assert reply.status_code == 409
    assert not JobExecution.query.count()
    assert tracks[0].status == "pending"


@pytest.mark.parametrize("suffix", ["dismiss", "dismiss-all", "reviewed"])
def test_dismiss_admission_is_local_and_same_key_replays_before_pending_or_binding_changes(
    auth_client, monkeypatch, suffix
):
    workspace = workspace_of("user123")
    rows = [
        PendingRaidTrack(
            workspace_id=workspace.id,
            target_playlist_id="target",
            track_uri=f"spotify:track:{index:022d}",
            track_name="Track",
            status="pending",
        )
        for index in (1, 2)
    ]
    db.session.add_all(
        [*rows, RaidPlaylistLink(workspace_id=workspace.id, target_playlist_id="target", raid_playlist_id="source")]
    )
    db.session.commit()
    ids = [row.id for row in rows]

    def forbidden(*args, **kwargs):
        pytest.fail("Dismiss admission cannot authenticate or contact Spotify")

    monkeypatch.setattr("raccoon.routes.require_auth", forbidden)
    monkeypatch.setattr("raccoon.spotify.api.SpotifyAPI.__init__", forbidden)
    body = {"track_ids": [ids[1], ids[0], ids[0], 9999]} if suffix == "dismiss" else None
    if suffix == "reviewed":
        suffix = "dismiss"
        body = {"track_ids": ids[::-1], "reviewed_selection": {
            "track_uris": [row.track_uri for row in reversed(rows)],
            "collection": {"id": RaidPlaylistLink.query.one().id, "playlist_id": "source"},
        }}
    path = f"/api/playlist/target/pending-raids/{suffix}"
    accepted = auth_client.post(path, json=body, headers={"Idempotency-Key": "one-dismiss"})
    assert accepted.status_code == 202
    assert accepted.headers["Location"] == f"/api/operations/{accepted.json['operation_id']}"
    operation = db.session.get(JobExecution, accepted.json["operation_id"])
    assert operation.targets == ["source", "target"]
    assert [row["id"] for row in operation.payload["command"]["pending_rows"]] == ids
    assert PendingRaidTrack.query.filter_by(status="pending").count() == 2
    assert ActivityLog.query.count() == 0
    assert "payload" not in accepted.json["operation"] and "journal" not in accepted.json["operation"]
    with Session(db.engine) as storage:
        storage.query(PendingRaidTrack).update({"status": "dismissed"})
        storage.query(RaidPlaylistLink).update({"raid_playlist_id": "replacement"})
        storage.commit()
    replay = auth_client.post(path, json=body, headers={"Idempotency-Key": "one-dismiss"})
    assert replay.status_code == 202 and replay.json["operation_id"] == accepted.json["operation_id"]
    assert JobExecution.query.count() == 1


@pytest.mark.parametrize("suffix", ["dismiss", "dismiss-all"])
def test_accepted_dismissal_runs_real_observed_worker_then_status_get_reads_without_auth(
    inbox, sample_token, monkeypatch, suffix
):
    with inbox.app.test_client() as client:
        with client.session_transaction() as session:
            session.update(session_values(inbox.workspace))
        before = list(inbox.world.writes)
        response = client.post(
            f"/api/playlist/target/pending-raids/{suffix}",
            json={"track_ids": inbox.pending_ids} if suffix == "dismiss" else None,
            headers={"Idempotency-Key": "one-dismiss"},
        )
        assert response.status_code == 202
        assert inbox.world.writes == before and inbox.factories == []
        worker = OperationWorker(
            inbox.app,
            repository=inbox.repository,
            handlers={"pending_dismiss": pending_dismiss},
            api_factory=inbox.factory,
            heartbeat_interval=0,
        )
        assert worker.run_once(response.json["operation_id"])
        monkeypatch.setattr("raccoon.routes.require_auth", lambda: pytest.fail("Status GET is DB-only"))
        completed = client.get(response.headers["Location"])
        assert completed.status_code == 200 and completed.json["operation"]["state"] == "succeeded"
        assert completed.json["operation"]["result"]["dismissed_count"] == 2
        assert len(inbox.world.writes) == 1
        assert ActivityLog.query.count() == 1
