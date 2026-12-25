"""One exact reviewed shuffle or explicit visibility change, verified by offline workers."""

import json
import sys
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from flask import session

from raccoon.models.db import ActivityLog, JobExecution, db
from raccoon.schemas.requests import ShuffleRequest
from raccoon.services import agent_grants, agent_playlist_targets, agent_read
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.shuffle_service import ShuffleService
from raccoon.shuffle_algorithms import basic
from raccoon.shuffle_algorithms.registry import ShuffleRegistry
from tests.routes.live_review_helpers import binding_bundle, serving
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import _token
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_routines import Terminal
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_owner_routines import cli as cli
from tests.routes.test_owner_settings import reviewed
from tests.routes.test_owner_snapshots import connected, private
from tests.services.operations.test_direct_worker_integration import worker_for
from tests.services.test_agent_reorder import PLAYLIST, STAMPS, X
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued
from tests.workspaces import session_values

SHUFFLE = "preview_playlist_shuffle"
VISIBILITY = "preview_playlist_visibility"


def target(agent):
    app, token = agent.queued.app, _token(agent)
    context = agent_grants.authenticate(db.session, f"Bearer {token}")
    binding = agent_playlist_targets.current_binding(context)[2]
    ref = agent_playlist_targets.seal_reference(context, binding, PLAYLIST)
    db.session.commit()
    return app, token, ref


def test_visibility_is_metadata_only_with_verified_effect_and_false_preserved(db_app, worker):
    with connected(db_app) as (_, _, token, world, ref):
        world.playlists["target"]["metadata"]["public"] = True
        world.playlists["target"]["track_uris"] = ["unsupported"]
        args = {"playlist_ref": ref, "public": False}
        for invalid in ({}, {"public": 0}, {"public": None}, {"public": "false"}, {"public": False, "force": True}):
            assert call(db_app, token, VISIBILITY, {"playlist_ref": ref, **invalid})["error"]["code"] == "invalid_input"
        preview = call(db_app, token, VISIBILITY, args)["data"]
        assert preview["current_public"] and preview["public"] is False
        private(preview)
        approval = {"preview_ref": preview["preview_ref"], "confirmed": True}
        receipt = call(db_app, token, "apply_preview", approval)["data"]
        assert receipt["status"] == "accepted" and receipt["action"] == "playlist.visibility"
        assert not world.writes
        job = JobExecution.query.one()
        assert job.kind == "visibility" and "history" not in job.payload
        job_id = job.id
        db.session.rollback()
        repository = OperationRepository()
        assert worker_for(db_app, repository, world).run_once(job_id)
        assert len(world.writes) == 1 and world.playlists["target"]["metadata"]["public"] is False
        assert world.playlists["target"]["track_uris"] == ["unsupported"]
        assert call(db_app, token, "apply_preview", approval)["data"] == receipt
        status = call(db_app, token, "get_run", {"run_ref": receipt["run_ref"]})["data"]
        assert status["state"] == "succeeded" and status["effect"] == "target_verified"
        result = repository.get(job_id).journal["result"]
        for field, value in (("step", "shuffle"), ("resource", "elsewhere"), ("current_metadata", {"public": True}),
                             ("verification", "ordered"), ("status", "pending"), ("desired_metadata", {"public": 0})):
            invalid = deepcopy(result)
            invalid["operation"]["resources"][0][field] = value
            assert agent_read._effect("succeeded", invalid, kind="visibility", targets=["target"]) == "unknown"
        noop = call(db_app, token, VISIBILITY, args)["data"]
        assert noop["status"] == "no_changes" and "preview_ref" not in noop


def test_stale_visibility_is_refused_before_admission(db_app, worker):
    with connected(db_app) as (_, _, token, world, ref):
        change = reviewed(db_app, token, VISIBILITY, {"playlist_ref": ref, "public": True})
        world.playlists["target"]["metadata"]["public"] = True
        assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"
        assert not JobExecution.query.count() and not world.writes


@pytest.mark.parametrize("algorithm", list(ShuffleRegistry.get_available_algorithms()))
def test_all_algorithm_defaults_come_from_web_and_omit_provider_data(agent, algorithm):
    app, token, ref = target(agent)
    world = agent.queued.world

    def albums(page):
        for index, item in enumerate(world._stamped(page)["items"]):
            item["item"]["album"] = {"name": f"Secret album {index}"}
        return page

    world.page_transform = albums
    response = call(app, token, SHUFFLE, {"playlist_ref": ref, "algorithm_name": algorithm})
    assert response["ok"], response
    preview = response["data"]
    assert preview["algorithm_name"] == algorithm
    assert preview["algorithm_params"] == ShuffleRequest(algorithm=algorithm).get_algorithm_params()
    assert preview["track_count"] == len(world.uris)
    assert preview["status"] in ("preview", "no_changes")
    assert (sorted(preview["position_mapping"]) == list(range(1, 6))) == preview["changes_spotify"]
    private(preview)
    for hidden in ("Fictional mix", "Artist", "Secret album", "added_at", "snapshot_id", "track_uris"):
        assert hidden not in json.dumps(preview).replace("ArtistSpacingShuffle", "")
    assert not world.requests and not JobExecution.query.count()


def browser_shuffle(agent, browser, algorithm="NewestFirstShuffle", **options):
    form = {"algorithm": algorithm, **(options or {"jitter": "1"})}
    with serving(agent.queued.api):
        response = browser.post(f"/api/playlist/{PLAYLIST}/live-context",
                                json={"kind": "shuffle", "form": form, "exact_order": True})
    assert response.status_code == 200, response.json
    return response.json["context"]["action"]["order"]


def confirm_shuffle(browser, order, *, key=None, confirmed=True):
    return browser.post(f"/api/shuffle/{PLAYLIST}", headers={"Idempotency-Key": key or order["request_key"]},
                        json={"preview_ref": order["preview_ref"], "confirmed": confirmed})


def test_library_shuffle_confirms_a_frozen_sample_and_replays_once(agent, browser, worker, monkeypatch):
    world = agent.queued.world
    agent.pin(1)
    before = world.rows()
    samples = []

    def sample(rows):
        samples.append(list(rows))
        rows.reverse()

    monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=sample))
    order = browser_shuffle(agent, browser, "BasicShuffle", keep_first="0")
    assert not world.requests and len(samples) == 1
    assert order["pinned_positions"] == [2] and order["position_mapping"][1] == 2
    assert order["move_count"] > 0
    assert confirm_shuffle(browser, order, key="different").status_code == 409
    assert confirm_shuffle(browser, order, confirmed=False).status_code == 400
    assert not JobExecution.query.first()
    accepted = confirm_shuffle(browser, order)
    assert accepted.status_code == 202, accepted.json
    job = JobExecution.query.one()
    assert job.payload["command"].get("triggered_by") is None
    assert _dispatch(agent, job.id).state == "succeeded"
    assert world.rows() == [before[pos - 1] for pos in order["position_mapping"]]
    assert world.rows()[1] == before[1] and all("range_start" in body for _, body in world.requests)
    assert ActivityLog.query.filter_by(playlist_id=PLAYLIST, activity_type="shuffle").count() == 1
    advance_review_clock(monkeypatch)
    assert confirm_shuffle(browser, order).json["operation_id"] == job.id
    assert len(samples) == 1 and JobExecution.query.count() == 1


@pytest.mark.parametrize("change", ["snapshot", "date", "pin"])
def test_library_worker_refuses_drift_after_confirmation(agent, browser, worker, change):
    order = browser_shuffle(agent, browser)
    response = confirm_shuffle(browser, order)
    assert response.status_code == 202
    world = agent.queued.world
    if change == "snapshot":
        world.revision += 1
    elif change == "date":
        world.stamps[4] = world.stamps[1]
    else:
        agent.pin(1)
    assert _dispatch(agent, response.json["operation_id"]).state == "failed"
    assert not world.requests


@pytest.mark.parametrize("different_baseline", [False, True])
def test_dated_copy_only_shuffle_preserves_song_order(agent, browser, worker, different_baseline):
    from raccoon.services.operations.history import get_history_scope
    from tests.queued_operations import scoped_history
    from tests.routes.live_review_helpers import seed_history
    from tests.services.test_agent_reorder import K

    with browser.session_transaction() as state:
        get_history_scope(state)
    if different_baseline:
        seed_history(browser, PLAYLIST, [[K, X, X]])
    world = agent.queued.world
    world.uris[:] = [X, X]
    world.stamps[:] = [STAMPS["O"], STAMPS["N"]]
    before = world.rows()
    app, token, ref = target(agent)
    preview = call(app, token, SHUFFLE, {"playlist_ref": ref, "algorithm_name": "NewestFirstShuffle",
                                         "algorithm_params": {"jitter": 1}})["data"]
    order = browser_shuffle(agent, browser)
    assert preview["occurrence_only"] and order["occurrence_only"]
    assert order["position_mapping"] == [2, 1]
    accepted = confirm_shuffle(browser, order)
    assert accepted.status_code == 202
    assert _dispatch(agent, accepted.json["operation_id"]).state == "succeeded"
    assert world.rows() == list(reversed(before)) and len(world.requests) == 1
    # A changed baseline can add an Undo step even when the move only swaps copies.
    expected = [[K, X, X], [X, X]] if different_baseline else [[X, X]]
    assert scoped_history(browser, PLAYLIST) == {"states": expected, "current_index": len(expected) - 1}


def test_library_review_does_not_issue_confirmation_for_no_change(agent, browser, monkeypatch):
    monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=lambda rows: None))
    order = browser_shuffle(agent, browser, "BasicShuffle", keep_first="0")
    assert not order["move_count"] and order["position_mapping"] == []
    assert "preview_ref" not in order and "request_key" not in order and not JobExecution.query.first()
    assert not agent.queued.world.requests


@pytest.mark.parametrize("change", ["expiry", "pin", "grant"])
def test_library_confirmation_refuses_stale_review_before_admission(agent, browser, worker, change, monkeypatch):
    order = browser_shuffle(agent, browser)
    if change == "pin":
        agent.pin(1)
    elif change == "grant":
        agent.queued.workspace.spotify_connection.credential_generation += 1
        db.session.commit()
    else:
        advance_review_clock(monkeypatch)
    refused = confirm_shuffle(browser, order)
    assert refused.status_code == 409
    assert (refused.json["error_code"] == "shuffle_not_admitted") is (change == "expiry")
    assert not agent.queued.world.requests and not JobExecution.query.first()


def advance_review_clock(monkeypatch):
    later = agent_grants.utcnow() + timedelta(hours=1)
    monkeypatch.setattr(agent_grants, "utcnow", lambda: later)


def test_library_authenticates_expiry_and_refuses_cross_login_proofs(agent, browser, monkeypatch):
    order = browser_shuffle(agent, browser)
    advance_review_clock(monkeypatch)
    assert confirm_shuffle(browser, order, key="d" * 64).json["error_code"] != "shuffle_not_admitted"
    assert confirm_shuffle(browser, order).json["error_code"] == "shuffle_not_admitted"
    with browser.session_transaction() as state:
        agent.queued.app.session_interface.regenerate(state)
    assert confirm_shuffle(browser, order).json["error_code"] != "shuffle_not_admitted"
    assert not JobExecution.query.first()


@pytest.mark.parametrize("field", ["preview_ref", "confirmed"])
@pytest.mark.parametrize("channel", ["data", "query_string"])
def test_exact_fields_never_fall_through_to_a_legacy_shuffle(agent, browser, field, channel):
    order = browser_shuffle(agent, browser)
    data = {field: order["preview_ref"] if field == "preview_ref" else "false"}
    response = browser.post(f"/api/shuffle/{PLAYLIST}", headers={"Idempotency-Key": order["request_key"]},
                            **{channel: data})
    assert response.status_code == 400
    assert not agent.queued.world.requests and not JobExecution.query.first()


@pytest.mark.parametrize("content_type", [
    "text/plain", "application/octet-stream", "application/x-www-form-urlencoded",
])
@pytest.mark.parametrize("use_review_key", [True, False])
def test_mislabeled_confirmation_cannot_request_a_default_shuffle(agent, browser, content_type, use_review_key):
    order = browser_shuffle(agent, browser)
    key = order["request_key"] if use_review_key else "unrelated-form-key"
    response = browser.post(f"/api/shuffle/{PLAYLIST}", headers={"Idempotency-Key": key},
                            data=json.dumps({"preview_ref": order["preview_ref"], "confirmed": False}),
                            content_type=content_type)
    assert response.status_code == 400
    assert not agent.queued.world.requests and not JobExecution.query.first()


@pytest.mark.parametrize("form", [{}, {"algorithm": "BasicShuffle"}])
def test_an_exact_request_key_cannot_be_admitted_by_the_legacy_route(agent, browser, form):
    order = browser_shuffle(agent, browser)
    response = browser.post(f"/api/shuffle/{PLAYLIST}", headers={"Idempotency-Key": order["request_key"]},
                            data=form)
    assert response.status_code == 400 and not JobExecution.query.first()
    assert confirm_shuffle(browser, order).status_code == 202
    assert JobExecution.query.one().kind == "workshop_commit"


def test_late_review_preflight_does_not_recreate_a_retired_login(agent, browser, monkeypatch):
    interface = agent.queued.app.session_interface
    with browser.session_transaction() as state:
        login = interface._get_store_id(state.sid)

    def retire():
        session.modified = True
        interface._delete_session(login)
        return None

    monkeypatch.setattr("raccoon.routes.require_auth", retire)
    response = browser.post(f"/api/playlist/{PLAYLIST}/live-context",
                            json={"kind": "shuffle", "form": {"algorithm": "BasicShuffle"}, "exact_order": True})
    assert response.status_code == 401
    assert interface._retrieve_session_data(login) is None
    assert not response.headers.getlist("Set-Cookie")


def test_library_confirmation_crosses_deadline_during_target_reservation(agent, browser, monkeypatch):
    order = browser_shuffle(agent, browser)
    original = OperationRepository._admission_locks
    waited = []

    def acquire(repo, storage, **kwargs):
        original(repo, storage, **kwargs)
        if kwargs["targets"]:
            waited.append(kwargs["targets"])
            advance_review_clock(monkeypatch)

    monkeypatch.setattr(OperationRepository, "_admission_locks", acquire)
    refused = confirm_shuffle(browser, order)
    assert waited and refused.status_code == 409
    assert refused.json["error_code"] == "shuffle_not_admitted"
    assert not JobExecution.query.first() and not agent.queued.world.requests


def test_library_late_confirmation_does_not_recreate_a_retired_login(agent, browser, monkeypatch):
    from raccoon.routes import shuffle

    interface = agent.queued.app.session_interface
    with browser.session_transaction() as state:
        assert "history_scope" not in state
        login = interface._get_store_id(state.sid)
    order = browser_shuffle(agent, browser)
    capture = shuffle.capture_direct_history

    def retire(*args, **kwargs):
        result = capture(*args, **kwargs)
        interface._delete_session(login)
        return result

    monkeypatch.setattr(shuffle, "capture_direct_history", retire)
    response = confirm_shuffle(browser, order)
    assert response.status_code == 202 and "Set-Cookie" not in response.headers
    assert interface._retrieve_session_data(login) is None


def test_first_exact_confirmation_keeps_history_for_this_login_only(agent, browser):
    from raccoon.services.operations.history import get_history_scope

    order = browser_shuffle(agent, browser)
    assert confirm_shuffle(browser, order).status_code == 202
    scope = JobExecution.query.one().payload["history"]["scope"]
    with browser.session_transaction() as state:
        assert get_history_scope(state) == scope
    other = agent.queued.app.test_client()
    with other.session_transaction() as state:
        assert get_history_scope(state) != scope


def test_a_library_shuffle_can_be_taken_back_after_signing_in_again(agent, browser, worker):
    world = agent.queued.world
    before = list(world.uris)
    shuffled = confirm_shuffle(browser, browser_shuffle(agent, browser)).json["operation_id"]
    assert _dispatch(agent, shuffled).state == "succeeded" and world.uris != before
    again = agent.queued.app.test_client()
    with again.session_transaction() as state:
        state.update(session_values(agent.queued.workspace, access_token=None))

    def review(kind):
        with serving(agent.queued.api):
            return again.post(f"/api/playlist/{PLAYLIST}/live-context", json={"kind": kind})

    assert review("undo").json["operation"]["error_code"] == "history_unavailable"
    context = review("snapshot_restore").json["context"]
    assert context["snapshot"]["saved_before"] == "shuffle"
    assert context["action"]["desired_track_uris"] == before
    assert context["action"]["removed_tracks"] == []
    accepted = again.post(f"/api/snapshots/{context['snapshot']['id']}/restore", json=binding_bundle(context))
    assert accepted.status_code == 202, accepted.json
    assert _dispatch(agent, accepted.json["operation_id"]).state == "succeeded"
    assert world.uris == before
    # The restore gives this login its own history, and a snapshot that says what it was saved before.
    assert review("undo").json["context"]["action"]["selected_index"] == 0
    assert review("snapshot_restore").json["context"]["snapshot"]["saved_before"] == "restore"


def test_library_late_preview_does_not_recreate_a_retired_login(agent, browser, monkeypatch):
    from raccoon.routes import shuffle

    interface = agent.queued.app.session_interface
    with browser.session_transaction() as state:
        login = interface._get_store_id(state.sid)
    sample = shuffle.sample_shuffle

    def retire(*args):
        result = sample(*args)
        assert session.sid and interface._get_store_id(session.sid) == login
        interface._delete_session(login)
        return result

    monkeypatch.setattr(shuffle, "sample_shuffle", retire)
    browser_shuffle(agent, browser)
    assert interface._retrieve_session_data(login) is None


def test_short_pin_does_not_shorten_another_review(agent, browser, monkeypatch):
    from raccoon.routes import shuffle

    entries, timeouts = {}, []

    def save(key, value, *, timeout):
        timeouts.append(timeout)
        entries[key] = value
        return True

    cache = SimpleNamespace(get=entries.get, set=save)
    monkeypatch.setitem(agent.queued.app.extensions, "library_reviews", cache)
    first = browser_shuffle(agent, browser)
    sample = shuffle.sample_shuffle

    def short(*args):
        order, sources, pins, _ = sample(*args)
        return order, sources, pins, agent_grants.utcnow() + timedelta(seconds=10)

    monkeypatch.setattr(shuffle, "sample_shuffle", short)
    second = browser_shuffle(agent, browser)
    assert first["expires_at"] > second["expires_at"]
    assert min(timeouts) >= 600
    assert confirm_shuffle(browser, first).status_code == 202


def test_expired_review_uses_the_admission_clock_even_after_api_clock_skew(agent, browser, monkeypatch):
    from raccoon.services import library_review

    order = browser_shuffle(agent, browser)
    future = agent_grants.utcnow() + timedelta(hours=1)

    class Database:
        @staticmethod
        def get_bind():
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        @staticmethod
        def scalar(statement):
            assert "clock_timestamp" in str(statement)
            return future

    key = order["request_key"]
    assert library_review.expired(Database(), key)
    monkeypatch.setattr(agent_grants, "utcnow", lambda: future - timedelta(days=1))
    assert library_review.expired(Database(), key)


def test_library_editable_collaborator_can_review_and_confirm(agent, browser, worker):
    world = agent.queued.world
    world.owner = "someone-else"
    world.collaborative = True
    before = world.rows()
    order = browser_shuffle(agent, browser)
    accepted = confirm_shuffle(browser, order)
    assert accepted.status_code == 202
    assert _dispatch(agent, accepted.json["operation_id"]).state == "succeeded"
    assert world.rows() == [before[i - 1] for i in order["position_mapping"]]


@pytest.mark.parametrize("code,retry", [
    ("pin_unresolved", False), ("indistinguishable_copies", False),
    ("playlist_busy", True), ("too_many_moves", False), ("playlist_needs_review", False),
])
def test_library_review_keeps_specific_decisions(agent, browser, monkeypatch, code, retry):
    from raccoon.routes import shuffle

    def refuse(*args):
        raise shuffle.ReorderRejected(code, retryable=retry)

    monkeypatch.setattr(shuffle, "sample_shuffle", refuse)
    with serving(agent.queued.api):
        response = browser.post(f"/api/playlist/{PLAYLIST}/live-context", json={
            "kind": "shuffle", "form": {"algorithm": "NewestFirstShuffle", "jitter": "1"}, "exact_order": True,
        })
    assert response.status_code == 409
    expected = {"indistinguishable_copies": "ambiguous_copy", "playlist_needs_review": "check_playlist"}.get(code, code)
    if code == "playlist_needs_review":
        assert "Review playlist hold" in response.json["message"]
    assert response.json["error_code"] == expected and response.json["retryable"] is retry
    assert not agent.queued.world.requests and not JobExecution.query.first()


def test_shuffle_is_sampled_once_and_keeps_pinned_duplicate_dates(agent, worker, monkeypatch):
    app, token, ref = target(agent)
    world = agent.queued.world
    agent.pin(1)
    original = world.rows()
    samples = []
    execute = ShuffleService.execute_occurrences

    def calculate(*args, **kwargs):
        samples.append(args[0])
        return execute(*args, **kwargs)

    monkeypatch.setattr(ShuffleService, "execute_occurrences", calculate)
    preview = call(app, token, SHUFFLE, {
        "playlist_ref": ref, "algorithm_name": "NewestFirstShuffle", "algorithm_params": {"jitter": 1},
    })["data"]
    assert preview["position_mapping"] == [5, 2, 4, 3, 1] and preview["pinned_positions"] == [2]
    approval = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = call(app, token, "apply_preview", approval)["data"]
    assert receipt["status"] == "accepted" and receipt["action"] == "playlist.shuffle"
    assert call(app, token, "apply_preview", approval)["data"] == receipt
    assert not world.requests
    job_id = JobExecution.query.one().id
    assert _dispatch(agent, job_id).state == "succeeded"
    assert world.rows() == [original[index - 1] for index in preview["position_mapping"]]
    assert world.rows()[:2] == [(X, STAMPS["N"]), (X, STAMPS["O"])]
    assert all("range_start" in body for _, body in world.requests)
    assert call(app, token, "get_run", {"run_ref": receipt["run_ref"]})["data"]["effect"] == "target_verified"
    assert ActivityLog.query.filter_by(playlist_id=PLAYLIST, activity_type="shuffle").count() == 1
    assert samples == ["NewestFirstShuffle"]


def test_shuffle_rejects_changed_rows_and_pin_state_and_ambiguous_copies(agent, worker):
    app, token, ref = target(agent)
    world = agent.queued.world
    args = {"playlist_ref": ref, "algorithm_name": "NewestFirstShuffle", "algorithm_params": {"jitter": 1}}
    approval = reviewed(app, token, SHUFFLE, args)
    world.stamps[4] = world.stamps[1]
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    assert call(app, token, SHUFFLE, args)["error"]["code"] == "ambiguous_copy"
    world.stamps[4] = STAMPS["N"]
    agent.pin(1)
    assert call(app, token, "apply_preview", approval)["error"]["code"] == "review_changed"
    assert not world.requests and not JobExecution.query.count()


def test_cli_random_shuffle_saves_only_the_permutation_the_owner_approved(agent, cli, worker, monkeypatch):
    world = agent.queued.world
    original = world.rows()
    samples = []

    def sample(rows):
        samples.append(list(rows))
        rows.reverse()

    monkeypatch.setattr(basic, "random", SimpleNamespace(shuffle=sample))
    monkeypatch.setattr(agent.queued.api, "get_playlist_summary", lambda key, **kwargs: {
        "id": key, **world.get_playlist(key, skip_cache=True),
    })
    playlist = cli("playlist", "resolve", "--url", "https://open.spotify.com/playlist/playlist")["playlist_ref"]
    preview = cli("playlist", "shuffle", "--playlist-ref", playlist, "--algorithm-params", '{"keep_first":1}')
    assert preview["algorithm_name"] == "BasicShuffle" and preview["position_mapping"][0] == 1
    assert len(samples) == 1 and not world.requests
    command = ("preview", "apply", "--preview-ref", preview["preview_ref"])
    with monkeypatch.context() as streams:
        streams.setattr(sys, "stdin", Terminal("yes\n"))
        streams.setattr(sys, "stderr", Terminal())
        receipt = cli(*command, expected=6)
    assert cli(*command, expected=6) == receipt
    job_id = JobExecution.query.one().id
    assert _dispatch(agent, job_id).state == "succeeded"
    assert cli("operation", "get", "--run-ref", receipt["run_ref"])["effect"] == "target_verified"
    assert world.rows() == [original[index - 1] for index in preview["position_mapping"]]
    assert len(samples) == 1


def test_shuffle_refuses_unsupported_parameters_and_zero_effect(agent):
    app, token, ref = target(agent)
    args = {"playlist_ref": ref, "algorithm_name": "NewestFirstShuffle"}
    for options in ({"locked_positions": {}}, {"section_count": 2}, {"jitter": True}, {"jitter": None},
                    {"jitter": "1"}, {"jitter": 51}, {"jitter": 0}, {"track_uris": []}):
        assert call(app, token, SHUFFLE, {**args, "algorithm_params": options})["error"]["code"] == "invalid_input"
    response = call(app, token, SHUFFLE, {
        "playlist_ref": ref, "algorithm_name": "PercentageShuffle", "algorithm_params": {"shuffle_percentage": 0},
    })
    assert response["data"]["status"] == "no_changes" and "preview_ref" not in response["data"]
    assert not agent.queued.world.requests and not JobExecution.query.count()
