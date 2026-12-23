"""How often a routine reads its playlists completely, when it waits, and how it ends if somebody changes them."""

import runpy
from dataclasses import replace

import pytest

import config
from config import ProdConfig
from raccoon.services.operations.commands.registry import COMMAND_HANDLERS
from raccoon.services.operations.commands.routine_facts import plan_key
from raccoon.services.operations.commands.routines import EXECUTORS, RoutineHandler
from raccoon.services.operations.executors import shuffle
from raccoon.services.operations.journal import DurableJournal
from raccoon.services.operations.repository import PlaylistNeedsReview
from raccoon.services.operations.runtime import ROUTINE_KINDS, OperationRuntime
from raccoon.services.workshop_commit_service import WorkshopCommitService
from tests.services.operations.test_crash_recovery import Crash, expire_lease, uri
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_read_lag import clock as clock
from tests.services.operations.test_routine_commands import routine as routine

BEFORE = [uri(1), uri(2), uri(3)]


class Requests:
    """Log a run's complete reads ("read"), requests for the revision alone ("ask") and writes, each with its playlist.

    `before_read` runs right before complete read number N of the target. `show` can change what one returns.
    """

    def __init__(self, world, monkeypatch):
        self.log, self.world = [], world
        self.before_read, self.show = {}, None
        self.seconds, self.clock = 0, None
        complete, revision = WorkshopCommitService._read_current, OperationRuntime.read_snapshot
        dispatch = world.dispatch

        def read(service, playlist_id, *args, **kwargs):
            self.log.append(("read", playlist_id))
            number = self.log.count(("read", "target"))
            if playlist_id == "target" and number in self.before_read:
                self.before_read[number]()
            observed = complete(service, playlist_id, *args, **kwargs)
            if self.clock is not None:
                self.clock.now += self.seconds
            return self.show(number, observed) if playlist_id == "target" and self.show else observed

        def ask(runtime, playlist_id):
            self.log.append(("ask", playlist_id))
            return revision(runtime, playlist_id)

        def write(method, path, body):
            self.log.append(("write", path.split("/")[2]))
            return dispatch(method, path, body)

        monkeypatch.setattr(WorkshopCommitService, "_read_current", read)
        monkeypatch.setattr(OperationRuntime, "read_snapshot", ask)
        world.dispatch = write

    def count(self, kind):
        return sum(entry[0] == kind for entry in self.log)


@pytest.fixture
def requests(routine, monkeypatch):
    return Requests(routine.world, monkeypatch)


def swapped(rows):
    return (rows[1], rows[0], *rows[2:])


def edit(world):
    """Somebody swaps the first two tracks, which makes a new revision."""
    state = world.playlists["target"]
    state["track_uris"] = list(swapped(state["track_uris"]))
    state["snapshot_id"] = "someone-else"


def as_before_the_edit(observed):
    return replace(observed, tracks=swapped(observed.tracks), track_uris=swapped(observed.track_uris))


def test_a_shuffle_reads_its_playlist_completely_seven_times(routine, requests):
    row, _ = routine.enqueue("shuffle")
    assert routine.run(row).state == "succeeded"
    assert [kind for kind, _ in requests.log] == [
        "read", "read", "read",  # The rows to shuffle, and the state to go back to.
        "ask", "ask",  # Before the step's first change, and before its plan is saved.
        "read", "read", "ask", "write",  # The last look, then the revision once more.
        "read", "read",  # What reached Spotify.
        "ask", "ask",  # Before the records say so, and before the run is reported.
    ]
    assert routine.world.playlists["target"]["track_uris"] == BEFORE[::-1]


@pytest.mark.parametrize("kind", ["raid", "drip", "rotate", "raid_and_drip", "raid_and_shuffle"])
def test_other_routines_read_completely_to_prepare_around_each_write_and_at_the_end(routine, requests, kind):
    row, _ = routine.enqueue(kind, params={"target_size": 3, "rotation_count": 1} if kind == "rotate" else None)
    row = routine.run(row)
    assert row.state == "succeeded"
    journal = row.journal
    seen, expected = set(), 0
    for step in journal["boundaries"]["accepted"]:
        name, plans = step["name"], journal["plans"][step["start"]:step["end"]]
        prepared = journal["runtime"]["prepared"][plan_key(name)]
        seen |= set(step["baselines"])
        # To prepare: every playlist of the step twice, and before that the rows a shuffle orders.
        expected += 2 * len(prepared["before"]) + (name == "shuffle")
        # Around each write: every playlist of the run twice before it, and the written one twice after it.
        expected += sum(2 * len(seen) + 2 for plan in plans if plan["batches"])
        # At the end: every playlist of the step twice. A shuffle takes the read after its last write instead.
        expected += 0 if name == "shuffle" else 2 * len(prepared["desired"])
    assert requests.count("write") == sum(len(plan["batches"]) for plan in journal["plans"]) > 0
    assert requests.count("read") == expected


def test_an_exact_newest_first_shuffle_also_reads_its_dates_again_before_its_first_write(routine, requests):
    size = 101  # Up to a hundred tracks are moved one by one instead.
    routine.world.playlists["target"].update(
        track_uris=[uri(number) for number in range(size)],
        track_added_at=[f"2026-01-01T{number // 60:02d}:{number % 60:02d}:00Z" for number in range(size)],
    )
    row, _ = routine.enqueue("shuffle", origin="scheduler", params={"jitter": 1}, algorithm="NewestFirstShuffle")
    row = routine.run(row)
    assert row.state == "succeeded"
    assert row.journal["runtime"]["prepared"][plan_key("shuffle")]["config"]["exact_order_method"] == "replace"
    assert requests.count("read") == 9  # Two more than any other shuffle.


def test_a_second_attempt_reads_completely_only_what_is_missing(routine, requests, monkeypatch):
    row, _ = routine.enqueue("shuffle")

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(OperationRuntime, "step", crash)  # The rows are saved, the plan is not.
        with pytest.raises(Crash):
            routine.run(row)
    assert requests.count("write") == 0
    requests.log.clear()
    expire_lease(routine.repository, row.id)
    with monkeypatch.context() as patch:
        patch.setattr(DurableJournal, "verify_step", crash)  # The result is saved, but not accepted.
        with pytest.raises(Crash):
            routine.run(row)
    assert (requests.count("read"), requests.count("write")) == (4, 1)
    requests.log.clear()
    expire_lease(routine.repository, row.id)
    assert routine.run(row).state == "succeeded"
    assert requests.log == [("ask", "target")] * 4  # Nothing but its revision.


@pytest.mark.parametrize("restarted", [False, True])
def test_the_result_holds_the_dates_the_rows_got_from_the_write(routine, requests, monkeypatch, restarted):
    dates = [f"2026-02-0{day}T00:00:00Z" for day in (1, 2, 3)]
    write = routine.world.dispatch

    def dispatch(method, path, body):
        response = write(method, path, body)
        routine.world.playlists["target"]["track_added_at"] = dates
        return response

    routine.world.dispatch = dispatch
    row, _ = routine.enqueue("shuffle")
    if restarted:
        def crash(runtime):
            raise Crash

        with monkeypatch.context() as patch:
            patch.setattr(shuffle, "protect_verified_resources", crash)  # After the proof, before the result is saved.
            with pytest.raises(Crash):
                routine.run(row)
        requests.log.clear()
        expire_lease(routine.repository, row.id)
    row = routine.run(row)
    assert row.state == "succeeded"
    (accepted,) = row.journal["boundaries"]["accepted"]
    assert accepted["result"]["after"]["target"]["track_added_at"] == dates
    if restarted:
        assert (requests.count("read"), requests.count("write")) == (2, 0)


# What a change before the first write does to the run, and to the next one. A change that nobody wrote over holds the
# playlist for review only if the last look before the write is the first to see it.
ENDINGS = {
    "a change between the first and the second read": ({2: edit}, 0, "failed", "succeeded"),
    "a change between the second and the third read": ({3: edit}, 0, "starts over", "succeeded"),
    "a change after the third read": ({4: edit}, 0, "needs_attention", "refused"),
    "the old list in the first read": ({}, 1, "failed", "succeeded"),
    "the old list in the first two reads": ({}, 2, "starts over", "succeeded"),
    "the old list in the first three reads": ({}, 3, "needs_attention", "refused"),
}


@pytest.mark.parametrize("case", ENDINGS)
def test_a_change_before_the_first_write_ends_the_run_without_a_write(routine, requests, case):
    edits, old_reads, ending, following = ENDINGS[case]
    requests.before_read = {number: lambda change=change: change(routine.world) for number, change in edits.items()}
    requests.show = lambda number, observed: as_before_the_edit(observed) if number <= old_reads else observed
    row, _ = routine.enqueue("shuffle")
    if ending == "starts over":
        routine.run(row, finished=False)
        assert requests.count("write") == 0
        make_due(routine, row.id)
        assert routine.run(row).state == "succeeded"
    else:
        assert routine.run(row).state == ending
        assert requests.count("write") == 0
    if following == "refused":
        with pytest.raises(PlaylistNeedsReview):
            routine.enqueue("shuffle")
    else:
        after, _ = routine.enqueue("shuffle")
        assert routine.run(after).state == following


# Where a routine checks its playlist by the revision alone, and what such a check has to notice. The ending is the one
# a complete read at the same place leads to.
PLACES = {
    "before the step's first change": ("observe_resource", 0, "failed"),
    "before the plan is saved": ("_freeze", 0, "needs_attention"),
    "right before a batch": ("_before_batch", 0, "needs_attention"),
    "before the records say so": ("verify_step", 1, "needs_attention"),
    "before the run is reported": ("verify_terminal", 1, "needs_attention"),
}


@pytest.mark.parametrize("what", ["another order", "a longer list under the known revision", "a new name", "no access"])
@pytest.mark.parametrize("place", PLACES)
def test_a_change_at_any_check_ends_the_run_as_after_a_complete_read(routine, requests, monkeypatch, place, what):
    method, writes, without_access = PLACES[place]
    original, state = getattr(DurableJournal, method), routine.world.playlists["target"]

    def change_first(journal, *args, **kwargs):
        monkeypatch.setattr(DurableJournal, method, original)
        if what == "another order":
            edit(routine.world)
        elif what == "a longer list under the known revision":
            state["track_uris"].append(uri(9))
        elif what == "a new name":
            state["metadata"]["name"] = "Renamed"
        else:
            # Neither the owner nor the revision changes when a playlist stops being collaborative.
            state["metadata"]["owner"] = {"id": "somebody-else"}
        return original(journal, *args, **kwargs)

    monkeypatch.setattr(DurableJournal, method, change_first)
    row, _ = routine.enqueue("shuffle")
    ending = routine.run(row).state
    assert ending == (without_access if what == "no access" else "needs_attention")
    assert requests.count("write") == writes
    if what == "a longer list under the known revision":
        assert state["track_uris"][-1] == uri(9)


@pytest.mark.parametrize(("kind", "place"), [("shuffle", 2), ("raid", None)])
def test_production_begins_the_last_look_at_least_ten_seconds_after_the_first_complete_read(
    routine, requests, clock, kind, place,
):
    seconds = ProdConfig.SPOTIFY_READ_LAG_SECONDS
    assert seconds >= 10
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = seconds
    ended, began = [], []
    requests.show = lambda number, observed: ended.append(clock.now) or observed
    requests.before_read = {number: lambda: began.append(clock.now) for number in range(1, 20)}
    row, _ = routine.enqueue(kind)
    assert routine.run(row).state == "succeeded"
    last_look = {"shuffle": 4, "raid": 3}[kind]
    assert began[last_look - 1] - ended[0] == seconds
    assert clock.slept == [seconds]
    if place is not None:
        # Between the second read and the third.
        assert (began[place - 1] - ended[0], began[place] - ended[0]) == (0, seconds)


def test_the_environment_cannot_shorten_the_wait_in_production(monkeypatch):
    monkeypatch.setenv("SPOTIFY_READ_LAG_SECONDS", "0")
    assert runpy.run_path(config.__file__)["ProdConfig"].SPOTIFY_READ_LAG_SECONDS >= 10


def test_every_step_waits_before_its_own_last_look(routine, requests, clock):
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = 10
    row, _ = routine.enqueue("raid_and_shuffle")
    assert routine.run(row).state == "succeeded"
    assert clock.slept == [10, 10]


def test_reads_that_take_long_enough_need_no_wait(routine, requests, clock):
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = 10
    requests.clock, requests.seconds = clock, 10
    row, _ = routine.enqueue("shuffle")
    assert routine.run(row).state == "succeeded"
    assert clock.slept == []


@pytest.mark.parametrize("kind", ["shuffle", "raid"])
def test_nothing_is_written_from_a_list_spotify_showed_from_before_a_change(routine, requests, clock, kind):
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = 10
    edit(routine.world)
    changed = list(routine.world.playlists["target"]["track_uris"])
    fresh_at = clock.now + 9
    requests.show = lambda number, observed: observed if clock.now >= fresh_at else as_before_the_edit(observed)
    row, _ = routine.enqueue(kind)
    if kind == "raid":
        assert routine.run(row).state == "needs_attention"
    else:
        routine.run(row, finished=False)
    assert requests.count("write") == 0
    assert routine.world.playlists["target"]["track_uris"] == changed


@pytest.mark.parametrize(("kind", "writes"), [("shuffle", 1), ("rotate", 4)])
def test_a_retry_waits_once_and_from_its_own_start(routine, requests, clock, monkeypatch, kind, writes):
    row, _ = routine.enqueue(kind, params={"target_size": 3, "rotation_count": 1} if kind == "rotate" else None)

    def crash(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(DurableJournal, "resume", crash)  # The plan is saved, nothing is sent.
        with pytest.raises(Crash):
            routine.run(row)
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = 10
    expire_lease(routine.repository, row.id)
    assert routine.run(row).state == "succeeded"
    assert clock.slept == [10]
    assert requests.count("write") == writes


def test_a_preparation_made_in_a_retry_starts_the_time_again(routine, requests, clock, monkeypatch):
    # The retry reads the playlists completely before it prepares its step. The rows it writes from are read later.
    def crash(*args, **kwargs):
        raise Crash

    row, _ = routine.enqueue("raid_and_shuffle")
    with monkeypatch.context() as patch:
        patch.setitem(EXECUTORS, "shuffle", (crash, None))  # The step has begun, its rows are not read.
        with pytest.raises(Crash):
            routine.run(row)
    routine.app.config["SPOTIFY_READ_LAG_SECONDS"] = 10
    requests.clock, requests.seconds = clock, 1
    monkeypatch.setattr(DurableJournal, "_unchanged", staticmethod(lambda *args: None))  # No revision settles anything.
    expire_lease(routine.repository, row.id)
    assert routine.run(row).state == "succeeded"
    assert clock.slept == [9]


def test_only_routines_check_a_playlist_by_its_revision_alone(routine, monkeypatch):
    assert {kind for kind, handler in COMMAND_HANDLERS.items() if isinstance(handler, RoutineHandler)} == ROUTINE_KINDS
    row, _ = routine.enqueue("shuffle")
    lease = routine.repository.claim(operation_id=row.id)
    runtime = OperationRuntime(routine.repository, lease)
    assert runtime.journal.read_lag is runtime.read_lag
    monkeypatch.setattr("raccoon.services.operations.runtime.ROUTINE_KINDS", frozenset())
    assert OperationRuntime(routine.repository, lease).journal.read_lag is None
