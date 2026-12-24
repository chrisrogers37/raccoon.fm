"""One archive move owns both playlists until verified acceptance and history publication."""

from copy import deepcopy

import pytest
import requests
from sqlalchemy.orm import Session

from raccoon.models.db import ActivityLog, PlaylistPair, db
from raccoon.services.operations.commands.archive_move import capture_unarchive
from raccoon.services.operations.commands.direct import undo
from raccoon.services.operations.history import HistoryStore
from raccoon.worker import OperationWorker
from tests.services.operations.recovery_faults import (
    after_batches,
    assert_both_held,
    crash_after_checkpoint,
    crash_after_commit,
    exhaust_recovery_reads,
    proof_saved,
)
from tests.services.operations.test_crash_recovery import uri
from tests.services.operations.test_routine_commands import routine  # noqa: F401
from tests.workspaces import session_values


@pytest.fixture
def move(routine):  # noqa: F811
    from raccoon.services.operations.commands.archive_move import unarchive

    routine.world.playlists["archive"]["track_uris"] = [uri(6), uri(1), uri(1)]
    routine.scope = "archive_move_scope_" + "a" * 32

    def enqueue(values=(1, 1, 7), *, legacy=None):
        with Session(db.engine) as storage:
            command = capture_unarchive(storage, routine.workspace.id, "target", [uri(value) for value in values])
        binding = HistoryStore().capture(routine.workspace.id, routine.scope, command.reserved_targets, legacy=legacy)
        return routine.repository.enqueue(
            kind=command.kind,
            workspace_id=routine.workspace.id,
            targets=command.reserved_targets,
            payload={"version": 1, "command": command.model_dump(mode="json"), "history": binding},
        )

    def run(row, factory=None, *, finished=True):
        worker = OperationWorker(
            routine.app,
            repository=routine.repository,
            handlers={"unarchive": unarchive},
            api_factory=factory or routine.factory,
            heartbeat_interval=0,
        )
        assert worker.run_once(row.id) is finished, (routine.repository.get(row.id).state, len(routine.world.writes))
        return routine.repository.get(row.id)

    routine.enqueue_move, routine.run_move = enqueue, run
    return routine


def assert_move_histories(move):
    target = HistoryStore().load(move.workspace.id, move.scope, "target")[0]
    archive = HistoryStore().load(move.workspace.id, move.scope, "archive")[0]
    assert target["states"] == [[uri(i) for i in (1, 2, 3)], [uri(i) for i in (1, 2, 3, 1, 1, 7)]]
    assert archive["states"] == [[uri(6), uri(1), uri(1)], [uri(6)]]


def test_move_preserves_requested_occurrences_and_accepts_both_histories_once(move):
    row = move.enqueue_move()
    completed = move.run_move(row)
    result = completed.journal["result"]
    assert completed.state == "succeeded"
    assert result["unarchived_count"] == result["tracks_added"] == 3
    assert result["removed_count"] == 2
    assert move.world.playlists["target"]["track_uris"] == [uri(i) for i in (1, 2, 3, 1, 1, 7)]
    assert move.world.playlists["archive"]["track_uris"] == [uri(6)]
    assert [write[:2] for write in move.world.writes] == [
        ("POST", "/playlists/target/items"),
        ("DELETE", "/playlists/archive/items"),
    ]
    assert_move_histories(move)
    assert len(completed.journal["boundaries"]["accepted"]) == 1
    assert ActivityLog.query.count() == 1


def test_move_caps_each_history_independently_and_both_can_be_undone(move):
    target_before = [uri(n) for n in (2, 3, 4)]
    archive_before = [uri(n) for n in (6, 7, 8, 1, 1)]
    target_after = target_before + [uri(1), uri(1)]
    archive_after = archive_before[:-2]
    move.world.playlists["target"]["track_uris"] = target_before.copy()
    move.world.playlists["archive"]["track_uris"] = archive_before.copy()
    legacy = {
        "target": {
            "states": [[uri(10)] * 8331, [uri(11)] * 8331, [uri(12)] * 8330, target_before],
            "current_index": 3,
        },
        "archive": {
            "states": [[uri(13)] * 8332, [uri(14)] * 8331, [uri(15)] * 8330, archive_before],
            "current_index": 3,
        },
    }
    assert sum(map(len, legacy["target"]["states"])) + len(target_after) == 25_000
    assert sum(map(len, legacy["archive"]["states"])) + len(archive_after) == 25_001

    completed = move.run_move(move.enqueue_move(values=(1, 1), legacy=legacy))
    assert completed.state == "succeeded"
    store = HistoryStore()
    expected_histories = {
        "target": legacy["target"]["states"] + [target_after],
        "archive": legacy["archive"]["states"][1:] + [archive_after],
    }
    for playlist, expected in expected_histories.items():
        history, revision = store.load(move.workspace.id, move.scope, playlist)
        assert revision == completed.id
        assert history == {"states": expected, "current_index": len(expected) - 1}
        assert move.world.playlists[playlist]["track_uris"] == expected[-1]

    worker = OperationWorker(
        move.app, repository=move.repository, handlers={"undo": undo},
        api_factory=move.factory, heartbeat_interval=0,
    )
    for playlist, expected in expected_histories.items():
        selection, _ = store.load(move.workspace.id, move.scope, playlist)
        row = move.repository.enqueue(
            kind="undo",
            workspace_id=move.workspace.id,
            targets=[playlist],
            payload={
                "version": 1,
                "command": {"playlist_id": playlist, "selection": selection},
                "history": store.capture(move.workspace.id, move.scope, [playlist]),
            },
        )
        assert worker.run_once(row.id)
        assert move.repository.get(row.id).state == "succeeded"
        assert move.world.playlists[playlist]["track_uris"] == expected[-2]
        assert store.load(move.workspace.id, move.scope, playlist) == (
            {"states": expected, "current_index": len(expected) - 2}, row.id,
        )


def test_pair_relink_after_admission_refuses_after_the_access_check_alone(move):
    row = move.enqueue_move()
    PlaylistPair.query.one().archive_playlist_id = "replacement"
    db.session.commit()
    completed = move.run_move(row)
    assert completed.state == "failed"
    assert completed.journal["result"]["error_code"] == "configuration_changed"
    assert completed.journal["result"]["retryable"] is False
    assert len(move.factories) == 1 and move.world.writes == []


def test_source_rejection_compensates_current_move_to_both_baselines(move):
    baseline = deepcopy(move.world.playlists)

    def factory(workspace):
        api = move.factory(workspace)
        send = api._http._session.request

        def reject(method, url, **kwargs):
            if method == "DELETE":
                response = requests.Response()
                response.status_code, response._content = 400, b"{}"
                return response
            return send(method, url, **kwargs)

        api._http._session.request = reject
        return api

    completed = move.run_move(move.enqueue_move(), factory)
    assert completed.state == "rolled_back"
    for resource in ("target", "archive"):
        assert move.world.playlists[resource]["track_uris"] == baseline[resource]["track_uris"]
    assert ActivityLog.query.count() == 0
    assert completed.journal["result"]["unarchived_count"] == 0


def test_required_local_failure_keeps_verified_move_and_requires_review(move, monkeypatch):
    def unavailable(*args, **kwargs):
        raise ValueError("private local failure")

    monkeypatch.setattr("raccoon.services.operations.bookkeeping.OperationBookkeeping.reconcile_locks", unavailable)
    completed = move.run_move(move.enqueue_move())
    assert completed.state == "needs_attention"
    result = completed.journal["result"]
    assert result["unarchived_count"] == 3
    assert result["error_code"] == "required_bookkeeping_failed"
    assert len(move.world.writes) == 2
    assert "private" not in str(result)


@pytest.mark.parametrize("boundary", ["target_ack", "acceptance"])
def test_move_resumes_one_frozen_target_append_and_one_local_receipt(move, monkeypatch, boundary):
    row = move.enqueue_move()
    if boundary == "target_ack":
        saved = crash_after_checkpoint(move, row, monkeypatch, after_batches(1), run=move.run_move)
        assert saved["plans"][0]["resource"] == "target"
        assert saved["plans"][0]["batches"][0]["state"] == "acknowledged"
    else:
        crash_after_commit(move, row, monkeypatch, "accept.unarchive", move.run_move)
    completed = move.run_move(row)
    assert completed.state == "succeeded"
    assert completed.journal["result"]["unarchived_count"] == 3
    assert move.world.playlists["target"]["track_uris"] == [uri(i) for i in (1, 2, 3, 1, 1, 7)]
    assert move.world.playlists["archive"]["track_uris"] == [uri(6)]
    assert [write[:2] for write in move.world.writes] == [
        ("POST", "/playlists/target/items"), ("DELETE", "/playlists/archive/items"),
    ]
    assert [step["name"] for step in completed.journal["boundaries"]["accepted"]] == ["unarchive"]
    assert "accept.unarchive" in completed.journal["runtime"]["local_steps"]
    assert_move_histories(move)
    assert ActivityLog.query.count() == 1
    assert move.enqueue_move().state == "queued"


@pytest.mark.parametrize("boundary", ["prefix", "last_ack", "proof"])
def test_move_read_exhaustion_rolls_back_only_a_partial_move(move, monkeypatch, boundary):
    row = move.enqueue_move()
    stop = {"prefix": after_batches(1), "last_ack": after_batches(2), "proof": proof_saved}[boundary]
    saved = crash_after_checkpoint(move, row, monkeypatch, stop, run=move.run_move)
    assert proof_saved(saved) is (boundary == "proof")
    completed = exhaust_recovery_reads(move, row, monkeypatch, move.run_move)
    assert "accept.unarchive" not in completed.journal["runtime"].get("local_steps", {})
    assert not completed.journal["boundaries"]["accepted"]
    calls = [write[:2] for write in move.world.writes]
    assert calls[0] == ("POST", "/playlists/target/items")
    if boundary == "prefix":
        assert completed.state == "rolled_back"
        assert calls[1:] == [("PUT", "/playlists/target/items")]
        assert move.world.playlists["target"]["track_uris"] == [uri(i) for i in (1, 2, 3)]
        assert move.world.playlists["archive"]["track_uris"] == [uri(i) for i in (6, 1, 1)]
        assert move.enqueue_move().state == "queued"
    else:
        assert completed.state == "needs_attention"
        assert completed.journal["recovery"]["reason"] == "read_retry_exhausted"
        assert calls[1:] == [("DELETE", "/playlists/archive/items")]
        assert move.world.playlists["target"]["track_uris"] == [uri(i) for i in (1, 2, 3, 1, 1, 7)]
        assert move.world.playlists["archive"]["track_uris"] == [uri(6)]
        assert_both_held(move, row)


def test_http_admission_worker_and_owned_status_publish_both_histories(move, sample_token, monkeypatch):
    from raccoon.services.operations.commands.registry import COMMAND_HANDLERS

    client = move.app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(move.workspace))

    def forbidden(*args, **kwargs):
        pytest.fail("Admission cannot construct Spotify authentication")

    with monkeypatch.context() as admission:
        admission.setattr("raccoon.routes.require_auth", forbidden)
        admission.setattr("raccoon.spotify.api.SpotifyAPI.__init__", forbidden)
        response = client.post("/api/playlist/target/pair/unarchive", json={"track_uris": [uri(1), uri(1), uri(7)]})
    assert response.status_code == 202
    operation_id = response.json["operation_id"]
    assert move.world.writes == move.factories == []
    row = move.repository.get(operation_id)
    binding = row.payload["history"]
    assert set(binding["revisions"]) == {"target", "archive"}
    worker = OperationWorker(
        move.app, repository=move.repository, handlers=COMMAND_HANDLERS, api_factory=move.factory, heartbeat_interval=0
    )
    assert worker.run_once(operation_id)
    polled = client.get(response.headers["Location"])
    assert polled.status_code == 200
    assert polled.json["operation"]["state"] == "succeeded"
    assert polled.json["operation"]["result"]["unarchived_count"] == 3
    assert len(move.world.writes) == 2
    for resource in ["target", "archive"]:
        entry, receipt_id = HistoryStore().load(move.workspace.id, binding["scope"], resource)
        assert receipt_id == operation_id
        assert entry["states"][entry["current_index"]] == move.world.playlists[resource]["track_uris"]
