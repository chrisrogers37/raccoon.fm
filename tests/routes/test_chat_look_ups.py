"""The raccoon looks things up. The model reads numbers, times and states, and the page gets the names."""

import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from raccoon.enums import JobType
from raccoon.models.agent_grant import AgentGrant, AgentHistory
from raccoon.models.db import Workspace, db
from raccoon.routes import chat as chat_route
from raccoon.schemas.owner.controls import AccountStatus
from raccoon.schemas.owner.routines import LatestResults, RoutinePage, RunStatus
from raccoon.services import agent_grants, agent_playlist_targets, chat, chat_model, chat_tools
from raccoon.services.executors import JobExecutorService
from tests.paths import api_path
from tests.playlist_setup_fixtures import PLAYLISTS, SetupSpotify, add_routine
from tests.routes.test_agent_connections import sign_in
from tests.routes.test_chat import ON, Provider, answered, spent
from tests.workspaces import break_connection

ZONE = "America/New_York"
SPOTIFY = {**PLAYLISTS, "run1": {"name": "Running 2025"}, "run2": {"name": "Running Hard"}}
FORBIDDEN = ("apply_preview", "cancel_preview", "get_preview", "record_starter_visit", "preview_playlist_shuffle",
             "manage_connection_create", "start_account_change", "list_library", "get_workshop", "run", "__init__", "")


def calls(tool, /, **arguments):
    """An answer in which the model asks for one look-up."""
    return answered(output=[
        {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "opaque"},
        {"type": "function_call", "id": "fc_1", "call_id": f"call_{tool}", "name": tool,
         "arguments": json.dumps(arguments)},
    ])


class Script(Provider):
    """The model's side, answering one after the other and with the last one from then on."""

    def play(self, *answers):
        self.sent.clear()
        self.timeouts.clear()
        self.answers = list(answers)

    def post(self, url, **request):
        self.next = 200, self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        return super().post(url, **request)

    def found(self):
        """What the look-ups of this turn told the model."""
        return [json.loads(item["output"]) for item in self.sent[-1][1]["input"]
                if item.get("type") == "function_call_output"]


@pytest.fixture
def script(monkeypatch):
    stand_in = Script()
    monkeypatch.setattr(chat_model.requests, "post", stand_in.post)
    return stand_in


@pytest.fixture
def person(db_app):
    client, workspace_id, _ = sign_in(db_app)
    db_app.config.update(
        ON, PUBLIC_ORIGIN="https://raccoon.example.test", CHAT_SUBJECTS=frozenset({"google-owner-a"}),
    )
    api = SetupSpotify(owner="owner-a", playlists=SPOTIFY)
    with db_app.app_context(), patch.object(JobExecutorService, "_get_spotify_api", return_value=api):
        client.workspace, client.api = db.session.get(Workspace, workspace_id), api
        yield client


def say(client, *messages, **changes):
    messages = [message if isinstance(message, dict) else {"from": "person", "text": message} for message in messages]
    body = {"messages": messages, "time_zone": ZONE, **changes}
    return client.post(api_path("/chat"), json=body, headers={"Origin": "https://raccoon.example.test"})


def test_a_playlist_is_found_by_its_name_and_its_routines_come_without_it(person, script):
    routine = add_routine(person.workspace, "raid_and_shuffle", ["ext1"], enabled=False)
    add_routine(person.workspace, "drip", target="mine1")
    script.play(calls("find_playlist", name="mORNING mix"), calls("list_routines", playlist="playlist_1", weekday=None),
                calls("get_routine", routine="routine_1"), answered("It collects and shuffles."))
    response = say(person, "what does my mORNING mix do?")
    assert response.json["text"] == "It collects and shuffles." and response.json["choices"] is None
    shown = {
        "routine": "routine_1", "does": "Collect and shuffle", "on": False, "state": "needs_attention", "shuffle": None,
        "every": {"kind": "interval", "weekday": None, "time": None, "interval": "daily", "expression": None,
                  "timezone": None},
        "next_run": None, "linked": None, "blocked": None,
    }
    assert script.found() == [{"found": "playlist_1"}, {"routines": [shown]}, shown]
    sent = json.dumps([body for _, body in script.sent])
    for private in ("Morning Mix", '"target"', "ext1", "img.invalid", "open.spotify.com", str(routine.id) + ","):
        assert private not in sent.replace(str(person.workspace.id) + ",", ""), private


def test_what_the_model_said_before_a_look_up_goes_back_with_the_result(person, script):
    script.play(calls("account_state"), answered("All good."))
    say(person, "is everything all right?")
    first, second = (body for _, body in script.sent)
    assert second["input"][:-3] == first["input"]
    reasoning, call, found = second["input"][-3:]
    assert reasoning["encrypted_content"] == "opaque" and call["name"] == "account_state"
    assert found["call_id"] == call["call_id"] == "call_account_state"
    assert (first["parallel_tool_calls"], first["tool_choice"]) == (False, "auto")
    assert first["tools"] == chat_tools.DEFINITIONS
    assert script.found() == [{
        "spotify": "connected", "paused": False, "setup": "ready", "routines_switched_on": 0, "waiting": 0,
        "running": 0,
    }]


def test_with_several_playlists_the_page_shows_them_and_the_model_learns_only_that(person, script):
    add_routine(person.workspace, "shuffle", target="run2")
    script.play(calls("find_playlist", name="running"), answered("Which one do you mean?"))
    answer = say(person, "what about running?").json
    assert answer["choices"]["kind"] == "playlist"
    options = answer["choices"]["options"]
    assert [{key: value for key, value in option.items() if key != "ref"} for option in options] == [
        {"name": name, "image_url": f"https://img.invalid/{key}.jpg", "detail": "3 songs",
         "spotify_url": f"https://open.spotify.com/playlist/{key}"}
        for key, name in (("run1", "Running 2025"), ("run2", "Running Hard"))
    ]
    assert script.found() == [{"several": chat_tools.SEVERAL}]
    refs = [option["ref"] for option in options]
    assert not any(word in json.dumps(script.sent) for word in ("2025", "Hard", "songs\"", *refs))

    before = [{"from": "person", "text": "what about running?"}, {"from": "raccoon", "text": "Which one?"}]
    script.play(calls("list_routines", playlist="playlist_1", weekday=None), answered("It is shuffled every day."))
    say(person, *before, {"from": "person", "picked": refs[1]})
    assert script.sent[0][1]["input"][-1] == {"role": "user", "content": "(I picked playlist_1 on the page.)"}
    assert [row["does"] for row in script.found()[0]["routines"]] == ["Shuffle"]

    # A question after that still knows the playlist, as long as the choice is not too old.
    script.play(calls("list_routines", playlist="playlist_1", weekday=None), answered("Every day."))
    for ref, words in ((refs[1], "playlist_1"), ("too-old", "one of the playlists")):
        script.sent.clear()
        say(person, *before, {"from": "person", "picked": ref}, "and when?")
        said = [item["content"] for item in script.sent[0][1]["input"] if item.get("role") == "user"]
        assert said == ["what about running?", f"(I picked {words} on the page.)", "and when?"]


def own(monkeypatch, person, **names):
    """The person's library. Each playlist has a routine of another kind, so that an answer tells which one it is."""
    rows = [{"id": key, "name": name, "owner": {"id": "owner-a"}, "items": {"total": 3}} for key, name in names.items()]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: rows)
    for key, job in zip(sorted(names), ("shuffle", "drip")):
        add_routine(person.workspace, job, target=key)


@pytest.mark.parametrize("wrote,asked,does", [
    ("What does My  finds do?", "my finds", "Shuffle"), ("what does my finds do", "finds", "Shuffle"),
    ("What does Finds do?", "finds", "Add collected tracks"),
])
@pytest.mark.parametrize("turned", [False, True])
def test_the_playlist_of_the_name_they_wrote_is_taken_without_a_question(
    person, script, monkeypatch, wrote, asked, does, turned,
):
    both = [("aMine", "My Finds"), ("bOther", "Finds")]
    own(monkeypatch, person, **dict(reversed(both) if turned else both))
    script.play(calls("find_playlist", name=asked), calls("list_routines", playlist="playlist_1", weekday=None),
                answered("There."))
    assert say(person, "I like my finds.", {"from": "raccoon", "text": "Hi."}, wrote).json["choices"] is None
    found, listed = script.found()
    assert found == {"found": "playlist_1"} and [row["does"] for row in listed["routines"]] == [does]


@pytest.mark.parametrize("wrote,tries", [
    ("what does runing do?", ["runing", "running"]), ("what does runing do?", ["running"]),
    ("what does run do?", ["run"]), ("what does outrunning do?", ["running"]),
    ("what does my running hard mix do?", ["running hard mix", "running"]),
])
def test_a_playlist_of_another_name_than_they_wrote_is_shown_before_anything_is_said_about_it(
    person, script, monkeypatch, wrote, tries,
):
    own(monkeypatch, person, aRun="Running")
    look = calls("list_routines", playlist="playlist_1", weekday=None)
    script.play(*(calls("find_playlist", name=name) for name in tries), look, answered(""))
    answer = say(person, wrote).json
    (option,) = answer["choices"]["options"]
    assert (option["name"], answer["text"]) == ("Running", chat.THIS_ONE)
    assert script.found()[-2:] == [{"found": "playlist_1"}, {"error": "ask_first"}] and "ask_first" in chat.CAN_LOOK
    script.play(look, answered("It is shuffled."))
    assert say(person, wrote, {"from": "person", "picked": option["ref"]}).json["choices"] is None
    assert [row["does"] for row in script.found()[0]["routines"]] == ["Shuffle"]


def test_the_newest_message_that_speaks_of_a_name_decides(person, script, monkeypatch):
    own(monkeypatch, person, aOld="Old Gym", bRap="Gym Rap")
    look = calls("list_routines", playlist="playlist_1", weekday=None)
    before = ("what does old gym do?", {"from": "raccoon", "text": "It is shuffled."})
    script.play(calls("find_playlist", name="gym"), answered("Which one?"))
    options = say(person, *before, "and the other gym one?").json["choices"]["options"]
    assert {option["name"] for option in options} == {"Old Gym", "Gym Rap"}
    script.play(calls("find_playlist", name="old gym"), look, answered("At seven."))
    assert say(person, *before, "and when?").json["choices"] is None
    assert [row["does"] for row in script.found()[1]["routines"]] == ["Shuffle"]


def test_somebody_elses_playlist_is_not_found(person, script):
    (theirs, *_) = [row["name"] for row in SPOTIFY.values() if row.get("owner", "owner-a") != "owner-a"]
    script.play(calls("find_playlist", name=theirs), answered("I can't find that one."))
    say(person, "what about that one?")
    assert script.found() == [{"error": "not_found"}]


def test_one_turn_reads_the_library_once_and_gives_a_playlist_one_number(person, script):
    script.play(calls("find_playlist", name="morning mix"), calls("find_playlist", name="running hard"),
                calls("find_playlist", name="morning"), answered("Done."))
    with patch.object(person.api, "get_current_user_playlists", wraps=person.api.get_current_user_playlists) as read:
        say(person, "compare them")
    assert script.found() == [{"found": "playlist_1"}, {"found": "playlist_2"}, {"found": "playlist_1"}]
    assert read.call_count == 1


def test_a_choice_that_is_too_old_is_said_and_costs_nothing(person, script):
    script.play(calls("find_playlist", name="running"), answered("Which one?"))
    ref = say(person, "running?").json["choices"]["options"][0]["ref"]
    cost, later = spent(), agent_playlist_targets.time.time() + 601
    script.play(answered())
    with patch.object(agent_playlist_targets.time, "time", return_value=later):
        response = say(person, {"from": "person", "picked": ref})
    assert (response.status_code, response.json["text"]) == (200, chat.TOO_OLD)
    assert script.sent == [] and spent() == cost


def test_the_open_playlist_is_known_as_this_one(person, script):
    add_routine(person.workspace, "shuffle", target="mine1")
    add_routine(person.workspace, "raid")
    look = calls("list_routines", playlist="this_playlist", weekday=None)
    script.play(look, answered("It is shuffled."))
    say(person, "what happens here?", here={"playlist_id": "mine1"})
    assert [row["does"] for row in script.found()[0]["routines"]] == ["Shuffle"]
    assert "mine1" not in json.dumps(script.sent) and "this_playlist" in script.sent[0][1]["input"][-2]["content"]
    script.play(look, answered("Which one?"))
    say(person, "what happens here?")
    assert script.found() == [{"error": "not_found"}]


def test_the_model_can_ask_for_these_and_for_nothing_else():
    assert set(chat_tools.TOOLS) == {
        "find_playlist", "list_routines", "get_routine", "latest_runs", "get_run", "account_state",
        "prepare_shuffle", "prepare_take_back", "prepare_run", "prepare_pause", "prepare_resume",
        "prepare_routine", "prepare_change",
    }
    with patch.object(chat_tools, "execute", autospec=True) as execute:
        for name in FORBIDDEN:
            told = chat_tools.Look(lambda: None, ZONE).run(name, "{}", 20)
            assert json.loads(told) == {"error": "invalid_input"} and not execute.called, name


@pytest.mark.parametrize("name,arguments", [
    ("find_playlist", {}), ("find_playlist", {"name": 5}), ("find_playlist", {"name": "x", "url": "y"}),
    ("find_playlist", {"name": " "}), ("list_routines", {"playlist": None, "weekday": "friday"}),
    ("list_routines", {"playlist": 5, "weekday": None}),
    ("account_state", {"more": "x"}), ("list_routines", []),
])
def test_arguments_that_do_not_fit_run_nothing(person, script, name, arguments):
    ask = calls(name)
    ask["output"][1]["arguments"] = json.dumps(arguments)
    script.play(ask, answered("Hm."))
    say(person, "look")
    assert script.found() == [{"error": "invalid_input"}]


REF, OTHER, DIGEST = "r" * 32, "o" * 32, "d" * 64
WHEN = "2026-12-25T20:27:00.000000Z"
RUN = {"run_ref": REF, "state": "succeeded", "outcome": "succeeded", "accepted_at": WHEN, "completed_at": WHEN,
       "trigger": "scheduler", "scheduled_skip": {"scheduled_for": WHEN, "reason": "It was paused."}}
RUN_SHOWN = {"run": "run_1", "result": "succeeded", "started_by": "scheduler", "skipped_because": "It was paused.",
             "started": "Friday, December 25, 2026, 3:27 PM", "ended": "Friday, December 25, 2026, 3:27 PM"}
ROUTINE = {"schedule_id": 777, "routine_ref": REF, "revision": DIGEST, "job_type": JobType.SHUFFLE, "state": "active",
           "timing": {"kind": "weekly", "timezone": "UTC", "weekday": "fri", "time": "09:00"}, "enabled": True,
           "graph_role": "anchor", "blocked_reason": "routine_graph_linked", "algorithm": "NewestFirstShuffle",
           "jitter": 777, "next_run_at": WHEN}
COUNTED = {"kind": None, "status": "complete", "affected_count": 777}


@pytest.mark.parametrize("tool,arguments,data,shown", [
    ("list_routines", {"playlist": None, "weekday": "fri"},
     RoutinePage(items=[ROUTINE], next_cursor="c", advanced_count=777, weekday_unclear=[777]), {"routines": [{
         "routine": "routine_1", "does": "Shuffle", "on": True, "state": "active", "shuffle": "NewestFirstShuffle",
         "every": {"kind": "weekly", "weekday": "fri", "time": "09:00", "interval": None, "expression": None,
                   "timezone": "UTC"},
         "next_run": "Friday, December 25, 2026, 3:27 PM", "linked": "anchor", "blocked": "routine_graph_linked",
         "on_that_day": "unclear",
     }]}),
    ("latest_runs", {"playlist": None}, LatestResults(items=[
        {"routine_ref": REF, "latest": RUN}, {"routine_ref": OTHER, "latest": None},
    ]), {"latest": [{"routine": "routine_1", "run": RUN_SHOWN}, {"routine": "routine_2", "run": None}]}),
    ("get_run", {"run": "run_1"}, RunStatus(
        **RUN, routine_detail={"execution_record": "complete", "steps": [{
            "step": "shuffle", "status": "complete", "counts": [{"name": "tracks_reordered", "value": 777}],
            "resources": [COUNTED], "bookkeeping": [{**COUNTED, "kind": "pending_stage"}],
        }]}, effect="target_verified", routine_ref=OTHER, overdue=False, updated_at=WHEN, restore_candidate=True,
        attention_resolution="none", next_action="none", changed_positions=777, web_url="https://private.test",
    ), {**RUN_SHOWN, "effect": "target_verified", "overdue": False, "attention": "none", "next": "none",
        "steps": [{"step": "shuffle", "status": "complete"}]}),
    ("account_state", {}, AccountStatus(
        account_state="active", workspace_ref=REF, workspace_state="paused", paused=True, connected=True,
        reconnect_ready=True, spotify_status="connected", setup_step="paused", enabled_routines=2, queued_count=1,
        running_count=0, can_pause=True, can_resume=True, revision=DIGEST, web_url="https://private.test",
        connection={"audience": "raccoon", "kind": "manual", "grant_ref": OTHER, "write_enabled": False,
                    "expires_at": WHEN, "first_read_at": WHEN, "last_used_at": WHEN, "management_url": None},
    ), {"spotify": "connected", "paused": True, "setup": "paused", "routines_switched_on": 2, "waiting": 1,
        "running": 0}),
])
def test_the_model_reads_only_these_fields(person, script, tool, arguments, data, shown):
    look = chat_tools.Look(lambda: None, ZONE)
    look._grant = object()
    look.number("run", REF)
    envelope = {"ok": True, "data": data.model_dump(mode="json")}
    with patch.object(chat_tools, "execute", autospec=True, return_value=envelope):
        told = look.run(tool, json.dumps(arguments), 20)
    assert json.loads(told) == shown
    assert not any(private in told for private in (REF, OTHER, DIGEST, "777", "private.test"))


def test_once_ended_in_settings_it_talks_and_looks_at_nothing(person, script):
    agent_grants.allow_raccoon(db.session, person.workspace.user_id, person.workspace.id, False)
    db.session.commit()
    script.play(answered("That is switched off."))
    assert say(person, "why did my routine not run?").json["text"] == "That is switched off."
    (_, sent), = script.sent
    assert "tools" not in sent and sent["input"][0]["content"].endswith(chat.CANNOT_LOOK)
    assert say(person, {"from": "person", "picked": "x"}).json["text"] == chat.TOO_OLD


def test_ended_in_the_middle_of_a_turn_the_next_look_is_refused(person, script):
    asked = []

    def end_it():
        asked.append(True)
        if len(asked) == 2:
            agent_grants.allow_raccoon(db.session, person.workspace.user_id, person.workspace.id, False)
            db.session.commit()
        return True

    script.play(calls("account_state"), calls("account_state"), answered("Off."))
    with patch.object(chat_route, "_still_there", side_effect=end_it):
        say(person, "all right?")
    before, after = script.found()
    assert before["spotify"] == "connected" and after == {"error": "not_allowed"}


def test_a_look_up_makes_the_grant_and_stands_in_its_history(person, script):
    script.play(answered("Hi."))
    say(person, "hello")
    assert db.session.query(AgentGrant).count() == 0
    script.play(calls("find_playlist", name="running"), calls("account_state"), answered("Done."))
    say(person, "look")
    (grant,) = db.session.query(AgentGrant).all()
    assert (grant.audience, grant.write_enabled) == ("raccoon", True)
    history = db.session.query(AgentHistory).filter_by(kind="call").order_by(AgentHistory.id).all()
    assert [(row.tool, row.result_class, row.audience) for row in history] == [
        ("find_playlist", "ok", "raccoon"), ("get_account_status", "ok", "raccoon"),
    ]


def test_a_turn_ends_after_six_calls_each_booked_on_its_own(person, script):
    script.play(calls("account_state"))
    assert say(person, "look").status_code == 503
    assert [body["tool_choice"] for _, body in script.sent] == ["auto"] * 5 + ["none"]
    assert all(later > earlier for earlier, later in zip(script.booked, script.booked[1:]))
    assert spent() == 6 * (100 * 2 + 40 + 2_500 + 500)


def test_a_turn_ends_when_the_time_is_up_or_the_browser_has_gone(person, script):
    script.play(calls("account_state"), answered("Too late."))
    with patch.object(chat_route, "_still_there", side_effect=[True, False]):
        assert say(person, "look").status_code == 503
    assert len(script.sent) == 1
    # The clock is read at the start, before and for each call to the model, and for each look-up.
    script.play(calls("account_state"), calls("account_state"), answered("Too late."))
    with patch.object(chat, "monotonic", side_effect=[0, 0, 0, 1, 40, 40, 41, 56]):
        assert say(person, "look").status_code == 503
    assert script.timeouts == [50, 20]


def test_a_cap_reached_in_the_middle_ends_the_turn_in_words(person, script):
    script.play(answered("Hi."))
    say(person, "look")
    enough_for_one = spent() + script.booked[0] + 100
    person.application.config["CHAT_PERSON_CAP_USD"] = str(enough_for_one / 1_000_000)
    script.play(calls("account_state"), answered("Never sent."))
    response = say(person, "look")
    assert (response.json["status"], response.json["text"]) == ("month_full", chat.MONTH_FULL)
    assert len(script.sent) == 1


def test_without_spotify_the_look_says_so_and_the_account_state_still_works(person, script):
    break_connection(person.workspace.spotify_connection, "user_not_allowed")
    db.session.commit()
    script.play(calls("find_playlist", name="running"), calls("account_state"), answered("It is not connected."))
    say(person, "running?")
    refused, state = script.found()
    assert refused == {"error": "unavailable"} and state["spotify"] == "broken"


@contextmanager
def connection(closed):
    import socket

    ours, theirs = socket.socketpair()
    with ours, theirs:
        if closed:
            theirs.close()
        yield ours


@pytest.mark.parametrize("closed", [True, False])
def test_a_closed_browser_is_noticed(db_app, closed):
    with connection(closed) as ours, db_app.test_request_context(environ_base={"gunicorn.socket": ours}):
        assert chat_route._still_there() is not closed


@pytest.mark.parametrize("message", [
    {"from": "person"}, {"from": "person", "text": "x", "picked": "y"}, {"from": "raccoon", "picked": "y"},
    {"from": "person", "picked": ""}, {"from": "person", "picked": "a b"}, {"from": "person", "picked": "x" * 513},
    {"from": "person", "picked": None}, {"from": "person", "picked": "y", "name": "Running"},
])
def test_a_choice_is_a_reference_and_nothing_more(person, script, message):
    script.play(answered())
    assert say(person, message).status_code == 400 and script.sent == []


@pytest.mark.parametrize("here", [{}, None, "mine1", {"playlist_id": "../x"}, {"playlist_id": "a", "name": "b"}])
def test_the_open_playlist_is_an_id_and_nothing_more(person, script, here):
    script.play(answered())
    assert say(person, "hello", here=here).status_code == 400 and script.sent == []
