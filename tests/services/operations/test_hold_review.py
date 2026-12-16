"""Historical verification is narrower than an acknowledgement or a fresh order comparison."""

from copy import deepcopy

import pytest

from shuffify.services.operations.hold_review import recorded_order
from tests.services.operations.recovery_faults import (
    after_batches,
    crash_after_checkpoint,
    exhaust_recovery_reads,
    proof_saved,
)
from tests.services.operations.test_routine_commands import routine as rotation  # noqa: F401


@pytest.mark.parametrize("proof", [True, False])
def test_recorded_order_distinguishes_acknowledgement_and_durable_proof(rotation, monkeypatch, proof):  # noqa: F811
    row, _ = rotation.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    saved = crash_after_checkpoint(rotation, row, monkeypatch, proof_saved if proof else after_batches(4))
    for name in ("target", "archive"):
        order = recorded_order(saved, name)
        assert order.verified is proof
        assert order.track_uris == tuple(rotation.world.playlists[name]["track_uris"])
        assert order.snapshot_id == rotation.world.playlists[name]["snapshot_id"]
        assert order.compare(order.snapshot_id, None)["order_matches"] is None

    if proof:
        stale = deepcopy(saved)
        stale["boundaries"]["current"]["verified"]["proof"] = "unrelated"
        assert not recorded_order(stale, "target").verified
    assert recorded_order(saved, "other") is None
    assert recorded_order({**saved, "phase": "compensating"}, "target") is None
    saved["plans"][-1]["desired"]["track_uris"] = ["inconsistent"]
    assert recorded_order(saved, "archive") is None


def test_evidence_never_falls_back_to_an_earlier_plan_or_unrelated_proof(rotation, monkeypatch):  # noqa: F811
    row, _ = rotation.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    saved = crash_after_checkpoint(rotation, row, monkeypatch, after_batches(4))
    saved["boundaries"]["accepted"] = [{"start": 0, "end": 1, "state": "accepted"}]
    latest = saved["plans"][-1]
    latest["batches"][-1]["snapshot_id"] = None
    order = recorded_order(saved, "archive")
    assert order.compare("current", None) == {
        "history": "acknowledged", "version_matches": None, "order_matches": None,
    }
    assert recorded_order({**saved, "compensation": [latest]}, "archive") is None
    latest["batches"][-1]["state"] = "dispatched"
    assert recorded_order(saved, "archive") is None


@pytest.mark.parametrize("lag", ["none", "revision", "items"])
def test_review_of_a_real_held_rotation_rejects_lag(rotation, monkeypatch, lag):  # noqa: F811
    from tests.workspaces import session_values

    row, _ = rotation.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    before = rotation.world.read("target")
    crash_after_checkpoint(rotation, row, monkeypatch, after_batches(4))
    completed = exhaust_recovery_reads(rotation, row, monkeypatch, rotation.run)
    assert completed.state == "needs_attention"
    target = rotation.world.playlists["target"]
    if lag != "none":
        target["track_uris"] = before["track_uris"]
        if lag == "revision":
            target["snapshot_id"] = before["snapshot_id"]

    client = rotation.app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(rotation.workspace))
    api = rotation.factory(rotation.workspace)
    monkeypatch.setattr("shuffify.routes.require_auth", lambda: api)
    response = client.get("/api/playlist/target/operation-review")
    assert len(rotation.world.writes) == 4
    if lag == "none":
        assert response.status_code == 200
        assert response.json["review"]
        assert response.json["evidence"] == {
            "history": "acknowledged", "version_matches": True, "order_matches": True,
        }
    else:
        assert response.status_code == 409
        assert "review" not in response.json


def test_delegated_hold_keeps_a_bare_token_bound_to_the_revision(rotation, monkeypatch):  # noqa: F811
    from sqlalchemy.orm import Session

    from shuffify.models.db import db

    row, _ = rotation.enqueue("rotate", origin="scheduler", params={"target_size": 3, "rotation_count": 1})
    crash_after_checkpoint(rotation, row, monkeypatch, after_batches(4))
    assert exhaust_recovery_reads(rotation, row, monkeypatch, rotation.run).state == "needs_attention"
    args = rotation.workspace.id, "target", rotation.world.playlists["target"]["snapshot_id"]
    review = rotation.repository.attention_review
    with Session(db.engine) as storage:
        token = review(*args, storage=storage, playlist_revision="original")
        assert set(token) == {"version", "issued_at", "signature"}
        assert review(*args, storage=storage, confirmation=token, playlist_revision="edited") is None
        assert review(*args, storage=storage, confirmation=token, playlist_revision="original") is True
    # The caller rolled back the transaction, so the hold must still exist.
    assert review(*args, playlist_revision="original")


def test_move_compares_duplicate_occurrences_and_requires_their_dates():
    from shuffify.services.operations.planner import state_hash
    from shuffify.services.workshop_commit_service import ObservedPlaylist

    desired = {"track_uris": ["repeat", "repeat"], "track_added_at": ["first", "second"]}
    batch = {"state": "acknowledged", "snapshot_id": "old", "after_hash": state_hash(desired)}
    move = {"resource": "target", "kind": "move", "desired": desired, "batches": [batch]}
    document = {"phase": "forward", "plans": [move]}
    order = recorded_order(document, "target")
    changed = ObservedPlaylist("test", ("repeat", "repeat"), ({"added_at": "second"}, {"added_at": "first"}), "")
    assert order.compare("new", changed)["order_matches"] is False
    missing = ObservedPlaylist("test", ("repeat", "repeat"), ({}, {}), "")
    assert order.compare("new", missing)["order_matches"] is None
    assert order.compare("old", missing)["order_matches"] is None
    del desired["track_added_at"]
    batch["after_hash"] = state_hash(desired)
    assert recorded_order(document, "target") is None
