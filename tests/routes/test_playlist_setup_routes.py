"""Playlist setup routes: auth, envelopes, conflicts, creation outcomes and the page's return link."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from raccoon.enums import ActivityType
from raccoon.models.db import (
    ActivityLog,
    BlockingIncidentAlert,
    PlaylistPair,
    RaidPlaylistLink,
    Schedule,
    UpstreamSource,
    db,
)
from raccoon.models.routine_graph import RoutineGraphRun
from raccoon.routes import json_reply
from raccoon.services import playlist_setup_service as setup
from raccoon.services.playlist_lock import playlist_lock
from raccoon.services.routine_graph_activation import GraphError, validate_members
from raccoon.services.routine_graph_closing import unchanged
from raccoon.spotify.exceptions import (
    SpotifyAPIError,
    SpotifyAppRejected,
    SpotifyForbiddenError,
    SpotifyGrantRevoked,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyReadTransientError,
    SpotifyTokenExpiredError,
    SpotifyUserNotAllowed,
    SpotifyWriteRejectedError,
    SpotifyWriteUnverifiedError,
)
from tests.busy_workspace import assert_busy_answer, busy_workspace, over_the_wire
from tests.paths import api_path
from tests.playlist_setup_fixtures import (
    TARGET,
    SetupSpotify,
    add_link,
    add_pair,
    add_routine,
    add_source,
    assert_never_scheduled,
)
from tests.queued_operations import post_and_run
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import workspace_of

pytestmark = pytest.mark.usefixtures("no_scraping")

BASE = f"/playlist/{TARGET}/setup"
CONTEXT, IMPACT, SETTINGS = api_path(f"{BASE}/context"), api_path(f"{BASE}/impact"), api_path(f"{BASE}/settings")
CREATE, PLAYLISTS = api_path(f"{BASE}/spotify-playlists"), api_path(f"{BASE}/playlists")


@pytest.fixture
def api():
    return SetupSpotify()


@pytest.fixture
def workspace(auth_client):
    return workspace_of("user123")


def as_user(api):
    return patch("raccoon.routes.require_auth", return_value=api)


def get_context(client, api):
    with as_user(api):
        response = client.get(CONTEXT)
    assert response.status_code == 200, response.get_json()
    return response.get_json()["context"]


def post_impact(client, api, changes, revision=None, **extra):
    revision = revision or get_context(client, api)["configuration_revision"]
    with as_user(api):
        return client.post(IMPACT, json={"configuration_revision": revision, "changes": changes, **extra})


def put_settings(client, api, body):
    with as_user(api):
        return client.put(SETTINGS, json=body)


def reviewed_body(client, api, changes, **extra):
    response = post_impact(client, api, changes)
    assert response.status_code == 200, response.get_json()
    reviewed = response.get_json()
    body = {"configuration_revision": reviewed["configuration_revision"], "changes": changes,
            "acknowledgment": reviewed["acknowledgment"], **extra}
    return reviewed, body


# --- Auth, envelopes and caching --------------------------------------------------------


@pytest.mark.parametrize("method, path", [
    ("get", CONTEXT), ("post", IMPACT), ("put", SETTINGS), ("post", CREATE), ("get", PLAYLISTS),
])
def test_every_endpoint_refuses_a_signed_out_request_with_an_error_code(db_app, method, path):
    with db_app.test_client() as client:
        response = getattr(client, method)(path, json={})
    assert response.status_code == 401
    assert response.get_json() == {
        "success": False, "error_code": "authentication_required", "message": "Please log in first.",
        "category": "error",
    }


@pytest.mark.parametrize("path", [CONTEXT, PLAYLISTS])
def test_reads_are_never_cached_even_when_refused(auth_client, api, path):
    with as_user(api):
        assert auth_client.get(path).headers["Cache-Control"] == "no-store"
    with patch("raccoon.routes.require_auth", return_value=None):
        assert auth_client.get(path).headers["Cache-Control"] == "no-store"


def test_a_review_is_never_cached(auth_client, api):
    assert post_impact(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}]).headers[
        "Cache-Control"] == "no-store"
    with as_user(api):
        assert auth_client.post(IMPACT, json=[]).headers["Cache-Control"] == "no-store"


def test_the_context_answers_the_service_context(auth_client, api, workspace, scheduler_spies):
    add_source(workspace, "ext1", name="Indie Finds")
    with as_user(api):
        response = auth_client.get(CONTEXT)
    body = response.get_json()
    assert response.status_code == 200 and set(body) == {"success", "context", "return_target"}
    assert body["success"] is True
    assert body["return_target"] == "playlist"
    assert body["context"]["target"] == {"id": TARGET, "name": "Morning Mix"}
    assert body["context"]["sources"][0]["name"] == "Indie Finds"
    assert api.writes == [] and ActivityLog.query.count() == 0
    assert_never_scheduled(scheduler_spies)


@pytest.mark.parametrize("target, status, code, message", [
    ("missing", 404, "playlist_not_found", "That playlist doesn't exist or was deleted."),
    ("foreign", 403, "access_denied", "You can only set up your own or collaborative playlists."),
])
def test_a_target_the_user_cannot_edit_is_refused_everywhere(auth_client, api, target, status, code, message):
    expected = {"success": False, "error_code": code, "message": message, "category": "error"}
    revision = "a" * 64
    with as_user(api):
        responses = [
            auth_client.get(api_path(f"/playlist/{target}/setup/context")),
            auth_client.post(api_path(f"/playlist/{target}/setup/impact"), json={
                "configuration_revision": revision, "changes": [{"op": "unlink_collection"}],
            }),
            auth_client.put(api_path(f"/playlist/{target}/setup/settings"), json={
                "configuration_revision": revision, "changes": [{"op": "unlink_collection"}], "acknowledgment": {},
            }),
        ]
        created = post_and_run(auth_client, api, api_path(f"/playlist/{target}/setup/spotify-playlists"),
                               json={"purpose": "archive", "name": "A"})
    for response in responses:
        assert (response.status_code, response.get_json()) == (status, expected)
    assert created.status_code == 200 and created.accepted.status_code == 202
    assert {key: created.get_json()[key] for key in ("success", "error_code", "message")} == {
        key: expected[key] for key in ("success", "error_code", "message")
    }
    assert created.get_json()["http_status"] == status
    assert api.writes == []


def test_json_reply_passes_a_replys_headers_through(db_app):
    with db_app.test_request_context():
        response, status = json_reply(({"success": True}, 200))
        assert (status, response.get_json()) == (200, {"success": True})
        response, status, headers = json_reply(setup.refusal("rate_limited", 429, "Busy", {"Retry-After": "7"}))
        assert (status, headers, response.get_json()) == (429, {"Retry-After": "7"}, {
            "success": False, "error_code": "rate_limited", "message": "Busy",
        })


def test_spotify_failures_reading_the_target_are_refused_as_retryable(auth_client, api):
    api.read_failures[TARGET] = SpotifyRateLimitError("slow", retry_after=9)
    with as_user(api):
        response = auth_client.get(CONTEXT)
    assert response.status_code == 429 and response.headers["Retry-After"] == "9"
    assert response.get_json()["error_code"] == "rate_limited"
    api.read_failures[TARGET] = SpotifyAPIError("down")
    with as_user(api):
        response = auth_client.get(CONTEXT)
    assert (response.status_code, response.get_json()["error_code"]) == (502, "spotify_unavailable")
    api.read_failures[TARGET] = SpotifyTokenExpiredError("expired")
    with as_user(api):
        response = auth_client.get(CONTEXT)
    assert (response.status_code, response.get_json()["error_code"]) == (401, "authentication_required")


def test_a_busy_workspace_reading_spotify_gets_the_shared_busy_answer(auth_client, api, monkeypatch):
    monkeypatch.setattr(api, "get_playlist_summary", over_the_wire(api.get_playlist_summary))
    monkeypatch.setattr(api, "get_user_playlists", over_the_wire(api.get_user_playlists))
    for path in (CONTEXT, PLAYLISTS):
        with as_user(api), busy_workspace():
            response = auth_client.get(path)
        assert_busy_answer(response)


# --- Request bodies ---------------------------------------------------------------------


@pytest.mark.parametrize("path, method", [(IMPACT, "post"), (SETTINGS, "put"), (CREATE, "post")])
@pytest.mark.parametrize("send", [
    {"json": []}, {"json": "changes"}, {"json": None}, {"json": 3},
    {"data": "{not json", "content_type": "application/json"},
    {"data": "purpose=archive", "content_type": "application/x-www-form-urlencoded"},
])
def test_a_body_that_is_not_a_json_object_is_an_invalid_request(auth_client, api, path, method, send):
    with as_user(api):
        response = getattr(auth_client, method)(path, **send)
    assert response.status_code == 400
    assert response.get_json() == {
        "success": False, "error_code": "invalid_request", "message": "Request body must be a JSON object.",
        "category": "error",
    }
    assert api.writes == []


@pytest.mark.parametrize("path, method", [(IMPACT, "post"), (SETTINGS, "put"), (CREATE, "post")])
def test_an_empty_or_loose_object_is_a_validation_error(auth_client, api, path, method):
    with as_user(api):
        empty = getattr(auth_client, method)(path, json={})
        loose = getattr(auth_client, method)(path, json={"surprise": True})
    for response in (empty, loose):
        body = response.get_json()
        assert response.status_code == 400 and body["error_code"] == "invalid_request"
        assert body["message"].startswith("Validation error: ")
    assert "Extra inputs are not permitted" in loose.get_json()["message"]


def test_duplicate_subjects_are_an_invalid_request(auth_client, api):
    change = {"op": "add_search_source", "search_query": "lofi"}
    response = post_impact(auth_client, api, [change, {**change, "search_query": " lofi "}])
    assert response.status_code == 400 and "both change search:lofi" in response.get_json()["message"]


def test_field_errors_answer_invalid_changes(auth_client, api, workspace):
    add_source(workspace, "ext1")
    response = post_impact(auth_client, api, [
        {"op": "add_playlist_source", "playlist_id": "ext1"}, {"op": "link_collection", "playlist_id": "foreign"},
    ])
    assert response.status_code == 400
    assert response.get_json() == {
        "success": False, "error_code": "invalid_changes", "message": "Some changes need attention. Nothing was saved.",
        "category": "error",
        "errors": [
            {"index": 0, "field": "playlist_id", "message": "Already a source"},
            {"index": 1, "field": "playlist_id", "message": "You can only use your own or collaborative playlists"},
        ],
    }


@pytest.mark.parametrize(("operation", "playlist_id"), [
    ("link_collection", "col1"), ("pair_archive", "arc1"), ("add_playlist_source", "ext1"),
])
@pytest.mark.parametrize("phase", ["review", "save"])
@pytest.mark.parametrize(("failure", "status", "code", "incident"), [
    (SpotifyForbiddenError, 400, "invalid_changes", None),
    (SpotifyUserNotAllowed, 401, "spotify_app_broken", "spotify_unavailable"),
    (SpotifyAppRejected, 401, "spotify_app_broken", "spotify_unavailable"),
    (SpotifyGrantRevoked, 401, "spotify_not_connected", None),
    (SpotifyReadTransientError, 502, "spotify_unavailable", "spotify_unavailable"),
])
def test_setup_candidate_reads_distinguish_playlist_refusals_from_account_and_provider_failures(
    auth_client, api, operation, playlist_id, phase, failure, status, code, incident,
):
    changes = [{"op": operation, "playlist_id": playlist_id}]
    _, body = reviewed_body(auth_client, api, changes)
    api.calls.clear()
    api.read_failures[playlist_id] = failure("fixture read failure")

    if phase == "review":
        response = post_impact(auth_client, api, changes, revision=body["configuration_revision"])
    else:
        response = put_settings(auth_client, api, body)

    assert api.calls[0] == ("get_playlist_summary", TARGET)
    assert api.calls[-1][1] == playlist_id
    assert (response.status_code, response.json["error_code"]) == (status, code)
    assert list(db.session.scalars(db.select(BlockingIncidentAlert.incident_code))) == ([incident] if incident else [])
    assert api.writes == []
    assert PlaylistPair.query.count() == RaidPlaylistLink.query.count() == UpstreamSource.query.count() == 0
    assert ActivityLog.query.count() == 0


def test_another_users_source_is_not_found(auth_client, api, workspace):
    from tests.workspaces import saved_workspace

    other = saved_workspace("user456", "Other")
    theirs = add_source(other, "ext1")
    response = post_impact(auth_client, api, [{"op": "remove_source", "source_id": theirs.id}])
    assert response.status_code == 400
    assert response.get_json()["errors"] == [{"index": 0, "field": "source_id", "message": "Source not found"}]
    assert UpstreamSource.query.count() == 1


# --- Review and Save over HTTP --------------------------------------------------------------


def test_review_then_save_applies_the_reviewed_changes_and_nothing_else(auth_client, api, workspace, scheduler_spies):
    routine = add_routine(workspace, "raid", ["ext1"])
    source = add_source(workspace, "ext1", name="Indie Finds")
    changes = [{"op": "remove_source", "source_id": source.id}, {"op": "add_search_source", "search_query": "lofi"}]
    reviewed, body = reviewed_body(auth_client, api, changes)
    assert reviewed["success"] is True and [r["id"] for r in reviewed["affected_routines"]] == [routine.id]
    assert UpstreamSource.query.count() == 1
    response = put_settings(auth_client, api, body)
    reply = response.get_json()
    assert response.status_code == 200
    assert set(reply) == {"success", "saved", "configuration_revision", "affected_schedule_ids", "context"}
    assert (reply["success"], reply["saved"], reply["affected_schedule_ids"]) == (True, True, [routine.id])
    assert reply["context"]["state_digest"] == reviewed["expected_state_digest"]
    assert reply["context"]["configuration_revision"] == reply["configuration_revision"]
    assert get_context(auth_client, api)["state_digest"] == reviewed["expected_state_digest"]
    assert [s.search_query for s in UpstreamSource.query.all()] == ["lofi"]
    assert Schedule.query.one().source_playlist_ids == []
    assert ActivityLog.query.one().activity_type == ActivityType.PLAYLIST_SETUP_SAVE
    assert api.writes == []
    assert_never_scheduled(scheduler_spies)


LINKED = "2 linked routines use this too. "


def test_playlist_setup_adds_a_source_without_editing_a_linked_routine(auth_client, api, workspace):
    anchor = saved(workspace, "arc1")
    collector, alone = saved(workspace, TARGET, "raid"), saved(workspace, TARGET, "raid")
    add_source(workspace, "ext1")
    graph = accept(workspace, graph_args((1, [], None), (2, [1], [{"action": "collect"}])),
                   {1: anchor.id, 2: collector.id})
    db.session.commit()
    reviewed, body = reviewed_body(auth_client, api, [{"op": "add_playlist_source", "playlist_id": "ext2"}])
    assert [row["id"] for row in reviewed["affected_routines"]] == [collector.id, alone.id]
    assert f"{LINKED}They go on with the change." in reviewed["notes"]
    assert put_settings(auth_client, api, body).status_code == 200
    # Its own list is part of the routine, which only changes together with its links.
    assert not collector.source_playlist_ids and alone.source_playlist_ids == ["ext2"]
    assert set(validate_members(db.session, graph)) == {1, 2}


@pytest.mark.parametrize("op,fields,note", [
    ("set_drip", {"drip_count": 4}, "They keep their own number of tracks per run."),
    ("set_drip", {"drip_enabled": False}, "They stop, and go on by themselves when adding is on again."),
    ("set_drip", {"drip_enabled": False, "drip_count": 4},
     "They stop. To start them again, switch adding on for a linked collection and choose “Let them go on” in "
     "Routines."),
    ("set_source_count", {"raid_count": 2}, "They go on with the change."),
    ("add_search_source", {"search_query": "more finds"}, "They go on with the change."),
    ("replace_archive", {"playlist_id": "arc2"}, "They go on with the change."),
    ("set_drip", {"drip_count": 3}, None),
    ("set_auto_archive", {"value": False}, None),
])
def test_playlist_setup_takes_linked_routines_along(auth_client, api, workspace, op, fields, note):
    add_link(workspace, enabled=True)
    add_pair(workspace)
    source = add_source(workspace, "ext1")
    anchor = saved(workspace, "mine1")
    child = saved(workspace, TARGET, "drip", params={"drip_count": 3})
    graph = accept(workspace, graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}])),
                   {1: anchor.id, 2: child.id})
    db.session.commit()
    change = {"op": op, **fields}
    if op == "set_source_count":
        change["source_id"] = source.id
    reviewed, body = reviewed_body(auth_client, api, [change])
    assert [said for said in reviewed["notes"] if said.startswith(LINKED)] == ([LINKED + note] if note else [])

    response = put_settings(auth_client, api, body)

    assert response.status_code == 200, response.json
    if op == "set_auto_archive":
        assert not PlaylistPair.query.one().auto_archive_on_remove
    if fields.get("drip_enabled") is False:
        with pytest.raises(GraphError):
            validate_members(db.session, graph)
    else:
        assert set(validate_members(db.session, graph)) == {1, 2}


@pytest.mark.parametrize("more,needs", [
    ([], "add a source"),
    ([{"op": "set_drip", "drip_enabled": False}], "add a source, switch adding on for a linked collection"),
])
def test_playlist_setup_says_what_linked_routines_need_without_a_source(auth_client, api, workspace, more, needs):
    add_link(workspace, enabled=True)
    source = add_source(workspace, "ext1")
    collect, add = saved(workspace, TARGET, "raid"), saved(workspace, TARGET, "drip", params={"drip_count": 3})
    graph = accept(workspace, graph_args((1, [], [{"action": "collect"}]), (2, [1], [{"action": "add", "count": 3}])),
                   {1: collect.id, 2: add.id})
    db.session.commit()
    reviewed, body = reviewed_body(auth_client, api, [{"op": "remove_source", "source_id": source.id}, *more])
    assert (f"{LINKED}They stop. To start them again, {needs} and choose “Let them go on” in Routines."
            in reviewed["notes"])
    assert put_settings(auth_client, api, body).status_code == 200
    with pytest.raises(GraphError):
        validate_members(db.session, graph)


def test_playlist_setup_does_not_approve_a_linked_routine_somebody_edited(auth_client, api, workspace):
    source = add_source(workspace, "ext1")
    collect, shuffle = saved(workspace, TARGET, "raid"), saved(workspace, TARGET)
    graph = accept(workspace, graph_args((1, [], [{"action": "collect"}]), (2, [1], None)),
                   {1: collect.id, 2: shuffle.id})
    shuffle.target_playlist_name = "Renamed"
    db.session.commit()
    reviewed, body = reviewed_body(
        auth_client, api, [{"op": "set_source_count", "source_id": source.id, "raid_count": 2}])
    assert (f"{LINKED}They have stopped already. After this change they may still need “Let them go on” in Routines."
            in reviewed["notes"])
    assert put_settings(auth_client, api, body).status_code == 200
    # The other one took the change along. This one still needs the owner's look.
    assert unchanged(db.session, graph) == {1}
    with pytest.raises(GraphError, match="member_modified"):
        validate_members(db.session, graph)


def test_playlist_setup_does_not_stop_linked_routines_during_their_run(auth_client, api, workspace):
    link = add_link(workspace, enabled=True)
    anchor = saved(workspace, "mine1")
    child = saved(workspace, TARGET, "drip", params={"drip_count": 3})
    graph = accept(workspace, graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}])),
                   {1: anchor.id, 2: child.id})
    run = RoutineGraphRun(graph_id=graph.id, scheduled_for=datetime.now(timezone.utc), state="running")
    db.session.add(run)
    db.session.commit()
    _, body = reviewed_body(auth_client, api, [{"op": "set_drip", "drip_enabled": False}])
    refused = put_settings(auth_client, api, body)
    assert (refused.status_code, refused.json["error_code"]) == (409, "linked_run_under_way")
    db.session.expire_all()
    assert link.drip_enabled and ActivityLog.query.count() == 0
    run.state = "succeeded"
    db.session.commit()
    assert put_settings(auth_client, api, body).status_code == 200


def test_a_stale_save_answers_configuration_changed_with_its_changed_sections(auth_client, api, workspace):
    source = add_source(workspace, "ext1")
    context = get_context(auth_client, api)
    changes = [{"op": "set_source_count", "source_id": source.id, "raid_count": 2}]
    _, body = reviewed_body(auth_client, api, changes)
    add_link(workspace)
    add_pair(workspace)
    response = put_settings(auth_client, api, {**body, "section_digests": context["section_digests"]})
    reply = response.get_json()
    assert (response.status_code, reply["error_code"]) == (409, "configuration_changed")
    assert reply["changed_sections"] == ["collection", "archive"]
    assert reply["context"]["collection"]["playlist_id"] == "col1"
    assert reply["message"] == "These settings changed since your review. Review the changes again."
    assert UpstreamSource.query.one().raid_count == 5
    response = put_settings(auth_client, api, body)
    assert response.status_code == 409 and response.get_json()["changed_sections"] is None


def _earlier(token):
    return {**token, "issued_at": token["issued_at"] - 1}


@pytest.mark.parametrize("tamper, reason", [
    (lambda body: {**body, "acknowledgment": _earlier(body["acknowledgment"])}, "mismatch"),
    (lambda body: {**body, "acknowledgment": {**body["acknowledgment"], "signature": "f" * 64}}, "mismatch"),
    (lambda body: {**body, "changes": [{"op": "add_search_source", "search_query": "jazz"}]}, "mismatch"),
    (lambda body: {**body, "acknowledgment": {**body["acknowledgment"], "extra": 1}}, "malformed"),
    (lambda body: {**body, "acknowledgment": "signed"}, "malformed"),
    (lambda body: {**body, "acknowledgment": None}, "malformed"),
])
def test_a_tampered_or_mismatched_acknowledgment_is_refused(auth_client, api, tamper, reason):
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    response = put_settings(auth_client, api, tamper(body))
    reply = response.get_json()
    assert (response.status_code, reply["error_code"], reply["reason"]) == (409, "acknowledgment_invalid", reason)
    assert UpstreamSource.query.count() == 0 and ActivityLog.query.count() == 0


def test_an_expired_acknowledgment_is_refused(auth_client, api):
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    later = body["acknowledgment"]["issued_at"] + setup.ACK_MAX_AGE_S + 1
    with patch("raccoon.services.signed_digest.time.time", return_value=later):
        response = put_settings(auth_client, api, body)
    reply = response.get_json()
    assert (response.status_code, reply["reason"]) == (409, "expired")
    assert reply["message"] == "This review expired. Review the changes again."
    assert UpstreamSource.query.count() == 0


def test_a_save_while_the_target_is_locked_is_busy(auth_client, api, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setattr(setup, "LOCK_WAIT_S", 0.01)
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    held, release = Event(), Event()

    def another_owner():
        with playlist_lock(TARGET) as acquired:
            assert acquired
            held.set()
            assert release.wait(30)

    with ThreadPoolExecutor(max_workers=1) as pool:
        owner = pool.submit(another_owner)
        assert held.wait(10)
        try:
            response = put_settings(auth_client, api, body)
        finally:
            release.set()
        owner.result()
    assert response.status_code == 409
    assert response.get_json() == {
        "success": False, "error_code": "playlist_busy", "retryable": True, "category": "error",
        "message": "A routine or save is running on this playlist. Try again when it finishes.",
    }
    assert UpstreamSource.query.count() == 0


def test_a_failed_save_answers_save_failed(auth_client, api):
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    with patch.object(setup, "safe_commit", side_effect=RuntimeError("lost")):
        response = put_settings(auth_client, api, body)
    assert (response.status_code, response.get_json()["error_code"]) == (500, "save_failed")
    assert UpstreamSource.query.count() == 0


@pytest.mark.parametrize("path, method, body", [
    (IMPACT, "post", {"configuration_revision": "a" * 64, "changes": [{"op": "unlink_collection"}]}),
    (SETTINGS, "put", {"configuration_revision": "a" * 64, "changes": [{"op": "unlink_collection"}],
                       "acknowledgment": {}}),
    (CREATE, "post", {"purpose": "archive", "name": "Old Mix"}),
])
@pytest.mark.parametrize("token_state", ["missing", "expired"])
def test_csrf_refuses_writes_and_reviews_before_anything_runs(
    csrf_client, csrf_headers, path, method, body, token_state
):
    with patch("raccoon.routes.require_auth") as auth, \
            patch.object(setup.PlaylistSetupService, "impact") as impact, \
            patch.object(setup.PlaylistSetupService, "save") as save, \
            patch.object(setup.PlaylistSetupService, "create_playlist") as create:
        response = getattr(csrf_client, method)(path, json=body, headers=csrf_headers(token_state))
    assert response.status_code == 400 and response.get_json()["success"] is False
    for spy in (auth, impact, save, create):
        spy.assert_not_called()


def test_a_valid_csrf_token_reaches_the_view(csrf_client, csrf_headers, db_app, api):
    from tests.workspaces import saved_workspace, session_values

    workspace = saved_workspace("user123", "Test User")
    with csrf_client.session_transaction() as session:
        session.update(session_values(workspace))
    with as_user(api), patch("raccoon.routes.get_db_workspace", return_value=workspace):
        response = post_and_run(csrf_client, api,
            CREATE, json={"purpose": "archive", "name": "Old Mix"}, headers=csrf_headers("valid")
        )
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert response.get_json()["playlist"]["name"] == "Old Mix"


# --- Spotify creation ---------------------------------------------------------------------


def create(client, api, purpose="collection", name="  New Finds  "):
    with as_user(api):
        return post_and_run(client, api, CREATE, json={"purpose": purpose, "name": name})


def creations(api):
    return [call for call in api.calls if call[0] == "create_user_playlist"]


@pytest.mark.parametrize("purpose", ["collection", "archive"])
def test_creation_makes_one_private_playlist_with_the_exact_name_and_never_links(
    auth_client, api, workspace, purpose, scheduler_spies
):
    response = create(auth_client, api, purpose)
    assert response.status_code == 200 and response.accepted.status_code == 202
    reply = response.get_json()
    assert {key: reply[key] for key in ("success", "outcome", "playlist", "privacy_confirmed")} == {
        "success": True, "outcome": "created", "playlist": {"id": "Created1", "name": "New Finds"},
        "privacy_confirmed": True,
    }
    assert api.writes == [
        ("create_user_playlist", "New Finds", False, setup.DESCRIPTIONS[purpose]),
    ]
    activity = ActivityLog.query.one()
    assert (activity.activity_type, activity.playlist_id) == (ActivityType.PLAYLIST_SETUP_CREATE, TARGET)
    assert activity.metadata_json == {"purpose": purpose, "playlist_id": "Created1", "privacy_confirmed": True,
                                      "operation_id": response.operation["id"]}
    assert RaidPlaylistLink.query.count() == PlaylistPair.query.count() == Schedule.query.count() == 0
    assert_never_scheduled(scheduler_spies)


def test_an_optional_activity_failure_retains_verified_creation(auth_client, api):
    with patch("raccoon.services.activity_log_service.ActivityLog", side_effect=RuntimeError("log down")):
        response = create(auth_client, api)
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert response.operation["state"] == "succeeded"
    reply = response.get_json()
    assert {key: reply[key] for key in ("success", "outcome", "playlist", "privacy_confirmed")} == {
        "success": True, "outcome": "created", "playlist": {"id": "Created1", "name": "New Finds"},
        "privacy_confirmed": True,
    }


def test_a_privacy_failure_retains_created_identity_without_claiming_private(auth_client, api):
    original = api.create_user_playlist

    def public(name, **kwargs):
        return {**original(name, **kwargs), "public": True}

    api.create_user_playlist = public
    api.privacy_failure = SpotifyWriteUnverifiedError("lost")
    response = create(auth_client, api)
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert response.operation["state"] == "needs_attention"
    reply = response.get_json()
    assert reply["outcome"] == "created" and reply["playlist"]["id"] == "Created1"
    assert reply["privacy_confirmed"] is False and reply["creation_unknown"] is False
    assert len(creations(api)) == 1
    assert RaidPlaylistLink.query.count() == PlaylistPair.query.count() == 0


@pytest.mark.parametrize("purpose, seed, code", [
    ("collection", lambda workspace: add_link(workspace), "already_linked"),
    ("archive", lambda workspace: add_pair(workspace), "already_paired"),
])
def test_an_existing_link_or_pair_is_reported_before_any_spotify_write(
    auth_client, api, workspace, purpose, seed, code,
):
    row = seed(workspace)
    response = create(auth_client, api, purpose)
    reply = response.get_json()
    assert (response.status_code, reply["error_code"]) == (409, code)
    expected_id = row.raid_playlist_id if purpose == "collection" else row.archive_playlist_id
    assert reply["playlist"]["id"] == expected_id
    assert creations(api) == [] and api.writes == []
    other = "archive" if purpose == "collection" else "collection"
    assert create(auth_client, api, other).status_code == 200


UNKNOWN = ("We could not confirm whether the playlist was created. "
           "Check your Spotify playlists before creating another.")


@pytest.mark.parametrize("failure, status, code, outcome", [
    (SpotifyWriteUnverifiedError("timed out"), 502, "creation_unknown", "unknown"),
    (SpotifyForbiddenError("API error 403: Insufficient client scope"), 422, "creation_refused", "refused"),
    (SpotifyWriteRejectedError("API error 400: Bad name"), 422, "creation_refused", "refused"),
    (SpotifyTokenExpiredError("expired"), 401, "authentication_required", "refused"),
    (SpotifyAPIError("Unexpected error: boom"), 502, "creation_unknown", "unknown"),
    (RuntimeError("boom"), 502, "creation_unknown", "unknown"),
])
def test_each_creation_failure_maps_to_its_outcome_and_is_never_retried(
    auth_client, api, failure, status, code, outcome
):
    api.create_failure = failure
    response = create(auth_client, api)
    reply = response.get_json()
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert (reply["http_status"], reply["success"], reply["error_code"], reply["outcome"]) == (
        status, False, code, outcome)
    assert len(creations(api)) == 1 and ActivityLog.query.count() == 0
    if outcome == "unknown":
        assert reply["message"] == UNKNOWN
    if outcome == "refused":
        assert str(failure) not in reply["message"]
        assert "reason" not in reply


@pytest.mark.parametrize("failure", [
    SpotifyRateLimitError("slow", retry_after=12),
    SpotifyQuotaExceededError("quota", retry_after=3600),
])
def test_creation_defers_the_original_operation_until_the_retry_deadline(auth_client, api, failure):
    from datetime import datetime, timezone

    from raccoon.services.operations.repository import OperationRepository

    api.create_failure = failure
    before = datetime.now(timezone.utc)
    response = create(auth_client, api)
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert response.operation["state"] == "running" and response.get_json() is None
    repository = OperationRepository()
    stored = repository.get(response.operation["id"])
    document = stored.journal
    deferred = next(item for plan in document["plans"] for item in plan["batches"]
                    if item.get("next_attempt_at"))
    assert datetime.fromisoformat(deferred["next_attempt_at"]) > before
    assert stored.lease_owner is None and stored.lease_expires_at > before
    assert len(creations(api)) == 1 and ActivityLog.query.count() == 0


@pytest.mark.parametrize("answer", [{}, {"id": ""}, {"id": 5}, [], None, "Created"])
def test_a_creation_answer_without_an_id_is_unknown(auth_client, api, answer):
    def answered(name, public=False, description=""):
        api.calls.append(("create_user_playlist", name, public, description))
        return answer

    api.create_user_playlist = answered
    response = create(auth_client, api)
    reply = response.get_json()
    assert response.status_code == 200 and response.accepted.status_code == 202
    assert (reply["http_status"], reply["error_code"], reply["outcome"], reply["message"]) == (
        502, "creation_unknown", "unknown", UNKNOWN)
    assert ("update_playlist_details",) not in [call[:1] for call in api.calls]


def test_creation_is_limited_to_ten_a_minute(auth_client, api):
    statuses = [create(auth_client, api, name=f"Mix {index}").status_code for index in range(11)]
    assert statuses == [200] * 10 + [429]
    assert len(creations(api)) == 10


# --- Owned playlists ------------------------------------------------------------------------


def test_owned_playlists_include_hidden_ones_and_refresh_skips_the_cache(auth_client, api, workspace):
    from raccoon.models.db import PlaylistPreference

    with as_user(api):
        response = auth_client.get(PLAYLISTS)
    reply = response.get_json()
    assert response.status_code == 200 and reply["success"] is True
    ids = [playlist["id"] for playlist in reply["playlists"]]
    assert "foreign" not in ids and {"target", "collab", "col1"} <= set(ids)
    collab = next(playlist for playlist in reply["playlists"] if playlist["id"] == "collab")
    assert collab == {"id": "collab", "name": "Shared Collab", "track_count": 3,
                      "image_url": "https://img.invalid/collab.jpg", "owned": False}
    assert next(p for p in reply["playlists"] if p["id"] == "col1")["owned"] is True
    assert PlaylistPreference.query.count() == 0
    with as_user(api):
        auth_client.get(f"{PLAYLISTS}?refresh=1")
    assert [call for call in api.calls if call[0] == "get_user_playlists"] == [
        ("get_user_playlists", False), ("get_user_playlists", True),
    ]
    api.list_failure = SpotifyAPIError("down")
    with as_user(api):
        response = auth_client.get(PLAYLISTS)
    assert (response.status_code, response.get_json()["error_code"]) == (502, "spotify_unavailable")


# --- The page -----------------------------------------------------------------------------------


def test_an_acknowledgment_over_16384_bytes_is_a_validation_error(auth_client, api):
    # Bound: 16,384 bytes of compact JSON; this acknowledgment is 16,385.
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    with (
        patch("raccoon.routes.require_auth", autospec=True) as spotify,
        patch.object(setup.PlaylistSetupService, "save", autospec=True) as save,
    ):
        response = auth_client.put(SETTINGS, json={**body, "acknowledgment": {"k": "x" * (16_385 - 8)}})
    spotify.assert_not_called()
    save.assert_not_called()
    reply = response.get_json()
    assert response.status_code == 400 and reply["error_code"] == "invalid_request"
    assert "acknowledgment" in reply["message"] and "16,384 bytes" in reply["message"]
    assert UpstreamSource.query.count() == 0 and ActivityLog.query.count() == 0


def test_an_acknowledgment_of_exactly_16384_bytes_reaches_the_acknowledgment_check(auth_client, api):
    # Bound: 16,384 bytes of compact JSON is the last accepted size.
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    response = put_settings(auth_client, api, {**body, "acknowledgment": {"k": "x" * (16_384 - 8)}})
    reply = response.get_json()
    assert (response.status_code, reply["error_code"]) == (409, "acknowledgment_invalid")
    assert UpstreamSource.query.count() == 0 and ActivityLog.query.count() == 0


def test_missing_and_empty_acknowledgment_keep_their_distinct_responses(auth_client, api):
    _, body = reviewed_body(auth_client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    body.pop("acknowledgment")
    missing = put_settings(auth_client, api, body)
    assert (missing.status_code, missing.json["error_code"]) == (400, "invalid_request")
    empty = put_settings(auth_client, api, {**body, "acknowledgment": {}})
    assert (empty.status_code, empty.json["error_code"]) == (409, "acknowledgment_invalid")
    assert UpstreamSource.query.count() == 0 and ActivityLog.query.count() == 0
