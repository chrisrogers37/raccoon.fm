"""Recovery must prove the revision and the ordered rows before a positional write."""

import json
from copy import deepcopy

import pytest

from raccoon.services.operations.journal import DurableJournal, NeedsAttention, OperationDeferred
from raccoon.services.operations.planner import advance, plan
from raccoon.spotify.exceptions import SpotifyWriteUnverifiedError


class Crash(BaseException):
    pass


class MoveWorld:
    def __init__(self):
        self.current = {
            "track_uris": ["x", "x", "a", "b"],
            "track_added_at": ["old-x", "new-x", "a-added", "b-added"],
            "metadata": {},
            "snapshot_id": "initial",
        }
        self.saved = None
        self.writes = []

    def checkpoint(self, document):
        self.saved = json.loads(json.dumps(document))

    def read(self, resource):
        return deepcopy(self.current)

    def dispatch(self, method, path, body):
        assert body["snapshot_id"] == self.current["snapshot_id"]
        self.writes.append(deepcopy(body))
        self.current = {
            **advance(self.current, {"method": method, "path": path, "body": body}),
            "snapshot_id": f"write-{len(self.writes)}",
        }
        return {"snapshot_id": self.current["snapshot_id"]}

    def journal(self, dispatch=None):
        return DurableJournal(
            lambda: self.saved, self.checkpoint, self.read, dispatch or self.dispatch,
            read_snapshot=lambda _: pytest.fail("A snapshot alone cannot prove the rows for a move"),
        )

    def freeze(self, journal):
        journal.ensure_move("target", ["x", "x", "b", "a"], [1, 0, 3, 2], expected_baseline=self.read("target"))


@pytest.mark.parametrize("source", ["our unacknowledged move", "an external identical move"])
def test_identical_result_at_an_unknown_revision_cannot_acknowledge_or_replay(source):
    world = MoveWorld()

    def interrupt(method, path, body):
        if source == "our unacknowledged move":
            world.dispatch(method, path, body)
        raise Crash

    journal = world.journal(interrupt)
    world.freeze(journal)
    with pytest.raises(Crash):
        journal.resume()
    if source == "an external identical move":
        world.current.update(track_added_at=["new-x", "old-x", "a-added", "b-added"], snapshot_id="external")
    writes = deepcopy(world.writes)

    outcome = world.journal().resume()

    assert outcome["state"] == "needs_attention"
    assert outcome["recovery"]["reason"] == "snapshot_ambiguous"
    assert world.writes == writes
    batches = world.saved["plans"][0]["batches"]
    assert [item["state"] for item in batches] == ["dispatched", "prepared"]
    assert batches[0]["snapshot_id"] is None


@pytest.mark.parametrize(
    ("observation", "reason"),
    [
        ("prior revision and prior rows", "unsettled_dispatch"),
        ("prior revision and expected rows", "unsettled_dispatch"),
        ("expected revision and prior rows", "unsettled_dispatch"),
        ("expected rows with a distinct writer's revision", "external_edit"),
        ("changed occurrences under same URIs", "external_edit"),
        ("missing occurrence evidence", "occurrence_identity_unavailable"),
        ("mismatched write-ahead snapshot", "snapshot_ambiguous"),
    ],
)
def test_interrupted_second_move_never_replays_on_incomplete_or_incompatible_evidence(observation, reason):
    world = MoveWorld()
    initial = world.read("target")

    def interrupt_second(*args):
        if world.writes:
            raise Crash
        return world.dispatch(*args)

    journal = world.journal(interrupt_second)
    world.freeze(journal)
    with pytest.raises(Crash):
        journal.resume()
    assert world.saved["plans"][0]["batches"][1]["snapshot_before"] == "write-1"
    world.current["settled"] = True
    match observation:
        case "prior revision and prior rows":
            world.current.update(initial)
        case "prior revision and expected rows":
            world.current["snapshot_id"] = initial["snapshot_id"]
        case "expected revision and prior rows":
            world.current["track_added_at"] = initial["track_added_at"]
        case "expected rows with a distinct writer's revision":
            world.current["snapshot_id"] = "external"
        case "changed occurrences under same URIs":
            world.current["track_added_at"][0] = "foreign-x"
        case "missing occurrence evidence":
            del world.current["track_added_at"]
        case "mismatched write-ahead snapshot":
            world.saved["plans"][0]["batches"][1]["snapshot_before"] = initial["snapshot_id"]

    outcome = world.journal().resume()

    assert outcome["state"] == "needs_attention"
    assert outcome["recovery"]["reason"] == reason
    assert outcome["progress"]["batches_done"] == 1
    assert len(world.writes) == 1


def test_exact_settled_pre_dispatch_occurrences_and_revision_permit_replay():
    world = MoveWorld()

    def interrupt_second(*args):
        if world.writes:
            raise Crash
        return world.dispatch(*args)

    journal = world.journal(interrupt_second)
    world.freeze(journal)
    with pytest.raises(Crash):
        journal.resume()

    # Production's paired reads may lag and do not claim this guarantee.
    world.current["settled"] = True
    assert world.journal().resume()["state"] == "succeeded"
    assert [body["snapshot_id"] for body in world.writes] == ["initial", "write-1"]
    assert world.current["track_added_at"] == ["new-x", "old-x", "b-added", "a-added"]


def test_preflight_never_dispatches_next_move_under_a_previous_snapshot():
    world = MoveWorld()

    def first_response_with_lagging_reads(*args):
        response = world.dispatch(*args)
        world.current["snapshot_id"] = "initial"
        return response

    journal = world.journal(first_response_with_lagging_reads)
    world.freeze(journal)
    with pytest.raises(OperationDeferred):
        journal.resume()

    assert len(world.writes) == 1
    batches = world.saved["plans"][0]["batches"]
    assert batches[0]["snapshot_id"] == "write-1"
    assert batches[1]["state"] == "prepared"


def test_matching_occurrences_cannot_rebind_a_frozen_action_to_a_different_revision():
    world = MoveWorld()
    world.freeze(world.journal())
    world.current["snapshot_id"] = "external"

    with pytest.raises(NeedsAttention, match="prepared_intent_changed"):
        world.freeze(world.journal())

    assert world.saved["resources"]["target"]["snapshot_id"] == "initial"
    assert world.writes == []


@pytest.mark.parametrize("response_snapshot", [None, "initial"])
def test_a_move_response_without_a_new_snapshot_does_not_acknowledge(response_snapshot):
    world = MoveWorld()

    def invalid_response(*args):
        world.dispatch(*args)
        return {"snapshot_id": response_snapshot}

    journal = world.journal(invalid_response)
    world.freeze(journal)
    with pytest.raises(SpotifyWriteUnverifiedError):
        journal.resume()
    assert world.journal().resume()["recovery"]["reason"] == "snapshot_ambiguous"
    assert len(world.writes) == 1
    assert world.saved["plans"][0]["batches"][0]["state"] == "dispatched"


@pytest.mark.parametrize("state", ["prepared", "rejected", "dispatched", "acknowledged"])
def test_legacy_move_journal_without_frozen_occurrences_is_retained_for_review(state):
    world = MoveWorld()
    legacy = {"track_uris": ["x", "x", "a", "b"], "metadata": {}}
    desired, batches = plan("move", "target", legacy, uris=legacy["track_uris"], sources=[1, 0, 2, 3])
    batches[0].update(state=state, snapshot_before="initial", snapshot_id="ack")
    world.saved = {
        "version": 1, "resources": {"target": {"baseline": legacy, "snapshot_id": "initial"}},
        "plans": [{"id": 0, "kind": "move", "resource": "target", "baseline": legacy,
                   "desired": desired, "batches": batches}],
    }

    outcome = world.journal().resume()

    assert outcome["recovery"]["reason"] == "occurrence_identity_unavailable"
    assert world.writes == []
    assert world.saved["plans"][0]["batches"] == batches
    assert world.saved["resources"]["target"]["baseline"] == legacy
