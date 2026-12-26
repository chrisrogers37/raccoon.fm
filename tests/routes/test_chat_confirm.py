"""The raccoon prepares a shuffle, the page shows it, and only the person's click starts it."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.models.agent_grant import AgentGrant
from raccoon.models.db import JobExecution, db
from raccoon.services import account_closure, agent_grants, chat, chat_tools
from raccoon.services.agent_grants import AgentAuthError
from raccoon.services.agent_read import ToolError
from raccoon.services.playlist_preference_service import PlaylistPreferenceService
from raccoon.services.workspace_control import set_workspace_paused
from raccoon.shuffle_algorithms import basic
from tests.paths import api_path
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_chat import ON, answered
from tests.routes.test_chat_look_ups import calls, say
from tests.routes.test_chat_look_ups import script as script
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_direct import advance_review_clock, target
from tests.routes.test_owner_routines import browser as browser
from tests.services.test_agent_reorder import PLAYLIST
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.workspaces import break_connection

ORIGIN = {"Origin": "https://raccoon.example.test"}
PREPARED = {"prepared": "The page shows it now, with a button. Only the person's click on it starts the shuffle."}


@pytest.fixture
def person(agent, browser, worker, monkeypatch):
    app, api = agent.queued.app, agent.queued.api
    app.config.update(ON, CHAT_SUBJECTS=frozenset({agent.queued.workspace.user.google_sub}))
    monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=lambda rows: rows.reverse()))
    reviewed = api.get_playlist_summary
    browser.api, browser.named = api, []

    def summary(playlist_id, **options):
        if options:
            return reviewed(playlist_id, **options)
        browser.named.append(playlist_id)
        return {"id": playlist_id, "name": "Morning Mix", "owner": {"id": "alice"}, "collaborative": False}

    monkeypatch.setattr(api, "get_playlist_summary", summary)
    return browser


def prepare(person, script, method=None, words="It is ready there."):
    script.play(calls("prepare_shuffle", playlist="this_playlist", method=method), answered(words))
    return say(person, "shuffle this one", here={"playlist_id": PLAYLIST})


def click(person, what, ref):
    return person.post(api_path(f"/chat/{what}"), json={"ref": ref}, headers=ORIGIN)


def test_a_prepared_shuffle_starts_with_the_click_and_only_once(agent, person, script):
    before = agent.queued.world.rows()
    answer = prepare(person, script).json
    review = answer["review"]
    ref, expires = review.pop("ref"), review.pop("expires_at")
    assert expires.endswith("Z") and (answer["text"], answer["choices"]) == ("It is ready there.", None)
    assert review == {
        "title": "Shuffle Morning Mix", "wrote": [], "confirm": "Shuffle Morning Mix", "path": None,
        "playlist": {"name": "Morning Mix", "image_url": None,
                     "spotify_url": f"https://open.spotify.com/playlist/{PLAYLIST}"},
        "lines": ["Basic, 5 songs"],
    }
    assert script.found() == [PREPARED]
    assert not any(private in json.dumps(script.sent) for private in ("Morning Mix", ref, "5 songs"))
    assert JobExecution.query.count() == 0 and agent.queued.world.rows() == before

    started = click(person, "confirm", ref)
    job = JobExecution.query.one()
    assert (started.status_code, started.json["status"], started.json["text"]) == (200, "started", chat.STARTED)
    assert started.json["path"].startswith("/activity/runs/")
    assert _dispatch(agent, job.id).state == "succeeded" and agent.queued.world.rows() != before
    again = click(person, "confirm", ref)
    assert (again.status_code, again.json) == (200, started.json) and JobExecution.query.count() == 1
    assert click(person, "cancel", ref).json["error_code"] == "review_changed"


def test_a_playlist_found_in_the_same_turn_needs_no_second_look(person, script, monkeypatch):
    library = [{"id": PLAYLIST, "name": "Morning Mix", "owner": {"id": "alice"}, "items": {"total": 5},
                "images": [{"url": "https://img.invalid/m.jpg"}]}]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: library)
    script.play(calls("find_playlist", name="morning"),
                calls("prepare_shuffle", playlist="playlist_1", method=None), answered("Ready."))
    review = say(person, "shuffle my morning mix").json["review"]
    assert (review["title"], review["playlist"]["image_url"]) == ("Shuffle Morning Mix", "https://img.invalid/m.jpg")
    assert script.found() == [{"found": "playlist_1"}, PREPARED] and person.named == []


def test_a_misspelled_name_gets_a_second_try_within_one_turn(person, script, monkeypatch):
    reads = []
    library = [{"id": PLAYLIST, "name": "Running", "owner": {"id": "alice"}, "items": {"total": 5}}]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: reads.append(1) or library)
    script.play(calls("find_playlist", name="runing"), calls("find_playlist", name="running"),
                calls("prepare_shuffle", playlist="playlist_1", method=None), answered("Found it."))
    assert say(person, "shufle my runing playlist").json["review"]["title"] == "Shuffle Running"
    assert script.found() == [{"error": "not_found"}, {"found": "playlist_1"}, PREPARED] and len(reads) == 1
    # A slip more would still fit.
    assert len(script.sent) == 4 < chat.MAX_CALLS


def test_a_cancelled_change_stays_cancelled(person, script):
    ref = prepare(person, script).json["review"]["ref"]
    first, second = click(person, "cancel", ref), click(person, "cancel", ref)
    assert (first.json["status"], first.json["path"], second.json) == ("cancelled", None, first.json)
    refused = click(person, "confirm", ref)
    assert (refused.status_code, refused.json["error_code"]) == (409, "review_changed")
    assert JobExecution.query.count() == 0


def test_the_model_cannot_press_the_button(person, script):
    ref = prepare(person, script).json["review"]["ref"]
    for tool in ("apply_preview", "confirm", "chat_confirm"):
        script.play(calls(tool, preview_ref=ref, confirmed=True), answered("Done!"))
        say(person, "yes, do it")
        assert script.found() == [{"error": "invalid_input"}] and JobExecution.query.count() == 0, tool


def test_a_playlist_starts_from_its_own_method_unless_the_person_names_one(agent, person, script):
    PlaylistPreferenceService.save_shuffle_method(
        agent.queued.workspace.id, PLAYLIST, algorithm="ArtistSpacingShuffle", params={"min_spacing": 2},
    )
    agent.pin(1)
    spaced = [
        "Artist Spacing, 5 songs", "Minimum tracks between same artist: 2", "1 song with a track lock stays in place",
    ]
    assert prepare(person, script).json["review"]["lines"] == spaced
    assert prepare(person, script, "Artist Spacing").json["review"]["lines"] == spaced
    assert prepare(person, script, "Basic").json["review"]["lines"] == ["Basic, 5 songs", spaced[-1]]
    assert prepare(person, script, "Quantum").json["review"] is None
    assert script.found() == [{"error": "invalid_input"}]


@pytest.mark.parametrize("songs", ["none", "one", "twins", "in that order already"])
def test_the_model_never_learns_that_it_is_about_the_songs(agent, person, script, monkeypatch, songs):
    world = agent.queued.world
    if songs == "in that order already":
        monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=lambda rows: None))
    else:
        count = ("none", "one", "twins").index(songs)
        world.uris[:], world.stamps[:] = world.uris[:1] * count, world.stamps[:1] * count
    assert prepare(person, script).json["review"] is None
    assert script.found() == [{"error": "cannot_shuffle"}]


def test_one_change_at_a_time_and_no_choice_beside_it(person, script, monkeypatch):
    two = [{"id": key, "name": f"Running {key}", "owner": {"id": "alice"}, "items": {"total": 5}} for key in "ab"]
    monkeypatch.setattr(person.api, "get_current_user_playlists", lambda: two)
    look = calls("prepare_shuffle", playlist="this_playlist", method=None)
    script.play(look, look, calls("find_playlist", name="running"), answered("One is ready."))
    answer = say(person, "shuffle it twice, and running", here={"playlist_id": PLAYLIST}).json
    assert answer["review"] and answer["choices"] is None
    assert script.found() == [PREPARED, {"error": "one_at_a_time"}, {"error": "one_at_a_time"}]


@pytest.mark.parametrize("failure", ["words", "cap"])
def test_a_prepared_change_is_shown_even_without_the_words_for_it(person, script, failure):
    if failure == "words":
        response = prepare(person, script, words="")
    else:
        script.play(answered("Hi."))
        say(person, "shuffle this one", here={"playlist_id": PLAYLIST})
        enough_for_one = script.booked[0] + 3_240 + 100
        person.application.config["CHAT_PERSON_CAP_USD"] = str(enough_for_one / 1_000_000)
        response = prepare(person, script)
    assert (response.json["status"], response.json["text"]) == ("answered", chat.READY)
    assert click(person, "confirm", response.json["review"]["ref"]).json["status"] == "started"


@pytest.mark.parametrize("change,code,words", [
    ("late", "review_expired", "too old"), ("pin", "review_changed", "up to date"),
    ("songs", "review_changed", "up to date"), ("busy", "review_changed", "still running"),
    ("paused", "review_changed", "paused"), ("ended", "review_changed", "Settings"),
    ("broken", "review_changed", "Spotify isn't connected"), ("worker", "review_changed", "nothing was changed"),
])
def test_what_no_longer_fits_starts_nothing(agent, person, script, worker, monkeypatch, change, code, words):
    workspace = agent.queued.workspace
    ref, jobs = prepare(person, script).json["review"]["ref"], 0
    if change == "late":
        advance_review_clock(monkeypatch)
    elif change == "pin":
        agent.pin(1)
    elif change == "songs":
        agent.queued.world.uris.reverse()
        agent.queued.world.revision += 1
    elif change == "busy":
        jobs = 1
        assert click(person, "confirm", prepare(person, script).json["review"]["ref"]).status_code == 200
    elif change == "paused":
        set_workspace_paused(db.session, workspace.id, True)
        db.session.commit()
    elif change == "broken":
        break_connection(workspace.spotify_connection, "access_revoked")
        db.session.commit()
    elif change == "worker":
        worker["leader"] = False
    else:
        agent_grants.allow_raccoon(db.session, workspace.user_id, workspace.id, False)
        db.session.commit()
    refused = click(person, "confirm", ref)
    assert (refused.status_code, refused.json["error_code"]) == (409, code) and words in refused.json["message"]
    assert JobExecution.query.count() == jobs


def test_too_many_at_once_starts_nothing_and_may_be_pressed_again(person, script):
    ref = prepare(person, script).json["review"]["ref"]
    full = {"ok": False, "error": {"code": "rate_limited", "retryable": True, "retry_after_s": 7}}
    with patch.object(chat, "execute", autospec=True, return_value=full):
        refused = click(person, "confirm", ref)
    assert (refused.status_code, refused.headers["Retry-After"]) == (429, "7")
    assert JobExecution.query.count() == 0 and click(person, "confirm", ref).status_code == 200


@pytest.mark.parametrize("failure", ["database", "answer", "switched off"])
def test_an_unclear_outcome_sends_the_person_to_activity(person, script, failure):
    ref, start = prepare(person, script).json["review"]["ref"], chat.execute

    def unlucky(*args):
        if failure == "database":
            raise OperationalError("", {}, Exception())
        start(*args)
        if failure == "switched off":
            raise AgentAuthError("invalid")
        return {"ok": False, "error": {"code": "unavailable", "retryable": True}}

    with patch.object(chat, "execute", autospec=True, side_effect=unlucky):
        unclear = click(person, "confirm", ref)
    assert unclear.status_code == 503 and "Activity" in unclear.json["message"]
    assert JobExecution.query.count() == (failure != "database")


def test_a_closed_account_starts_nothing(agent, person, script):
    ref, user_id = prepare(person, script).json["review"]["ref"], agent.queued.workspace.user_id
    account_closure.request_close(db.session, user_id, account_closure.epoch_of(None))
    db.session.commit()
    assert click(person, "confirm", ref).status_code == 401 and JobExecution.query.count() == 0


def test_a_preview_belongs_to_the_one_who_made_it(agent, person, script):
    ref = prepare(person, script).json["review"]["ref"]
    app, token, playlist = target(agent)
    told = call(app, token, "apply_preview", {"preview_ref": ref, "confirmed": True})
    assert told["error"]["code"] == "not_found"
    theirs = call(app, token, "preview_playlist_shuffle", {"playlist_ref": playlist})["data"]["preview_ref"]
    assert click(person, "confirm", theirs).json["error_code"] == "review_changed"
    assert JobExecution.query.count() == 0


def test_only_the_named_person_can_press(person, script):
    ref = prepare(person, script).json["review"]["ref"]
    person.application.config["CHAT_SUBJECTS"] = frozenset({"somebody-else"})
    assert {click(person, what, ref).status_code for what in ("confirm", "cancel")} == {404}
    stranger = person.application.test_client()
    assert {click(stranger, what, ref).status_code for what in ("confirm", "cancel")} == {401}
    assert JobExecution.query.count() == 0


@pytest.mark.parametrize("body", [{}, {"ref": ""}, {"ref": "x" * 31}, {"ref": 5}, {"ref": "x" * 32, "confirmed": True}])
def test_a_click_names_one_change_and_nothing_more(person, body):
    for what in ("confirm", "cancel"):
        assert person.post(api_path(f"/chat/{what}"), json=body, headers=ORIGIN).status_code == 400


def test_a_grant_that_could_only_look_learns_to_prepare(agent, person, script):
    workspace = agent.queued.workspace
    before = agent_grants.raccoon_access(db.session, workspace.user_id, workspace.id)
    row = db.session.get(AgentGrant, before.grant_id)
    row.write_enabled, row.write_version = False, 0
    db.session.commit()
    ref = prepare(person, script).json["review"]["ref"]
    db.session.refresh(row)
    assert (row.write_enabled, row.write_version) == (True, 1)
    assert db.session.query(AgentGrant).filter_by(audience="raccoon").count() == 1
    assert click(person, "confirm", ref).status_code == 200


def test_the_reasons_the_guide_explains_are_the_ones_that_come(agent, person, script):
    general = "cannot_shuffle"
    for code, told in {
        "playlist_busy": "playlist_busy", "workspace_paused": "workspace_paused", "check_playlist": "check_playlist",
        "too_many_moves": general, "missing_date": general, "pin_unresolved": general,
    }.items():
        with patch.object(chat_tools, "execute", autospec=True, side_effect=ToolError(code)):
            assert prepare(person, script).json["review"] is None
        assert script.found() == [{"error": told}] and told in chat.CAN_LOOK
