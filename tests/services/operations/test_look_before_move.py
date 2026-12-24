"""One look before each move is enough if it shows exactly the expected rows. Anything else is read completely first."""

from copy import deepcopy

import pytest

from raccoon.services.operations.journal import (
    READ_DEFERRAL_LIMIT,
    DurableJournal,
    OperationDeferred,
    ReadRetryExhausted,
)
from raccoon.services.operations.planner import advance
from raccoon.spotify.deadline import SpotifyDeadlineError
from raccoon.spotify.exceptions import SpotifyReadTransientError
from tests.services.operations.test_crash_recovery import Crash, World, uri
from tests.services.operations.test_snapshot_lag import make_due

# Two copies of the first song. Three moves turn this into the wanted order.
ROWS = [(uri(1), "2026-01-01"), (uri(1), "2026-01-02"), (uri(2), "2026-01-03"), (uri(3), "2026-01-04"),
        (uri(4), "2026-01-05"), (uri(5), "2026-01-06")]
SOURCES = [5, 4, 3, 0, 1, 2]
WANTED = [ROWS[source] for source in SOURCES]
ONE_LOOK_EACH = ["read", "look", "move", "look", "move", "look", "move", "read"]


def version(rows, snapshot):
    return {"track_uris": [track for track, _ in rows], "track_added_at": [date for _, date in rows],
            "metadata": {"name": "Target"}, "snapshot_id": snapshot}


class LookWorld(World):
    """One playlist with dated rows and all its versions. `log` lists every look, every complete read and every move."""

    def __init__(self, *, by_position=True):
        super().__init__()
        self.versions, self.moves, self.log = [version(ROWS, "snapshot-0")], [], []
        self.by_position = by_position  # Otherwise Spotify finds the rows in the revision that the move names.
        self.shown = {}  # What the look before a move shows instead of the playlist, by the number of moves before it.
        self.after_look = {}  # What happens to the playlist right after that look.

    @property
    def rows(self):
        return list(zip(self.versions[-1]["track_uris"], self.versions[-1]["track_added_at"]))

    def edit(self, rows):
        self.versions.append(version(rows, f"someone-else-{len(self.versions)}"))

    def read(self, resource):
        self.log.append("read")
        self.point("read")
        return deepcopy(self.versions[-1])

    def look(self, resource):
        self.log.append("look")
        self.point("look")
        shown = self.shown.pop(len(self.moves), lambda versions: versions[-1])(self.versions)
        if isinstance(shown, Exception):
            raise shown
        self.after_look.pop(len(self.moves), lambda: None)()
        return deepcopy(shown)

    def dispatch(self, method, path, body):
        self.point("move.before")
        self.log.append("move")
        self.moves.append(body)
        if self.by_position:
            after = advance(self.versions[-1], {"method": method, "path": path, "body": body})
        else:
            named = next(known for known in self.versions if known["snapshot_id"] == body["snapshot_id"])
            old = list(zip(named["track_uris"], named["track_added_at"]))
            start = body["range_start"]
            block, anchor = old[start:start + body["range_length"]], (old + [None])[body["insert_before"]]
            rest = [row for row in self.rows if row not in block]
            place = rest.index(anchor) if anchor in rest else len(rest)
            after = version(rest[:place] + [row for row in block if row in self.rows] + rest[place:], None)
        self.versions.append({**after, "snapshot_id": f"snapshot-{len(self.versions)}"})
        self.point("move.applied")
        return {"snapshot_id": self.versions[-1]["snapshot_id"]}

    def run(self):
        """Start the save, or go on with it as a new worker does."""
        journal = DurableJournal(lambda: deepcopy(self.saved), self.checkpoint, self.read, self.dispatch,
                                 read_once=self.look)
        if not journal.doc["plans"]:
            journal.ensure_move("target", [track for track, _ in WANTED], SOURCES, expected_baseline=self.versions[0])
            self.log.clear()
        return journal.resume()

    def states(self):
        return [batch["state"] for plan in (self.saved or {}).get("plans", []) for batch in plan["batches"]]


def test_a_look_that_shows_the_expected_rows_is_the_only_one_before_a_move():
    world = LookWorld()
    assert world.run()["state"] == "succeeded"
    assert world.rows == WANTED
    assert world.log == ONE_LOOK_EACH
    assert [move["snapshot_id"] for move in world.moves] == ["snapshot-0", "snapshot-1", "snapshot-2"]


def but(**changes):
    return lambda versions: {**versions[-1], **changes}


def one_page_behind(versions):
    new, old = versions[-1], versions[-2]
    return {**new, **{field: new[field][:3] + old[field][3:] for field in ("track_uris", "track_added_at")}}


@pytest.mark.parametrize("shown", [
    pytest.param(lambda versions: versions[-2], id="the rows and the revision before the last move"),
    pytest.param(lambda versions: {**versions[-2], "snapshot_id": versions[-1]["snapshot_id"]},
                 id="the rows before the last move under its revision"),
    pytest.param(lambda versions: {**versions[-1], "snapshot_id": versions[-2]["snapshot_id"]},
                 id="the expected rows under the revision before"),
    pytest.param(one_page_behind, id="one page from before the last move"),
    pytest.param(but(snapshot_id="someone-else"), id="the expected rows under an unknown revision"),
    pytest.param(but(track_added_at=[date for _, date in ROWS]), id="the dates of other copies"),
    pytest.param(but(track_added_at=[None] * 6), id="no dates"),
    pytest.param(but(metadata={"name": "Renamed"}), id="another name"),
    pytest.param(lambda versions: None, id="a playlist that changes during the look"),
])
@pytest.mark.parametrize("sent", [1, 2])
def test_any_other_look_is_followed_by_a_complete_read_that_decides(shown, sent):
    world = LookWorld()
    world.shown[sent] = shown
    assert world.run()["state"] == "succeeded"
    assert world.rows == WANTED
    second_look = 2 * sent + 1
    assert world.log == [*ONE_LOOK_EACH[:second_look + 1], "read", *ONE_LOOK_EACH[second_look + 1:]]


# None of them lets a move end at the expected list or at one that the run has already left.
EDITS = {
    "another row on top": lambda rows: [ROWS[2], *(row for row in rows if row != ROWS[2])],
    "two copies swapped": lambda rows: [{ROWS[0]: ROWS[1], ROWS[1]: ROWS[0]}.get(row, row) for row in rows],
    "a row added on top": lambda rows: [(uri(9), "2026-02-01"), *rows],
    "a row taken out": lambda rows: [row for row in rows if row != ROWS[2]],
}


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
@pytest.mark.parametrize("sent", [0, 1, 2])
@pytest.mark.parametrize("by_position", [True, False], ids=["by position", "by the named revision"])
def test_a_change_between_the_look_and_the_move_stops_the_run_at_the_next_read(edit, sent, by_position):
    """Nobody can prevent this move, whatever it takes along. The run finds the change before it sends another one."""
    world = LookWorld(by_position=by_position)
    world.after_look[sent] = lambda: world.edit(edit(world.rows))
    outcome = world.run()
    assert (outcome["state"], outcome["recovery"]["reason"]) == ("needs_attention", "external_edit")
    assert len(world.moves) == sent + 1
    assert world.log[-1] == "read"


@pytest.mark.parametrize("sent", [0, 1, 2])
def test_a_change_that_the_move_turns_into_an_earlier_list_ends_the_run_after_its_waits(sent):
    """The move puts back on top what somebody has just dragged to the end. That looks as if Spotify still showed the
    list from before, so the run looks again and again, but it sends nothing more."""
    world = LookWorld()
    world.after_look[sent] = lambda: world.edit([*(row for row in world.rows if row != ROWS[0]), ROWS[0]])
    for _ in range(READ_DEFERRAL_LIMIT - 1):
        with pytest.raises(OperationDeferred):
            world.run()
        make_due(world)
    with pytest.raises(ReadRetryExhausted):
        world.run()
    assert len(world.moves) == sent + 1


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
@pytest.mark.parametrize("sent", [0, 1, 2])
def test_a_change_that_the_look_shows_stops_the_run_before_the_move(edit, sent):
    world = LookWorld()
    world.shown[sent] = lambda versions: world.edit(edit(world.rows)) or versions[-1]
    outcome = world.run()
    assert (outcome["state"], outcome["recovery"]["reason"]) == ("needs_attention", "external_edit")
    assert len(world.moves) == sent
    assert world.log[-2:] == ["look", "read"]


@pytest.mark.parametrize("failure", [
    SpotifyReadTransientError("Spotify did not answer the look"), SpotifyDeadlineError("The attempt has no time left"),
], ids=["no answer", "no time left"])
@pytest.mark.parametrize("sent", [0, 1, 2])
def test_a_look_that_fails_waits_and_repeats_no_move(failure, sent):
    world = LookWorld()
    world.shown[sent] = lambda versions: failure
    with pytest.raises(OperationDeferred):
        world.run()
    assert world.states() == ["acknowledged"] * sent + ["prepared"] * (3 - sent)
    make_due(world)
    assert world.run()["state"] == "succeeded"
    assert world.rows == WANTED
    assert len(world.moves) == 3


def test_a_stop_at_any_point_repeats_no_move_and_keeps_every_row():
    probe = LookWorld()
    assert probe.run()["state"] == "succeeded"
    for cut in range(1, len(probe.trace) + 1):
        world = LookWorld()
        world.cut = cut
        with pytest.raises(Crash):
            world.run()
        world.cut = None
        unanswered, sent = "dispatched" in world.states(), len(world.moves)
        outcome = world.run()
        case = (cut, probe.trace[cut - 1], outcome["recovery"])
        assert sorted(world.rows) == sorted(ROWS), case
        if unanswered:
            # Nothing proves whether Spotify carried it out. The run sends nothing more.
            assert (outcome["state"], len(world.moves)) == ("needs_attention", sent), case
        else:
            assert (outcome["state"], world.rows, world.moves) == ("succeeded", WANTED, probe.moves), case
