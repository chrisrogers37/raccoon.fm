"""A broken Spotify connection is answered spotify_app_broken, and its requests never reach Spotify.

A refusal from Spotify marks the connection broken where the client raises it.
The request it reaches answers 401 spotify_app_broken, not retryable, never
"log in again"; so does every later request through a guard, before any
Spotify client is built. Connect, the app save and the session keep answering
while it is broken, and only a successful connect lets the workspace act and
its schedules run again.
"""

import time
from datetime import datetime, timezone
from unittest.mock import create_autospec, patch

import pytest

from raccoon.models.db import BlockingIncidentAlert, PlaylistSnapshot, Schedule, SpotifyConnection, db
from raccoon.services import account_closure
from raccoon.services.auth_service import AuthService
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotService
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.exceptions import (
    SpotifyAPIError,
    SpotifyAppRejected,
    SpotifyGrantRevoked,
    SpotifyReadTransientError,
    SpotifyUserNotAllowed,
)
from tests.paths import api_path
from tests.routes.test_core_routes import OTHER_APP_ID, PROFILE, session_of, spotify_callback
from tests.routes.test_core_routes import public_origin as public_origin
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.workspaces import break_connection

REASONS = ["app_rejected", "access_revoked", "user_not_allowed"]
# The web's Spotify client builder, behind every guarded route.
BUILD = "raccoon.routes.AuthService.get_authenticated_api"
# The fake refuses each token grant with these faults.
TOKEN_REFUSALS = {"app_rejected": "app_rejected", "access_revoked": "grant_revoked"}


def mark(client, reason):
    with client.application.app_context():
        break_connection(SpotifyConnection.query.one(), reason)


def health(app):
    with app.app_context():
        connection = SpotifyConnection.query.one()
        return connection.status, connection.broken_reason


def answer(response):
    body = response.get_json()
    return response.status_code, body["error_code"], body["retryable"]


@pytest.mark.parametrize("reason", REASONS)
def test_a_broken_connection_is_refused_before_any_spotify_client_is_built(auth_client, reason):
    mark(auth_client, reason)

    with patch(BUILD, autospec=True, side_effect=AssertionError("a Spotify client for a broken connection")):
        read = auth_client.get(api_path("/library"))
        review = auth_client.get(api_path("/playlist/alicemix/operation-review"))

    assert answer(read) == answer(review) == (401, "spotify_app_broken", False)


def test_a_migrated_binding_without_an_app_is_still_spotify_not_connected(auth_client):
    with auth_client.application.app_context():
        SpotifyConnection.query.update({
            "client_id": None, "status": "unchecked", "encrypted_refresh_token": None,
        })
        db.session.commit()

    assert answer(auth_client.get(api_path("/library")))[:2] == (401, "spotify_not_connected")


def test_connect_and_the_session_answer_while_broken_and_a_connect_lets_the_session_act_again(
    auth_client, public_origin
):
    mark(auth_client, "user_not_allowed")

    assert auth_client.get(api_path("/session")).get_json()["setup"]["spotify_app"] == "broken"
    assert "/authorize?" in auth_client.get("/spotify/connect").headers["Location"]
    assert answer(auth_client.get(api_path("/library")))[:2] == (401, "spotify_app_broken")

    spotify_callback(auth_client, profile={**PROFILE, "id": "user123"})

    with patch(BUILD, autospec=True, return_value=create_autospec(SpotifyAPI, instance=True)):
        assert auth_client.get(api_path("/library")).status_code == 200


@pytest.fixture
def connected(db_app, fake_spotify):
    """A session signed in to a workspace connected through the fake's app, before any access token."""
    ids = add_workspace()
    client = db_app.test_client()
    with client.session_transaction() as session:
        session.update(ids.session)
    return client, ids


@pytest.mark.parametrize(
    "where, reason",
    [
        ("refresh", "app_rejected"),
        ("refresh", "access_revoked"),
        ("401-retry", "app_rejected"),
        ("401-retry", "access_revoked"),
        ("403", "user_not_allowed"),
    ],
)
def test_a_refusal_reaching_the_request_reports_the_current_connection_state(
    db_app, fake_spotify, connected, where, reason
):
    client, ids = connected
    if where == "403":
        # The search reaches Spotify with nothing between it and the request's error handler.
        fake_spotify.config["FAULTS"].arm({"operation": "GET /search", "kind": "user_not_allowed"})
        response = client.post(api_path("/workshop/search"), json={"query": "anything"})
    else:
        fake_spotify.config["FAULTS"].arm({"operation": "POST /api/token", "kind": TOKEN_REFUSALS[reason]})
        if where == "401-retry":
            # Spotify rejects the access token, so the client refreshes inside its 401 retry.
            with client.session_transaction() as session:
                session["spotify_token"] = {
                    "access_token": "not-a-fake-token", "token_type": "Bearer", "expires_at": time.time() + 3600,
                    **ids.binding,
                }
            response = client.get(api_path("/playlist/alicemix/operation-review"))
        else:
            # No access token in the session: the client refreshes as require_auth builds it.
            response = client.get(api_path("/library"))

    if reason == "access_revoked":
        assert answer(response) == (401, "spotify_not_connected", False)
        assert health(db_app) == ("unchecked", None)
    else:
        assert answer(response) == (401, "spotify_app_broken", False)
        assert health(db_app) == ("broken", reason)


@pytest.mark.parametrize("path", ["/routines", "/library", "/user-playlists"])
@pytest.mark.parametrize(("fault", "failure_type", "expected_response", "health_after", "incidents"), [
    ("grant_revoked", SpotifyGrantRevoked, (401, "spotify_not_connected", False), ("unchecked", None), []),
    ("app_rejected", SpotifyAppRejected, (401, "spotify_app_broken", False), ("broken", "app_rejected"),
     ["spotify_unavailable"]),
    ("unavailable", SpotifyReadTransientError, (500, "internal_error", None), ("ok", None), ["spotify_unavailable"]),
], ids=["invalid-grant", "invalid-client", "provider-unavailable"])
def test_list_read_refreshes_a_token_that_expired_after_client_construction(
    db_app, fake_spotify, connected, mocker, monkeypatch, path, fault, failure_type, expected_response, health_after,
    incidents,
):
    client, ids = connected
    with client.session_transaction() as session:
        session["spotify_token"] = {
            "access_token": "valid-at-construction", "token_type": "Bearer", "expires_at": time.time() + 3600,
            **ids.binding,
        }
    build = AuthService.get_authenticated_api
    token_checks = []

    def expire_after_build(*args, **kwargs):
        api = build(*args, **kwargs)
        assert not api.token_info.is_expired
        api.token_info.expires_at = time.time() - 1
        token_checks.append(mocker.spy(api, "_ensure_valid_token"))
        return api

    if fault == "unavailable":
        monkeypatch.setitem(fake_spotify.view_functions, "token", lambda: ("", 503))
    else:
        fake_spotify.config["FAULTS"].arm({"operation": "POST /api/token", "kind": fault})
    with patch(BUILD, side_effect=expire_after_build):
        response = client.get(api_path(path))

    assert len(token_checks) == 1
    failure = token_checks[0].spy_exception
    if fault != "unavailable":
        assert type(failure) is SpotifyAPIError
        failure = failure.__cause__
    assert isinstance(failure, failure_type)
    body = response.get_json()
    assert (response.status_code, body["error_code"], body.get("retryable")) == expected_response
    assert health(db_app) == health_after
    with db_app.app_context():
        assert (db.session.get(SpotifyConnection, ids.connection).encrypted_refresh_token is None) == (
            fault == "grant_revoked"
        )
        assert list(db.session.scalars(db.select(BlockingIncidentAlert.incident_code))) == incidents


@pytest.fixture
def daily_schedule(auth_client):
    with auth_client.application.app_context():
        row = Schedule(
            workspace_id=session_of(auth_client)["workspace_id"], job_type="shuffle", target_playlist_id="target",
            algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", timezone="UTC",
        )
        db.session.add(row)
        db.session.commit()
        return row.id


def next_fire(app, schedule_id):
    """The scheduler's fire for the schedule's next slot: admitted, or skipped with its code."""
    with app.app_context():
        row = db.session.get(Schedule, schedule_id)
        cadence = build_cadence(row)
        due = cadence.trigger.get_next_fire_time(None, datetime.now(timezone.utc))
        result = admit_scheduled(OperationRepository(), row.id, cadence.fingerprint, due, revalidate_due=True)
        return result.code or result.state


@pytest.mark.parametrize(
    "reason, new_app, failure",
    [
        ("app_rejected", True, SpotifyAppRejected("refused", error="invalid_client")),
        ("access_revoked", False, SpotifyGrantRevoked("refused", error="invalid_grant")),
        ("user_not_allowed", False, SpotifyUserNotAllowed("not registered")),
    ],
    ids=REASONS,
)
def test_a_broken_app_stays_paused_through_its_fix_until_a_connect_succeeds(
    auth_client, public_origin, daily_schedule, reason, new_app, failure
):
    app = auth_client.application
    mark(auth_client, reason)
    if new_app:
        saved = auth_client.put(api_path("/workspace/spotify-app"), json={"dashboard_url": f"https://developer.spotify.com/dashboard/{OTHER_APP_ID}"})
        assert saved.get_json()["status"] == "unchecked"
    assert next_fire(app, daily_schedule) == "app_broken"

    failed = spotify_callback(auth_client, failure=failure)

    assert failed.headers["Location"] == ("/setup/4" if new_app else "/setup/problem")
    assert health(app) == ("broken", reason)
    assert next_fire(app, daily_schedule) == "app_broken"

    spotify_callback(auth_client, profile={**PROFILE, "id": "user123"})

    assert health(app) == ("ok", None)
    assert next_fire(app, daily_schedule) == "admitted"


def shown(client):
    """What the account status says about the connection: whether it can act, and whether it is broken."""
    account = client.get(api_path("/account/status")).get_json()
    return account["connected"], account["broken"]


def saved(app):
    """What the workspace keeps about a playlist: its snapshots, and where its routine points."""
    with app.app_context():
        return ([row.track_uris for row in PlaylistSnapshot.query.all()],
                [(row.target_playlist_id, row.is_enabled) for row in Schedule.query.all()])


@pytest.fixture
def saved_playlist(auth_client, daily_schedule):
    with auth_client.application.app_context():
        PlaylistSnapshotService.create_snapshot(
            session_of(auth_client)["workspace_id"], "target", "Target", ["spotify:track:" + "1" * 22], "manual",
        )
    return ([["spotify:track:" + "1" * 22]], [("target", True)])


@pytest.mark.parametrize("reason", REASONS)
def test_a_disconnect_from_a_broken_connection_withdraws_it_and_deletes_what_was_kept(
    auth_client, saved_playlist, reason
):
    app = auth_client.application
    assert shown(auth_client) == (True, False)
    mark(auth_client, reason)
    assert shown(auth_client) == (False, True)
    assert saved(app) == saved_playlist

    assert auth_client.post(api_path("/account/disconnect")).status_code == 200

    assert shown(auth_client) == (False, False)
    assert health(app) == ("unchecked", None)
    with app.app_context():
        assert account_closure.maintain_page(db.session)["grants_failed"] == 0
    assert saved(app) == ([], [("", False)])


@pytest.mark.parametrize("reason, new_app", [("app_rejected", True), ("user_not_allowed", False)])
def test_a_reconnect_of_a_broken_connection_keeps_everything(
    auth_client, public_origin, saved_playlist, reason, new_app
):
    mark(auth_client, reason)
    if new_app:
        dashboard_url = f"https://developer.spotify.com/dashboard/{OTHER_APP_ID}"
        auth_client.put(api_path("/workspace/spotify-app"), json={"dashboard_url": dashboard_url})
        assert shown(auth_client) == (False, True)

    spotify_callback(auth_client, profile={**PROFILE, "id": "user123"})

    assert shown(auth_client) == (True, False)
    assert saved(auth_client.application) == saved_playlist


def test_a_reconnect_with_an_account_that_is_not_on_the_apps_list_leaves_the_schedules_running(
    auth_client, public_origin, daily_schedule
):
    app = auth_client.application

    refused = spotify_callback(auth_client, failure=SpotifyUserNotAllowed("not registered"))

    assert refused.headers["Location"] == "/setup/4"
    assert health(app) == ("ok", None)
    assert next_fire(app, daily_schedule) == "admitted"
