"""The raccoon prepares to take back its own last shuffle. The person's click starts that too."""

import json
from datetime import datetime, timezone

import pytest

from raccoon.models.agent_grant import AgentHistory
from raccoon.models.db import JobExecution, db
from raccoon.services import chat
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_chat import answered
from tests.routes.test_chat_confirm import PREPARED, click, prepare
from tests.routes.test_chat_confirm import person as person
from tests.routes.test_chat_look_ups import calls, say
from tests.routes.test_chat_look_ups import script as script
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_routines import browser as browser
from tests.services.test_agent_reorder import PLAYLIST
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued


def shuffled(agent, person, script):
    """One shuffle of the raccoon's, through to the new order."""
    ref = prepare(person, script).json["review"]["ref"]
    assert click(person, "confirm", ref).status_code == 200
    job = JobExecution.query.order_by(JobExecution.id.desc()).first()
    assert _dispatch(agent, job.id).state == "succeeded"
    return ref


def take_back(person, script, playlist=None, **said):
    script.play(calls("prepare_take_back", playlist=playlist), answered("It is ready there."))
    return say(person, "take that back", **said).json


@pytest.mark.parametrize("way", ["moved", "slow", "anew"])
def test_the_last_shuffle_is_taken_back_with_a_click(agent, person, script, monkeypatch, way):
    if way == "slow":
        monkeypatch.setattr("raccoon.services.live_action_context_service._MANY_REQUESTS", 1)
    elif way == "anew":
        # As above the limit for moves.
        monkeypatch.setattr("raccoon.services.workshop_save_plan.positional_save_fits_budget", lambda *_a, **_k: False)
    world = agent.queued.world
    before = list(world.uris)
    rows = sorted(world.rows())
    shuffled(agent, person, script)
    after = world.rows()
    assert world.uris != before and sorted(world.rows()) == rows

    review = take_back(person, script)["review"]
    ref = review.pop("ref")
    assert review.pop("expires_at").endswith("Z") and review == {
        "title": "Take back the shuffle of Morning Mix", "wrote": [], "confirm": "Put the old order back", "path": None,
        "playlist": {"name": "Morning Mix", "image_url": None,
                     "spotify_url": f"https://open.spotify.com/playlist/{PLAYLIST}"},
        "lines": ["The same 5 songs, in the order from before the shuffle", *{
            "moved": ["Date Added stays the same"],
            "slow": ["Date Added stays the same", "This can take a few minutes"],
            "anew": ["Spotify will set Date Added to today for all of them, and the old dates can't be brought back"],
        }[way], "If the playlist changes before you press the button, nothing happens"],
    }
    assert script.found() == [PREPARED] and world.rows() == after
    assert not any(private in json.dumps(script.sent) for private in ("Morning Mix", ref, "5 songs"))

    started = click(person, "confirm", ref).json
    assert (started["status"], started["text"]) == ("started", chat.STARTED)
    job = JobExecution.query.filter_by(kind="undo").one()
    assert _dispatch(agent, job.id).state == "succeeded"
    # What the card says about the songs and about their dates.
    assert world.uris == before
    # Two of the five are copies of one song, and a saved version doesn't tell copies apart.
    assert set(world.stamps) == {"REPLACED"} if way == "anew" else sorted(world.rows()) == rows
    assert click(person, "confirm", ref).json == started and JobExecution.query.count() == 2
    assert take_back(person, script)["review"] is None and script.found() == [{"error": "cannot_take_back"}]


def test_two_shuffles_are_taken_back_one_after_the_other(agent, person, script, monkeypatch):
    orders = [list(agent.queued.world.uris)]
    for _ in range(2):
        shuffled(agent, person, script)
        orders.append(list(agent.queued.world.uris))
        # Another order each time: the pretend shuffle turns the list around, so move one song first.
        monkeypatch.setattr("raccoon.shuffle_algorithms.basic.random.shuffle", lambda rows: rows.insert(0, rows.pop()))
    assert orders[0] != orders[1] != orders[2]
    for order in (orders[1], orders[0]):
        ref = take_back(person, script, "this_playlist", here={"playlist_id": PLAYLIST})["review"]["ref"]
        assert click(person, "confirm", ref).status_code == 200
        _dispatch(agent, JobExecution.query.order_by(JobExecution.id.desc()).first().id)
        assert agent.queued.world.uris == order


@pytest.mark.parametrize("change", ["added", "order"])
def test_a_playlist_that_has_changed_since_stays_as_it_is(agent, person, script, change):
    world = agent.queued.world

    def by_hand():
        if change == "added":
            world.uris.append(f"spotify:track:{'z' * 22}")
            world.stamps.append(world.stamps[0])
        else:
            world.uris.reverse()
        world.revision += 1

    shuffled(agent, person, script)
    ref = take_back(person, script)["review"]["ref"]
    by_hand()
    rows, jobs = world.rows(), JobExecution.query.count()
    refused = click(person, "confirm", ref)
    assert (refused.status_code, refused.json["error_code"]) == (409, "review_changed")
    assert take_back(person, script)["review"] is None and script.found() == [{"error": "cannot_take_back"}]
    assert world.rows() == rows and JobExecution.query.count() == jobs


def test_without_a_name_it_is_the_last_change_and_never_an_older_one(agent, person, script):
    assert take_back(person, script)["review"] is None and script.found() == [{"error": "cannot_take_back"}]
    ref = shuffled(agent, person, script)
    # Still on its way: the last change counts, even if there is no way back from it yet.
    assert click(person, "confirm", prepare(person, script).json["review"]["ref"]).status_code == 200
    assert take_back(person, script)["review"] is None and script.found() == [{"error": "playlist_busy"}]
    _dispatch(agent, JobExecution.query.order_by(JobExecution.id.desc()).first().id)
    # Something else was started last, such as a routine.
    last = AgentHistory.query.filter_by(tool="apply_preview").order_by(AgentHistory.id.desc()).first()
    job = JobExecution.query.order_by(JobExecution.id.desc()).first()
    job.kind = "schedule_run"
    db.session.commit()
    assert last.run_ref and take_back(person, script)["review"] is None
    assert script.found() == [{"error": "cannot_take_back"}] and click(person, "cancel", ref).status_code == 409


@pytest.mark.parametrize("last", ["failed", "rolled_back", "needs_attention", "taken back"])
def test_without_a_name_an_older_shuffle_is_not_meant(agent, person, script, last):
    """Two shuffles, and nothing to take back from the second one. The first one still has a way back, by its name."""
    shuffled(agent, person, script)
    if last == "taken back":
        shuffled(agent, person, script)
        assert click(person, "confirm", take_back(person, script)["review"]["ref"]).status_code == 200
        _dispatch(agent, JobExecution.query.filter_by(kind="undo").one().id)
    else:
        assert click(person, "confirm", prepare(person, script).json["review"]["ref"]).status_code == 200
        job = JobExecution.query.order_by(JobExecution.id.desc()).first()
        job.state, job.status, job.completed_at = last, "failed", datetime.now(timezone.utc)
        # Somebody has looked at the one that stopped, so it doesn't keep the playlist from other changes.
        job.journal = {"runtime": {"acknowledgements": {PLAYLIST: True}}}
        db.session.commit()
    assert take_back(person, script)["review"] is None and script.found() == [{"error": "cannot_take_back"}]
    assert take_back(person, script, "this_playlist", here={"playlist_id": PLAYLIST})["review"] is not None


def test_a_shuffle_from_elsewhere_is_not_the_raccoons_to_take_back(agent, person, script):
    agent.queued.world.uris.reverse()
    agent.queued.world.revision += 1
    assert take_back(person, script, "this_playlist", here={"playlist_id": PLAYLIST})["review"] is None
    assert script.found() == [{"error": "cannot_take_back"}]


def test_a_shuffle_and_its_way_back_are_not_prepared_together(agent, person, script):
    shuffled(agent, person, script)
    back, forth = (calls("prepare_take_back", playlist=None),
                   calls("prepare_shuffle", playlist="this_playlist", method=None))
    script.play(back, forth, back, answered("One is ready."))
    answer = say(person, "both", here={"playlist_id": PLAYLIST}).json
    assert answer["review"]["confirm"] == "Put the old order back"
    assert script.found() == [PREPARED, {"error": "one_at_a_time"}, {"error": "one_at_a_time"}]
