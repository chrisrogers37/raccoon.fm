"""The raccoon prepares a new routine, or changes one that only shuffles. The person's click saves it."""

import json

import pytest

from raccoon.models.db import JobExecution, Schedule, db
from raccoon.services import chat, chat_said, chat_tools, routine_policy
from raccoon.services.workspace_control import set_workspace_paused
from tests.playlist_setup_fixtures import add_link, add_routine
from tests.routes.test_agent_routine_run import _friday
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

HERE = {"here": {"playlist_id": PLAYLIST}}
SIX, SEVEN = (f"Every Friday at {hour}:00 PM, New York time" for hour in (6, 7))
AT_SEVEN = "At what time exactly, 7:00 AM or 7:00 PM?"
ON_ITS_OWN = "It starts on its own from then on, until you pause it"


def new(person, script, *said, when="fri", time="19:00", method=None, another=None, **changes):
    script.play(calls("prepare_routine", playlist="this_playlist", when=when, time=time, method=method,
                      another=another), answered("Ready."))
    return say(person, *(said or ["shuffle this one every friday at 7 pm"]), **HERE, **changes).json


def change(person, script, said, when=None, time=None, method=None, **changes):
    script.play(calls("list_routines", playlist=None, weekday=None),
                calls("prepare_change", routine="routine_1", when=when, time=time, method=method), answered("Ready."))
    return say(person, said, **changes).json


def test_a_new_routine_is_saved_with_the_click_and_only_once(agent, person, script):
    review = new(person, script)["review"]
    ref = review.pop("ref")
    assert review.pop("expires_at").endswith("Z") and review == {
        "title": "Shuffle Morning Mix every Friday", "wrote": [], "confirm": "Save this routine", "path": None,
        "playlist": {"name": "Morning Mix", "image_url": None,
                     "spotify_url": f"https://open.spotify.com/playlist/{PLAYLIST}"},
        "lines": [SEVEN, "Basic", chat_tools.NEW_DATES, ON_ITS_OWN],
    }
    assert script.found() == [PREPARED] and Schedule.query.count() == 0
    assert not any(private in json.dumps(script.sent) for private in ("Morning Mix", ref))

    saved_it = click(person, "confirm", ref).json
    row = Schedule.query.one()
    assert (saved_it["status"], saved_it["text"], saved_it["path"]) == (
        "saved", chat.SAVED, f"/routines?routine_id={row.id}")
    assert (row.job_type, row.schedule_value, row.timezone, row.is_enabled, row.algorithm_name) == (
        "shuffle", "0 19 * * fri", "America/New_York", True, "BasicShuffle")
    assert click(person, "confirm", ref).json == saved_it
    assert Schedule.query.count() == 1 and JobExecution.query.count() == 0


@pytest.mark.parametrize("said,when,time,question", [
    ("every friday at 7", "fri", "07:00", AT_SEVEN),
    ("every friday at 7", "fri", "19:00", AT_SEVEN),
    ("every friday at 7", "fri", None, AT_SEVEN),
    ("every friday in the morning", "fri", "09:00", chat_said.WHAT_TIME),
    ("at 7 pm", None, "19:00", chat_said.WHICH_DAY),
    ("tomorrow at 7 pm", "sat", "19:00", chat_said.WHICH_DAY),
    ("every week", "mon", "09:00", chat_said.DAY_AND_TIME),
    ("jeden Freitag um 19 Uhr", "fri", "19:00", chat_said.WHICH_DAY),
])
def test_what_was_not_said_is_asked_and_never_filled_in(agent, person, script, said, when, time, question):
    asked = new(person, script, f"shuffle this one {said}", when=when, time=time)
    assert (asked["text"], asked["review"], asked["path"]) == (question, None, None)
    # The question is the server's own, so the model is not asked for words.
    assert len(script.sent) == 1 and Schedule.query.count() == 0


@pytest.mark.parametrize("when,time,error", [
    ("every_3d", "19:00", "no_time_of_day"), ("weekend", "19:00", "invalid_input"), ("fri", "24:00", "invalid_input"),
])
def test_what_no_routine_can_do_is_refused(agent, person, script, when, time, error):
    assert new(person, script, "every 3 days or every friday at 7 pm", when=when, time=time)["review"] is None
    assert script.found() == [{"error": error}] and (error == "invalid_input" or error in chat.CAN_LOOK)


@pytest.mark.parametrize("first,question,answer,when,line", [
    ("every friday at 7", AT_SEVEN, "evening", "fri", SEVEN),
    ("every friday", chat_said.WHAT_TIME, "7 pm", "fri", SEVEN),
    ("at 7 pm", chat_said.WHICH_DAY, "friday", "fri", SEVEN),
    ("every week", chat_said.DAY_AND_TIME, "Weekdays, seven in the evening", "weekdays",
     "Every weekday at 7:00 PM, New York time"),
])
def test_the_next_message_completes_it(agent, person, script, first, question, answer, when, line):
    said = f"shuffle this one {first}", {"from": "raccoon", "text": question}, answer
    review = new(person, script, *said, when=when)["review"]
    assert review["lines"][0] == line and review["title"].endswith(line[1:].split(" at ")[0])
    click(person, "confirm", review["ref"])
    assert Schedule.query.one().schedule_value == f"0 19 * * {'mon-fri' if when == 'weekdays' else when}"


def test_a_wish_without_a_playlist_a_day_or_a_time_gets_there_in_three_messages(agent, person, script, monkeypatch):
    library = [{"id": PLAYLIST, "name": "Morning Mix", "owner": {"id": "alice"}, "items": {"total": 5}}]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: library)
    find = calls("find_playlist", name="morning mix")
    given = {"playlist": "playlist_1", "method": None, "another": None}
    said = ["Shuffle a playlist every week", {"from": "raccoon", "text": "Which one?"}, "morning mix"]
    script.play(find, calls("prepare_routine", when=None, time=None, **given))
    assert say(person, *said).json["text"] == chat_said.DAY_AND_TIME
    script.play(find, calls("prepare_routine", when="fri", time="19:00", **given), answered("Ready."))
    said += [{"from": "raccoon", "text": chat_said.DAY_AND_TIME}, "friday 7 pm"]
    assert say(person, *said).json["review"]["lines"][0] == SEVEN


def test_the_same_question_never_comes_twice_in_a_row(agent, person, script):
    said = ["shuffle this one every friday um 7", {"from": "raccoon", "text": AT_SEVEN}, "abends"]
    stuck = new(person, script, *said)
    assert stuck["review"] is None and stuck["text"] == (
        "I can't make out the time. You can set it yourself with \"Create routine\" on the Routines page.")
    assert stuck["path"] == f"/playlist/{PLAYLIST}/routines/new?origin=routines"
    said += [{"from": "raccoon", "text": stuck["text"]}, "19:00"]
    assert new(person, script, *said)["review"]["lines"][0] == SEVEN


def test_an_answer_that_leaves_half_open_gets_the_other_question(agent, person, script):
    said = ["shuffle this one every friday", {"from": "raccoon", "text": chat_said.WHAT_TIME}, "7"]
    assert new(person, script, *said)["text"] == AT_SEVEN


def test_a_day_in_the_playlists_name_is_none(agent, person, script, monkeypatch):
    library = [{"id": PLAYLIST, "name": "Friday Vibes", "owner": {"id": "alice"}, "items": {"total": 5}}]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: library)
    script.play(calls("find_playlist", name="friday vibes"),
                calls("prepare_routine", playlist="playlist_1", when="fri", time="19:00", method=None, another=None))
    assert say(person, "shuffle friday vibes at 7 pm").json["text"] == chat_said.WHICH_DAY


def test_what_was_said_for_the_last_routine_does_not_count_for_the_next(agent, person, script):
    said = "shuffle that one every friday at 7 pm", {"from": "raccoon", "text": chat.SAVED}, "and this one too"
    assert new(person, script, *said)["text"] == chat_said.DAY_AND_TIME


@pytest.mark.parametrize("zone,words", [("Europe/Berlin", "Berlin time"), ("UTC", "UTC")])
def test_the_time_zone_is_the_browsers_and_stands_on_the_card(agent, person, script, zone, words):
    review = new(person, script, time_zone=zone)["review"]
    assert review["lines"][0] == f"Every Friday at 7:00 PM, {words}"
    click(person, "confirm", review["ref"])
    assert Schedule.query.one().timezone == zone


def test_an_interval_says_that_it_has_no_time_of_day(agent, person, script):
    review = new(person, script, "shuffle this one every 3 days", when="every_3d", time=None)["review"]
    assert review["title"] == "Shuffle Morning Mix every 3 days"
    assert review["lines"][:2] == ["Every 3 days", chat_tools.NO_TIME_OF_DAY]
    click(person, "confirm", review["ref"])
    assert Schedule.query.one().schedule_value == "every_3d"


@pytest.mark.parametrize("kind", ["shuffle", "raid_and_shuffle"])
def test_a_second_one_only_if_the_person_wants_it(agent, person, script, kind):
    add_link(agent.queued.workspace, target=PLAYLIST)
    add_routine(agent.queued.workspace, kind, ["source1"], target=PLAYLIST)
    assert new(person, script)["review"] is None
    found, = script.found()
    assert found["error"] == "existing_routine" and [row["routine"] for row in found["routines"]] == ["routine_1"]
    review = new(person, script, another="yes")["review"]
    assert "It comes on top of the one that is there: Every day" in review["lines"]
    click(person, "confirm", review["ref"])
    assert Schedule.query.count() == 2


@pytest.mark.parametrize("enabled", [True, False])
def test_a_change_shows_before_and_after_and_keeps_the_rest(agent, person, script, enabled):
    row = _friday(agent, enabled=enabled)
    review = change(person, script, "make it 7 pm instead", time="19:00", time_zone="Europe/Berlin")["review"]
    assert (review["title"], review["confirm"]) == ("Change: Shuffle for Morning Mix", "Save this routine")
    assert review["lines"][:2] == [f"Until now: {SIX}, Newest First", f"From then on: {SEVEN}, Newest First"]
    assert review["lines"][2] == routine_policy.NEWEST_FIRST_NOTICE
    assert ("It stays paused" in review["lines"]) is not enabled
    assert row.schedule_value == "0 18 * * fri" and script.found()[1] == PREPARED

    saved_it = click(person, "confirm", review["ref"]).json
    db.session.refresh(row)
    assert (saved_it["status"], saved_it["text"]) == ("saved", chat.SAVED)
    assert (row.schedule_value, row.timezone, row.is_enabled, row.algorithm_name, row.algorithm_params) == (
        "0 19 * * fri", "America/New_York", enabled, "NewestFirstShuffle", {"jitter": 1})


def test_a_change_of_the_day_or_the_shuffle_keeps_the_time(agent, person, script):
    row = _friday(agent)
    review = change(person, script, "every saturday, please, and basic", when="sat", method="Basic")["review"]
    assert review["lines"][:3] == [
        f"Until now: {SIX}, Newest First", "From then on: Every Saturday at 6:00 PM, New York time, Basic",
        chat_tools.NEW_DATES,
    ]
    click(person, "confirm", review["ref"])
    db.session.refresh(row)
    assert (row.schedule_value, row.algorithm_name, row.algorithm_params) == ("0 18 * * sat", "BasicShuffle", {})


def test_a_day_instead_of_an_interval_keeps_the_routines_own_zone(agent, person, script):
    row = _friday(agent)
    row.schedule_type, row.schedule_value, row.timezone = "interval", "every_12h", "UTC"
    db.session.commit()
    review = change(person, script, "every friday at 7 pm", when="fri", time="19:00")["review"]
    assert review["lines"][:2] == [
        "Until now: Every 12 hours, Newest First", "From then on: Every Friday at 7:00 PM, UTC, Newest First"]


@pytest.mark.parametrize("said,given,error", [
    ("make it 6 pm", {"time": "18:00"}, "cannot_save"),
    ("newest first, please", {"method": "Newest First"}, "cannot_save"),
    ("change it", {}, "invalid_input"),
])
def test_a_change_that_is_not_clear_or_changes_nothing(agent, person, script, said, given, error):
    _friday(agent)
    assert change(person, script, said, **given)["review"] is None and script.found()[1] == {"error": error}


def test_a_shuffle_that_no_longer_exists_gives_way_to_another(agent, person, script):
    row = _friday(agent)
    row.algorithm_name, row.algorithm_params = "RetiredShuffle", {}
    db.session.commit()
    review = change(person, script, "make it basic", method="Basic")["review"]
    assert review["lines"][:2] == [f"Until now: {SIX}, a shuffle that is gone", f"From then on: {SIX}, Basic"]


@pytest.mark.parametrize("said,given,question,what", [
    ("move it to 8:00", {"time": "20:00"}, "At what time exactly, 8:00 AM or 8:00 PM?", "the time"),
    ("move it to tomorrow", {"when": "sat"}, chat_said.WHICH_DAY, "the day"),
])
def test_a_change_asks_too_and_then_names_the_page(agent, person, script, said, given, question, what):
    row = _friday(agent)
    assert change(person, script, said, **given)["text"] == question
    stuck = change(person, script, said, **given, messages=[
        {"from": "person", "text": said}, {"from": "raccoon", "text": question}, {"from": "person", "text": "hmm"}])
    assert (stuck["text"], stuck["path"]) == (
        f"I can't make out {what}. You can change it yourself on the Routines page.", f"/routines?routine_id={row.id}")


def test_only_a_routine_of_its_own_that_only_shuffles_can_change(agent, person, script):
    more = add_routine(agent.queued.workspace, "raid_and_shuffle", ["source1"], target=PLAYLIST)
    assert change(person, script, "make it 7 pm", time="19:00")["review"] is None
    assert script.found()[1] == {"error": "does_more"} and "does_more" in chat.CAN_LOOK
    db.session.delete(more)
    first, second = saved(agent.queued.workspace, PLAYLIST), saved(agent.queued.workspace, PLAYLIST)
    accept(agent.queued.workspace, graph_args((1, [], None), (2, [1], None)), {1: first.id, 2: second.id})
    db.session.commit()
    assert change(person, script, "make it 7 pm", time="19:00")["review"] is None
    assert script.found()[1] == {"error": "routine_graph_linked"}


@pytest.mark.parametrize("limit,words", [
    ("MAX_PER_WORKSPACE", "You can save up to 1 routines. Delete a routine to free a slot."),
    ("MAX_PER_TARGET", "This playlist can have up to 1 routines across all users."),
])
def test_a_limit_is_told_in_the_words_of_the_routines_page(agent, person, script, monkeypatch, limit, words):
    monkeypatch.setattr(routine_policy, limit, 1)
    add_link(agent.queued.workspace, target=PLAYLIST)
    add_routine(agent.queued.workspace, "drip", target=PLAYLIST)
    assert new(person, script)["review"] is None
    assert script.found() == [{"error": "cannot_save", "tell": words}]


def test_while_all_work_is_paused_no_routine_is_prepared(agent, person, script):
    set_workspace_paused(db.session, agent.queued.workspace.id, True)
    db.session.commit()
    assert new(person, script)["review"] is None and script.found() == [{"error": "workspace_paused"}]
    script.play(calls("find_playlist", name="morning"), answered("All work is paused."))
    say(person, "shuffle my morning mix every friday at 7 pm")
    assert script.found() == [{"error": "workspace_paused"}]
