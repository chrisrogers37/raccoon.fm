"""Reconstruct old action boundaries offline, without granting acknowledgement."""

from copy import deepcopy

import pytest

from shuffify.services.operations.executors.resources import recover_verification_boundary
from shuffify.services.operations.journal import DurableJournal
from tests.services.operations.recovery_faults import after_batches, crash_after_checkpoint
from tests.services.operations.test_dismiss_commands import inbox  # noqa: F401
from tests.services.operations.test_finalizer_commands import cleanup  # noqa: F401
from tests.services.operations.test_routine_commands import routine  # noqa: F401
from tests.services.operations.test_unarchive_command import move  # noqa: F401


def recover(document):
    def forbidden(*args, **kwargs):
        pytest.fail("Boundary recovery must not checkpoint or contact Spotify")

    journal = DurableJournal(
        lambda: document, forbidden, forbidden, forbidden,
        settle_resource=forbidden, read_metadata=forbidden, read_snapshot=forbidden,
    )
    recover_verification_boundary(journal)
    return journal


def check_caller(saved, name, key):
    # Pin the old wire names independently of the current command constants.
    current = saved["boundaries"]["current"]
    assert current["name"] == name
    assert saved["runtime"]["prepared"][key]["actions"]
    expected = deepcopy(saved)
    del current["verification_end"]
    saved["boundaries"]["revision"] -= 1
    journal = recover(saved)
    assert journal.doc == expected
    assert journal._verifying()
    assert "verification_end" not in current

    saved["runtime"]["prepared"][key]["version"] = 2
    assert recover(saved).doc["boundaries"] == saved["boundaries"]


@pytest.mark.parametrize("name,count,key", [
    ("raid", 1, "routine.raid.plan.v1"),
    ("rotate", 4, "routine.rotate.plan.v1"),
    ("drip", 2, "routine.drip.plan.v1"),
])
def test_routine_journals(routine, monkeypatch, name, count, key):  # noqa: F811
    params = {"target_size": 3, "rotation_count": 1} if name == "rotate" else {}
    row, _ = routine.enqueue(name, params=params)
    saved = crash_after_checkpoint(routine, row, monkeypatch, after_batches(count))
    check_caller(saved, name, key)


@pytest.mark.parametrize("kind,name", [
    ("raids", "finalize_raids"), ("append", "archive_append"), ("restore", "finalize_restore"),
])
def test_finalizer_journals(cleanup, monkeypatch, kind, name):  # noqa: F811
    saved = crash_after_checkpoint(
        cleanup, cleanup.enqueue_cleanup(kind), monkeypatch, after_batches(1), run=cleanup.run_cleanup,
    )
    check_caller(saved, name, "finalizer.plan.v1")


def test_unarchive_journal(move, monkeypatch):  # noqa: F811
    saved = crash_after_checkpoint(move, move.enqueue_move(), monkeypatch, after_batches(2), run=move.run_move)
    check_caller(saved, "unarchive", "unarchive.plan.v1")


def test_dismissal_journal(inbox, monkeypatch):  # noqa: F811
    saved = crash_after_checkpoint(
        inbox, inbox.enqueue_dismiss(), monkeypatch, after_batches(1), run=inbox.run_dismiss,
    )
    check_caller(saved, "dismiss_cleanup", "dismiss.cleanup.v1")


@pytest.fixture
def legacy():
    values = [f"track-{i}" for i in range(101)]
    actions = [
        {"kind": "add", "resource": "target", "track_uris": values, "position": 0},
        {"kind": "remove", "resource": "collection", "track_uris": values},
    ]

    # Pin the historical wire shape independently of today's planner.
    def batch(method, path, **body):
        return {"method": method, "path": path, "body": body, "state": "acknowledged"}

    plans = [
        {"kind": "add", "resource": "previous"},  # Outside the active step.
        {"kind": "add", "resource": "target", "intent": deepcopy(actions[0]), "batches": [
            batch("POST", "/playlists/target/items", uris=values[:100], position=0),
            batch("POST", "/playlists/target/items", uris=values[100:], position=100),
        ]},
        {"kind": "remove", "resource": "collection", "intent": deepcopy(actions[1]), "batches": [
            batch("DELETE", "/playlists/collection/items", items=[{"uri": uri} for uri in values[:100]]),
            batch("DELETE", "/playlists/collection/items", items=[{"uri": values[100]}]),
        ]},
    ]
    return {
        "boundaries": {"current": {"name": "drip", "start": 1}, "revision": 7},
        "runtime": {"prepared": {"routine.drip.plan.v1": {"actions": actions}}},
        "plans": plans, "phase": "forward",
    }


def test_multiple_batches_count_as_one_action_and_acknowledgements_still_gate_verification(legacy):
    legacy["plans"][-1]["batches"][-1]["state"] = "dispatched"
    journal = recover(legacy)
    assert journal.doc["boundaries"]["current"]["verification_end"] == 3
    assert journal.doc["plans"] == legacy["plans"]
    assert not journal._verifying()
    journal.doc["plans"][-1]["batches"][-1]["state"] = "acknowledged"
    assert journal._verifying()
    assert recover(journal.doc).doc == journal.doc


def test_shuffle_cannot_supply_a_boundary_even_with_a_matching_action_list(legacy):
    legacy["boundaries"]["current"]["name"] = "shuffle"
    prepared = legacy["runtime"]["prepared"]
    prepared["routine.shuffle.plan.v1"] = prepared["routine.drip.plan.v1"]
    assert recover(legacy).doc["boundaries"] == legacy["boundaries"]


def test_remove_guard_must_match_every_batch(legacy):
    actions = legacy["runtime"]["prepared"]["routine.drip.plan.v1"]["actions"]
    actions[1]["snapshot_bound"] = True
    first, second = legacy["plans"][2]["batches"]
    first["snapshot_bound"] = True
    assert recover(legacy).doc["boundaries"] == legacy["boundaries"]
    second["snapshot_bound"] = True
    assert recover(legacy)._verifying()
    actions[1]["snapshot_bound"] = 1
    assert recover(legacy).doc["boundaries"] == legacy["boundaries"]
    actions[1]["snapshot_bound"] = True
    actions[0]["snapshot_bound"] = True
    for batch in legacy["plans"][1]["batches"]:
        batch["snapshot_bound"] = True
    assert recover(legacy).doc["boundaries"] == legacy["boundaries"]


@pytest.mark.parametrize("change", [
    pytest.param(lambda d: d.update(phase="compensating"), id="compensation"),
    pytest.param(lambda d: d.update(phase=None), id="invalid-phase"),
    pytest.param(lambda d: d.pop("plans"), id="missing-plans"),
    pytest.param(lambda d: d["boundaries"].pop("revision"), id="missing-revision"),
    pytest.param(lambda d: d["boundaries"]["current"].update(name="other"), id="unknown-step"),
    pytest.param(lambda d: d["boundaries"]["current"].update(name=[]), id="invalid-step"),
    pytest.param(lambda d: d["boundaries"]["current"].update(start=-2), id="negative-offset"),
    pytest.param(lambda d: d["boundaries"]["current"].update(start=4), id="past-end"),
    pytest.param(lambda d: d["boundaries"]["current"].update(start=True), id="boolean-offset"),
    pytest.param(lambda d: d["boundaries"]["current"].update(verification_end=4), id="explicit-end"),
    pytest.param(lambda d: d["runtime"]["prepared"].clear(), id="missing-key"),
    pytest.param(lambda d: d["runtime"].update(prepared=None), id="malformed-preparation"),
    pytest.param(lambda d: d["runtime"]["prepared"]["routine.drip.plan.v1"].update(actions=[]), id="no-actions"),
    pytest.param(lambda d: d["plans"].pop(), id="prefix"),
    pytest.param(lambda d: d["plans"].append(d["plans"][-1]), id="extra-plan"),
    pytest.param(lambda d: d["plans"].insert(1, d["plans"].pop()), id="reordered-actions"),
    pytest.param(lambda d: d["plans"][1].update(resource="other"), id="plan-resource"),
    pytest.param(lambda d: d["plans"][1].update(intent=None), id="missing-intent"),
    pytest.param(lambda d: d["plans"][1]["intent"].update(unrecognized=True), id="extra-intent-field"),
    pytest.param(lambda d: d["plans"][1]["intent"].update(position=False), id="false-is-not-zero"),
    pytest.param(lambda d: d["plans"][1]["intent"].update(position=None), id="append-instead-of-prepend"),
    pytest.param(lambda d: d["plans"][1]["intent"].update(resource="other"), id="intent-resource"),
    pytest.param(lambda d: d["plans"][1]["intent"]["track_uris"].reverse(), id="reordered-tracks"),
    pytest.param(lambda d: d["plans"][1]["intent"].pop("track_uris"), id="missing-tracks"),
    pytest.param(lambda d: d["plans"][2]["batches"][0].update(snapshot_bound=True), id="different-guard"),
    pytest.param(lambda d: d["plans"][1]["batches"].pop(), id="batch-missing"),
    pytest.param(lambda d: d["plans"][2]["batches"].reverse(), id="batch-reordered"),
    pytest.param(lambda d: d["plans"][1]["batches"][0]["body"].update(position=False), id="batch-false"),
    pytest.param(lambda d: d["plans"][2]["batches"][1].update(method="POST"), id="batch-method"),
    pytest.param(lambda d: d["plans"][1]["batches"][1].update(path="/playlists/other/items"), id="batch-path"),
    pytest.param(lambda d: d["plans"][2]["batches"][1].update(body={}), id="batch-payload"),
])
def test_only_an_exact_forward_match_can_fill_a_missing_end(legacy, change):
    change(legacy)
    before = DurableJournal._document(legacy)
    assert recover(legacy).doc == before


@pytest.mark.parametrize("invalid", [
    {"kind": "unknown"}, {"resource": ""}, {"track_uris": []}, {"track_uris": [None]},
    {"position": False}, {"position": -1}, {"position": 0.0},
])
def test_identically_malformed_actions_and_intents_are_not_evidence(legacy, invalid):
    legacy["runtime"]["prepared"]["routine.drip.plan.v1"]["actions"][0].update(invalid)
    legacy["plans"][1]["intent"].update(invalid)
    legacy["plans"][1].update({k: v for k, v in invalid.items() if k in ("resource", "kind")})
    assert recover(legacy).doc["boundaries"] == legacy["boundaries"]
