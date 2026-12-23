"""A routine asks for a playlist's revision alone where a complete read already found its list, and reads it completely
as long as anything is left to write."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

from raccoon.services.operations.journal import DurableJournal, NeedsAttention, OperationDeferred, ReadRetryExhausted
from raccoon.spotify.deadline import SpotifyDeadlineError
from tests.services.operations.test_composite_journal import accept
from tests.services.operations.test_crash_recovery import Crash, World, uri
from tests.services.operations.test_move_recovery import MoveWorld
from tests.services.operations.test_snapshot_lag import make_due

BASELINE = [uri(index) for index in range(150)]
DESIRED = [uri(1000 + index) for index in range(150)]
STAGES = ("observe", "plan", "send", "verify", "finish")


class RoutineWorld(World):
    """Log what a run asks Spotify for: "wait", "read" (a complete read), "ask" (the revision alone) and its writes."""

    def __init__(self, tracks=BASELINE):
        super().__init__(tracks)
        self.playlists["archive"] = {**deepcopy(self.playlists["target"]), "snapshot_id": "archive-0"}
        self.log = []
        self.shown = {}  # What the request for the revision still shows, by playlist.

    def read(self, resource):
        self.log.append("read " + resource)
        return super().read(resource)

    def ask(self, resource):
        self.log.append("ask " + resource)
        state = self.playlists[resource]
        return {"snapshot_id": state["snapshot_id"], "track_count": len(state["track_uris"]),
                "metadata": deepcopy(state["metadata"]), **self.shown.get(resource, {})}

    def dispatch(self, method, path, body):
        self.log.append(method)
        return super().dispatch(method, path, body)

    def journal(self, *, routine=True):
        lag = SimpleNamespace(wait=lambda resources: self.log.append("wait " + " ".join(sorted(resources))))
        return DurableJournal(lambda: deepcopy(self.saved), self.checkpoint, self.read, self.dispatch,
                              read_snapshot=self.ask, read_lag=lag if routine else None)

    def change(self, what, resource="target"):
        """Somebody else's change. Every new list makes a new revision, but Spotify can show it under the last one."""
        state = self.playlists[resource]
        rows = state["track_uris"]
        if what == "name":
            state["metadata"]["name"] = "Renamed"
        elif what == "longer list under the known revision":
            rows.append(uri(9999))
        else:
            rows[0], rows[1] = rows[1], rows[0]
            if what != "order under the known revision":
                state["snapshot_id"] = "someone-else"


def begin(world, *others, routine=True):
    """Freeze what a routine's preparation read, and open its step."""
    frozen = {resource: world.read(resource) for resource in sorted(("target", *others))}
    journal = world.journal(routine=routine)
    journal.begin_step("shuffle")
    world.log.clear()
    return journal, frozen


def run(world, journal, frozen, stage):
    """Take one stage of a step and return what the run learned, the way its handler does."""
    if stage == "observe":
        for resource, baseline in frozen.items():
            journal.observe_resource(resource, expected_baseline=baseline)
    elif stage == "plan":
        journal.ensure_replace("target", DESIRED, expected_baseline=frozen["target"])
    elif stage == "send":
        return journal.resume()["state"]
    elif stage == "verify":
        accept(world, journal, "shuffle")
    else:
        return journal.verify_terminal()["state"]


def needs_attention(world, journal, frozen, stage):
    try:
        return run(world, journal, frozen, stage) == "needs_attention"
    except NeedsAttention:
        return True


def fail_with(error):
    def read(resource):
        raise error

    return read


def show_as_before(world, before):
    """Spotify still shows the revision and the list from before the write, to every reader."""
    world.playlists["target"] = {**deepcopy(before), "settled": False}


def requests_by_stage(*, routine):
    world = RoutineWorld()
    journal, frozen = begin(world, routine=routine)
    requests = {}
    for stage in STAGES:
        run(world, journal, frozen, stage)
        requests[stage], world.log = world.log, []
    assert world.playlists["target"]["track_uris"] == DESIRED
    return requests


def test_a_routine_reads_completely_only_before_its_first_write_and_after_its_last():
    assert requests_by_stage(routine=True) == {
        "observe": ["ask target"],
        "plan": ["ask target"],
        "send": ["wait target", "read target", "ask target", "PUT", "ask target", "POST", "read target"],
        "verify": ["ask target"],
        "finish": ["ask target"],
    }


def test_every_other_command_reads_as_often_as_it_checks():
    assert requests_by_stage(routine=False) == {
        "observe": ["read target"],
        "plan": ["read target"],
        "send": ["read target", "ask target", "PUT", "ask target", "POST", "read target"],
        "verify": ["read target"],
        "finish": ["read target"],
    }


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("what", ["order", "longer list under the known revision", "name"])
def test_a_change_between_two_checks_is_noticed_and_never_written_over(what, stage):
    world = RoutineWorld()
    journal, frozen = begin(world)
    for earlier in STAGES[:STAGES.index(stage)]:
        run(world, journal, frozen, earlier)
    world.change(what)
    changed, writes = deepcopy(world.playlists["target"]), deepcopy(world.writes)
    assert needs_attention(world, journal, frozen, stage)
    assert (world.playlists["target"], world.writes) == (changed, writes)


@pytest.mark.parametrize("resource", ["archive", "target"])
def test_the_last_look_finds_another_order_under_the_known_revision(resource):
    world = RoutineWorld()
    journal, frozen = begin(world, "archive")
    world.change("order under the known revision", resource)
    run(world, journal, frozen, "observe")
    run(world, journal, frozen, "plan")
    assert needs_attention(world, journal, frozen, "send")
    assert world.writes == []


def test_every_playlist_is_read_completely_before_each_write_of_a_step():
    world = RoutineWorld()
    journal, frozen = begin(world, "archive")
    run(world, journal, frozen, "observe")
    journal.freeze_add("target", [uri(5000)], expected_baseline=frozen["target"])
    world.log.clear()
    assert journal.resume()["state"] == "succeeded"
    assert world.log == ["wait archive target", "read archive", "read target", "ask target", "POST",
                         "ask archive", "read target"]
    world.change("order under the known revision", "archive")
    journal.freeze_add("target", [uri(5001)])
    writes = len(world.writes)
    assert journal.resume()["state"] == "needs_attention"
    assert len(world.writes) == writes


def test_an_answer_to_a_write_does_not_prove_the_list():
    world = RoutineWorld()
    journal, frozen = begin(world)
    run(world, journal, frozen, "observe")
    run(world, journal, frozen, "plan")
    original = journal.dispatch

    def dispatch(method, path, body):
        response = original(method, path, body)
        if method == "POST":
            world.change("order under the known revision")  # Spotify confirms the last batch, but keeps another order.
        return response

    journal.dispatch = dispatch
    assert needs_attention(world, journal, frozen, "send")


@pytest.mark.parametrize("answer", ["lost", "saved"])
def test_a_retry_after_a_send_reads_completely_while_spotify_shows_the_old_revision(answer):
    world = RoutineWorld()
    journal, frozen = begin(world)
    run(world, journal, frozen, "observe")
    run(world, journal, frozen, "plan")
    before, original, ack = deepcopy(world.playlists["target"]), journal.dispatch, journal._ack
    proofs = []

    def dispatch(method, path, body):
        proofs.append(world.saved["complete_reads"].get("target"))
        response = original(method, path, body)
        if answer == "lost" and method == "POST":
            raise Crash
        return response

    def acknowledge(step, item, response, **kwargs):
        ack(step, item, response, **kwargs)
        if item["method"] == "POST":
            raise Crash

    journal.dispatch, journal._ack = dispatch, acknowledge
    with pytest.raises(Crash):
        journal.resume()
    assert proofs == [None, None]  # Gone from the saved journal before either batch left.

    show_as_before(world, before)
    world.log.clear()
    writes = deepcopy(world.writes)
    with pytest.raises(OperationDeferred):  # A lagging read, so it waits and looks again.
        world.journal().resume()
    assert "read target" in world.log
    assert world.writes == writes


def test_a_list_that_ends_as_it_began_is_still_read_completely_after_its_writes():
    world = RoutineWorld()
    journal, frozen = begin(world)
    run(world, journal, frozen, "observe")
    journal.freeze_remove("target", BASELINE[-1:], expected_baseline=frozen["target"])
    journal.freeze_add("target", BASELINE[-1:])
    before, ack = deepcopy(world.playlists["target"]), journal._ack

    def acknowledge(step, item, response, **kwargs):
        ack(step, item, response, **kwargs)
        if item["method"] == "POST":
            raise Crash

    journal._ack = acknowledge
    with pytest.raises(Crash):
        journal.resume()
    show_as_before(world, before)
    world.log.clear()
    world.journal().resume()
    assert "read target" in world.log


def test_a_retry_after_the_proof_asks_for_the_revision_alone():
    world = RoutineWorld()
    journal, frozen = begin(world)
    for stage in STAGES[:3]:
        run(world, journal, frozen, stage)
    world.log.clear()
    assert world.journal().resume()["state"] == "succeeded"
    assert world.log == ["ask target"]


def test_a_journal_without_the_proof_is_read_completely():
    world = RoutineWorld()
    journal, frozen = begin(world)
    for stage in STAGES[:3]:
        run(world, journal, frozen, stage)
    del world.saved["complete_reads"]
    world.log.clear()
    assert world.journal().resume()["state"] == "succeeded"
    assert world.log == ["read target"]


@pytest.mark.parametrize("case", ["another list", "the same list again", "an answer with the old revision"])
def test_a_proof_kept_across_a_write_is_not_used(case):
    # A worker that does not know the proof sends without removing it.
    world = RoutineWorld()
    journal, frozen = begin(world)
    run(world, journal, frozen, "observe")
    before, kept = deepcopy(world.playlists["target"]), deepcopy(world.saved["complete_reads"])
    if case == "the same list again":
        journal.freeze_remove("target", BASELINE[-1:], expected_baseline=frozen["target"])
        journal.freeze_add("target", BASELINE[-1:])
    else:
        journal.freeze_replace("target", DESIRED[:50], expected_baseline=frozen["target"])
    assert journal.resume()["state"] == "succeeded"
    world.saved["complete_reads"] = kept
    if case == "an answer with the old revision":
        world.saved["plans"][-1]["batches"][-1]["snapshot_id"] = before["snapshot_id"]
    show_as_before(world, before)
    world.log.clear()
    try:
        world.journal().resume()
    except OperationDeferred:
        pass
    assert world.log == ["read target"]


def test_the_small_request_and_the_complete_read_after_it_share_one_retry_budget():
    expiries = {}
    for routine in (True, False):
        world = RoutineWorld()
        journal, frozen = begin(world, routine=routine)
        for stage in STAGES[:3]:
            run(world, journal, frozen, stage)
        world.change("order")
        world.read = fail_with(SpotifyDeadlineError("The complete read does not fit"))
        for attempt in (1, 2, 3):
            with pytest.raises((OperationDeferred, ReadRetryExhausted)):
                world.journal(routine=routine).resume()
            expiries.setdefault(routine, []).append(world.saved["read_retry"]["deadline_expiries"])
            make_due(world)
        assert world.saved["read_retry"]["exhausted"]
    assert expiries[True] == expiries[False] == [1, 2, 3]


@pytest.mark.parametrize("failing", ["the wait", "the read"])
def test_the_wait_and_the_read_after_it_share_one_retry_budget(failing):
    world = RoutineWorld()
    journal, frozen = begin(world, "archive")
    run(world, journal, frozen, "observe")
    run(world, journal, frozen, "plan")
    fail = fail_with(SpotifyDeadlineError("The attempt has no time left"))
    if failing == "the read":
        world.read = fail
    for attempt in (1, 2, 3):
        journal = world.journal()
        if failing == "the wait":
            journal.read_lag.wait = fail
        with pytest.raises((OperationDeferred, ReadRetryExhausted)):
            journal.resume()
        budget = world.saved["read_retry"]
        assert (budget["key"], budget["deadline_expiries"]) == ("forward:resource:archive", attempt)
        make_due(world)
    assert budget["exhausted"] and world.writes == []


def test_a_playlist_found_unchanged_by_its_revision_releases_the_retry_budget():
    world = RoutineWorld()
    journal, frozen = begin(world)
    for stage in STAGES[:3]:
        run(world, journal, frozen, stage)
    world.shown["target"], read = {"snapshot_id": "not settled yet"}, world.read
    world.read = fail_with(SpotifyDeadlineError("The complete read does not fit"))
    with pytest.raises(OperationDeferred):
        world.journal().resume()
    make_due(world)
    world.shown.clear()
    world.read = read
    assert world.journal().resume()["state"] == "succeeded"
    assert "read_retry" not in world.saved


@pytest.mark.parametrize("shown", ["old", "new"])
def test_a_read_that_lags_our_write_is_no_proof_for_the_next_check(shown):
    world = RoutineWorld()
    journal, frozen = begin(world)
    run(world, journal, frozen, "observe")
    run(world, journal, frozen, "plan")
    old = world.playlists["target"]["snapshot_id"]
    world.lag_reads, world.lag_resources = 1, {"target"}  # The next complete read shows the new list, old revision.
    assert run(world, journal, frozen, "send") == "succeeded"
    assert journal.proved_observation("target") is None
    if shown == "old":
        world.shown["target"] = {"snapshot_id": old}
    world.log.clear()
    journal.verify_step("shuffle")
    assert "read target" in world.log


def test_undo_reads_as_often_as_for_every_other_command():
    logs = []
    for routine in (True, False):
        world = RoutineWorld()
        journal, frozen = begin(world, "archive", routine=routine)
        for stage in STAGES[:3]:
            run(world, journal, frozen, stage)
        world.log.clear()
        assert journal.compensate()["state"] == "rolled_back"
        assert world.playlists["target"]["track_uris"] == BASELINE
        assert journal.resume()["state"] == "rolled_back"  # A restart after the last answer looks again.
        logs.append(world.log)
    assert logs[0] == logs[1]


def test_single_moves_are_never_judged_by_the_revision_alone():
    world = MoveWorld()
    journal = world.journal()  # Fails on any request for the revision alone.
    journal.read_lag = SimpleNamespace(wait=lambda resources: None)
    journal.begin_step("shuffle")
    frozen = world.read("target")
    journal.observe_resource("target", expected_baseline=frozen, occurrences=True)
    journal.ensure_move("target", ["x", "x", "b", "a"], [1, 0, 3, 2], expected_baseline=frozen)
    assert journal.resume()["state"] == "succeeded"
    accept(world, journal, "shuffle")
    assert journal.verify_terminal()["state"] == "succeeded"
