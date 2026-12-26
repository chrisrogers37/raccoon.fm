"""The raccoon prepares one run of a routine, or pauses and resumes it. The person's click does it."""

import json

import pytest

from raccoon.models.db import JobExecution, db
from raccoon.services import chat, chat_tools
from raccoon.services.workspace_control import set_workspace_paused
from tests.playlist_setup_fixtures import add_link, add_pair, add_routine
from tests.routes.test_agent_routine_run import _dispatch, _friday
from tests.routes.test_agent_routine_run import worker as worker
from tests.routes.test_chat import answered
from tests.routes.test_chat_confirm import PREPARED, click
from tests.routes.test_chat_confirm import person as person
from tests.routes.test_chat_look_ups import calls, say
from tests.routes.test_chat_look_ups import script as script
from tests.routes.test_owner_routines import browser as browser
from tests.services.test_agent_reorder import PLAYLIST
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.services.test_routine_graph_activation import accept, graph_args, saved

FRIDAY = "Every Friday at 6:00 PM, New York time"


def ask(person, script, tool, routine="routine_1"):
    script.play(calls("list_routines", playlist=None, weekday=None), calls(tool, routine=routine), answered("Ready."))
    return say(person, "my friday routine, please").json


def test_asked_for_a_day_it_hears_of_every_routine_that_runs_on_it(agent, person, script):
    workspace = agent.queued.workspace
    _friday(agent)
    saved(workspace, PLAYLIST, kind="cron", value="0 7 * * *")
    saved(workspace, PLAYLIST, kind="cron", value="0 7 * * *", enabled=False)
    saved(workspace, PLAYLIST, kind="interval", value="every_3d")
    script.play(calls("list_routines", playlist=None, weekday="sat"), answered("One runs in the morning."))
    say(person, "What runs tomorrow?")
    told = script.found()[0]["routines"]
    assert [(row["every"]["kind"], row["on_that_day"]) for row in told] == [
        ("daily", "yes"), ("daily", "yes"), ("interval", "unclear")]
    assert [row["on"] for row in told] == [True, False, True]


def test_a_linked_routine_comes_on_the_day_of_its_first_one(agent, person, script):
    first, second = (saved(agent.queued.workspace, PLAYLIST, kind="cron", value=f"0 7 * * {day}")
                     for day in ("*", "mon"))
    trigger = {"kind": "daily", "time": "07:00", "timezone": "UTC"}
    accept(agent.queued.workspace, {**graph_args((1, [], None), (2, [1], None)), "trigger": trigger},
           {1: first.id, 2: second.id})
    db.session.commit()
    script.play(calls("list_routines", playlist=None, weekday="sat"), answered("Two run."))
    say(person, "What runs tomorrow?")
    told = script.found()[0]["routines"]
    assert [(row["linked"], row["on_that_day"]) for row in told] == [("anchor", "yes"), ("linked", "yes")]
    assert told[1]["every"] == chat_tools.AFTER


def test_one_run_starts_with_the_click_and_leaves_the_schedule_alone(agent, person, script):
    row = _friday(agent)
    before = (row.is_enabled, row.schedule_value, agent.queued.world.rows())
    review = ask(person, script, "prepare_run")["review"]
    assert (review["title"], review["confirm"]) == ("Run now: Shuffle for Morning Mix", "Run it now")
    assert review["playlist"]["name"] == "Morning Mix" and review["wrote"] == []
    assert review["lines"] == ["Order: Newest First", f"Its schedule stays as it is: {FRIDAY}"]
    assert script.found()[1] == PREPARED and "Morning Mix" not in json.dumps(script.sent)
    assert JobExecution.query.count() == 0

    started = click(person, "confirm", review["ref"]).json
    assert (started["status"], started["text"]) == ("started", chat.STARTED)
    job = JobExecution.query.one()
    assert (job.kind, job.schedule_id, job.scheduled_for) == ("schedule_run", row.id, None)
    assert _dispatch(agent, job.id).state == "succeeded"
    db.session.refresh(row)
    assert (row.is_enabled, row.schedule_value) == before[:2] and agent.queued.world.rows() != before[2]
    assert click(person, "confirm", review["ref"]).json == started and JobExecution.query.count() == 1
    # That was no shuffle of the raccoon's own, so there is nothing to put back here.
    script.play(calls("prepare_take_back", playlist=None), answered("That one I can't."))
    assert say(person, "undo that").json["review"] is None and script.found() == [{"error": "cannot_take_back"}]


def test_the_card_names_what_a_run_changes_for_good(agent, person, script):
    row = _friday(agent, enabled=False)
    row.algorithm_name, row.algorithm_params = "BasicShuffle", {}
    db.session.commit()
    agent.pin(1)
    review = ask(person, script, "prepare_run")["review"]
    assert review["lines"] == [
        "Order: Basic", "1 song with a track lock stays in place",
        "Spotify will set Date Added to today for all songs, as with each of its runs", "It stays paused",
    ]
    assert click(person, "confirm", review["ref"]).status_code == 200
    assert _dispatch(agent, JobExecution.query.one().id).state == "succeeded"
    assert set(agent.queued.world.stamps) == {"REPLACED"}


@pytest.mark.parametrize("job_type,params,adding,lines", [
    ("raid", None, True, ["Collects new songs from its sources"]),
    ("raid_and_drip", None, True, ["Collects new songs from its sources", "Adds up to 3 collected songs"]),
    ("drip", {"drip_count": 1}, True, ["Adds up to 1 collected song"]),
    ("drip", None, False, ["Adds no songs: adding is switched off"]),
    ("rotate", {"target_size": 50, "rotation_count": 4}, True, [
        "Swaps up to 4 songs with the archive",
        "If the playlist has more than 50 songs, the extra ones move to the archive instead",
        "1 song with a track lock stays in the playlist",
    ]),
])
def test_the_card_names_the_songs_that_come_and_go(agent, person, script, job_type, params, adding, lines):
    workspace = agent.queued.workspace
    add_link(workspace, enabled=adding, target=PLAYLIST)
    add_pair(workspace, target=PLAYLIST)
    agent.pin(1)
    # Only sources of its own, none that the playlist has saved.
    add_routine(workspace, job_type, ["source1"], params=params, target=PLAYLIST)
    review = ask(person, script, "prepare_run")["review"]
    assert review["lines"] == [*lines, "Its schedule stays as it is: Every day"]


def test_pausing_and_resuming_are_saved_with_the_click(agent, person, script):
    row = _friday(agent)
    for tool, verb, then, enabled, text in (
        ("prepare_pause", "Pause", "It doesn't run until you resume it", False, chat.PAUSED),
        ("prepare_resume", "Resume", "It runs again at its next time, not right now", True, chat.RESUMED),
    ):
        review = ask(person, script, tool)["review"]
        assert (review["title"], review["confirm"]) == (f"{verb}: Shuffle for Morning Mix", f"{verb} it")
        assert review["lines"] == [FRIDAY, then] and row.is_enabled is not enabled
        saved_it = click(person, "confirm", review["ref"]).json
        db.session.refresh(row)
        assert row.is_enabled is enabled
        assert (saved_it["status"], saved_it["text"], saved_it["path"]) == (
            "saved", text, f"/routines?routine_id={row.id}")
        assert click(person, "confirm", review["ref"]).json == saved_it
        # Once more would change nothing.
        assert ask(person, script, tool)["review"] is None and script.found()[1] == {"error": "cannot_switch"}
    assert JobExecution.query.count() == 0


def test_linked_routines_say_what_happens_to_the_others(agent, person, script):
    first, second = saved(agent.queued.workspace, PLAYLIST), saved(agent.queued.workspace, PLAYLIST)
    accept(agent.queued.workspace, graph_args((1, [], None), (2, [1], None)), {1: first.id, 2: second.id})
    db.session.commit()
    others = "The routines linked with it don't run until then either"
    assert ask(person, script, "prepare_pause")["review"]["lines"][2:] == [others]
    assert ask(person, script, "prepare_pause", "routine_2")["review"]["lines"] == [
        "It runs after the routine it is linked to", "It doesn't run until you resume it", others,
    ]
    assert ask(person, script, "prepare_run")["review"]["lines"][-1] == (
        "The routines linked with it don't run this time")
    assert ask(person, script, "prepare_run", "routine_2")["review"] is None
    assert script.found()[1] == {"error": "routine_graph_linked"} and "routine_graph_linked" in chat.CAN_LOOK
    click(person, "confirm", ask(person, script, "prepare_pause")["review"]["ref"])
    assert ask(person, script, "prepare_resume")["review"]["lines"][2:] == [
        "The routines linked with it run again too, unless something else has stopped one of them"]


def test_paused_work_and_an_unknown_routine_prepare_nothing(agent, person, script):
    _friday(agent)
    assert ask(person, script, "prepare_run", "routine_7")["review"] is None
    assert script.found()[1] == {"error": "not_found"}
    set_workspace_paused(db.session, agent.queued.workspace.id, True)
    db.session.commit()
    assert ask(person, script, "prepare_run")["review"] is None
    assert script.found()[1] == {"error": "workspace_paused"} and JobExecution.query.count() == 0


@pytest.mark.parametrize("timing,words", [
    ({"kind": "daily", "time": "00:05", "timezone": "UTC"}, "Every day at 12:05 AM, UTC"),
    ({"kind": "weekly", "weekday": "sun", "time": "12:30", "timezone": "Europe/Berlin"},
     "Every Sunday at 12:30 PM, Berlin time"),
    ({"kind": "interval", "interval": "every_3d", "timezone": None}, "Every 3 days"),
    ({"kind": "advanced", "expression": "0 7 * * mon-fri", "timezone": "America/New_York"},
     "Every weekday at 7:00 AM, New York time"),
    ({"kind": "advanced", "expression": "0 7 1 * *", "timezone": "America/New_York"},
     "Custom timing (0 7 1 * *), New York time"),
    ({"kind": "advanced", "timezone": None}, "Custom timing (not readable), unknown time"),
])
def test_the_time_is_shown_as_people_say_it(timing, words):
    assert chat_tools._every({"timing": timing, "graph_role": None}) == words
