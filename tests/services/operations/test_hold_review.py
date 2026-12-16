"""Historical verification is narrower than an acknowledgement or a fresh order comparison."""

from copy import deepcopy

import pytest

from shuffify.services.operations.hold_review import recorded_order
from tests.services.operations.recovery_faults import after_batches, crash_after_checkpoint, proof_saved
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
