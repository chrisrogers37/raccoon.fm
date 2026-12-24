"""PUT /api/workspace/spotify-app: a workspace saves the Spotify app it connects through."""

import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from flask_session.redis import RedisSessionInterface
from redis import Redis
from sqlalchemy import event
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from config import TestConfig
from raccoon import create_app
from raccoon.models.db import SpotifyConnection, User, Workspace, db
from raccoon.services.base import lock_workspace_inventory
from raccoon.services.credential_refresher import CredentialRefresher, serialize_refresh
from raccoon.services.token_service import TokenService
from raccoon.services.user_service import UserService
from raccoon.spotify.auth import SpotifyAuthManager, TokenInfo
from raccoon.spotify.dispatch_guard import authorize_spotify_wire
from raccoon.spotify.exceptions import SpotifyAppRejected, SpotifyRefreshUnavailable
from tests.paths import api_path
from tests.routes.test_core_routes import (
    EXCHANGE,
    PROFILE,
    exchanged,
    flow_of,
    set_flow,
    spotify_callback,
    start_connect,
)
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import RotatingSpotify, failing_commits
from tests.services.test_scheduler_state_lock import threaded_app as threaded_app
from tests.workspaces import make_workspace, session_values

PATH = api_path("/workspace/spotify-app")
APP = "0123456789abcdef0123456789abcdef"
OTHER_APP = "fedcba9876543210fedcba9876543210"


def dashboard(app_id):
    return f"https://developer.spotify.com/dashboard/{app_id}"


def signed_in(app, *, client_id=None, **connection):
    """A client signed in to a new workspace: with ``client_id``, one whose connection holds that app."""
    with app.app_context():
        if client_id is None:
            workspace = Workspace(user=User(display_name="Alice", google_sub=f"google-{uuid4().hex}"))
            db.session.add(workspace)
            db.session.flush()
        else:
            workspace = make_workspace(f"spotify-{uuid4().hex}", "Alice", client_id=client_id, **connection)
        db.session.commit()
        values = session_values(workspace, access_token=None)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess.update(values)
    return client


def connection_of(app, client):
    with client.session_transaction() as sess:
        workspace_id = sess["workspace_id"]
    with app.app_context():
        row = db.session.get(Workspace, workspace_id).spotify_connection
        return None if row is None else {column.name: getattr(row, column.name) for column in row.__table__.columns}


def test_saving_needs_a_signed_in_person(db_app):
    response = db_app.test_client().put(PATH, json={"dashboard_url": dashboard(APP)})
    assert response.status_code == 401


@pytest.mark.parametrize("suffix", ["", "/", "/settings", "/settings/"])
def test_staging_a_dashboard_link_keeps_only_the_public_id_in_the_session(db_app, suffix):
    client = signed_in(db_app)
    set_flow(client, {"connect_notice": "access_denied"})
    response = client.put(PATH, json={"dashboard_url": dashboard(APP.upper()) + suffix})

    assert (response.status_code, response.json["status"]) == (200, "unchecked")
    assert APP not in response.get_data(as_text=True).lower()
    assert connection_of(db_app, client) is None
    flow = flow_of(client)
    assert flow["candidate"]["client_id"] == APP
    assert "connect_notice" not in flow
    with client.session_transaction() as saved:
        assert "spotify_app_candidate" not in saved
    setup = client.get(api_path("/session")).json["setup"]
    assert (setup["spotify_app"], setup["spotify_app_pending"]) == ("unchecked", True)
    assert setup["spotify_connected"] is False
    assert client.get(api_path("/library")).json["error_code"] == "spotify_not_connected"


@pytest.mark.parametrize("body", [
    None, {}, [APP], {"client_id": APP}, {"dashboard_url": APP}, {"dashboard_url": None},
    {"dashboard_url": 123}, {"dashboard_url": dashboard(APP), "client_secret": OTHER_APP},
    {"dashboard_url": dashboard(APP) + "?client_secret=" + OTHER_APP},
    {"dashboard_url": dashboard(APP) + "#" + OTHER_APP}, {"dashboard_url": dashboard(APP) + "/extra"},
    {"dashboard_url": dashboard(APP).replace("https:", "http:")},
    {"dashboard_url": dashboard(APP).replace(".com/", ".com.example/")},
    {"dashboard_url": dashboard(APP).replace(".com/", ".com@example.com/")},
    {"dashboard_url": dashboard(APP).replace(".com/", ".com:443/")},
    {"dashboard_url": dashboard(APP).replace("/dashboard/", "/other/")},
    {"dashboard_url": dashboard(APP[:-1])}, {"dashboard_url": dashboard(APP + "0")},
    {"dashboard_url": dashboard(APP) + "\n"},
])
def test_invalid_input_is_never_reflected_logged_staged_or_persisted(db_app, raccoon_logs, body):
    client = signed_in(db_app)
    response = client.put(PATH, json=body)

    assert (response.status_code, response.json["error_code"]) == (400, "invalid_dashboard_url")
    assert response.json["retryable"] is False
    for marker in (APP, OTHER_APP):
        assert marker not in response.get_data(as_text=True)
        assert marker not in raccoon_logs.text
    assert connection_of(db_app, client) is None
    assert flow_of(client) == {}


def test_an_expired_candidate_cannot_start_or_complete_an_exchange(db_app, monkeypatch):
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    client = signed_in(db_app)
    client.put(PATH, json={"dashboard_url": dashboard(APP)})
    pending = start_connect(client)
    flow = flow_of(client)
    expired = time.time() - 1
    flow["candidate"]["expires_at"] = flow["expires_at"] = expired
    set_flow(client, flow)
    with patch(EXCHANGE) as exchange:
        client.get("/spotify/callback", query_string={"state": pending["state"], "code": "test"})
        exchange.assert_not_called()
    assert client.get("/spotify/connect").location == "/setup/3"
    setup = client.get(api_path("/session")).json["setup"]
    assert (setup["spotify_app"], setup["spotify_app_pending"]) == ("none", False)
    assert setup["connect_notice"] == "invalid_state"
    assert connection_of(db_app, client) is None


def test_an_attempt_from_the_old_login_session_must_restart(db_app):
    client = signed_in(db_app)
    with client.session_transaction() as login:
        login["spotify_connect"] = {"state": "old-state"}
        login["spotify_app_candidate"] = {"client_id": APP, "expires_at": time.time() + 900}

    assert client.get("/spotify/connect").location == "/setup/3"
    with patch(EXCHANGE) as exchange:
        reply = client.get("/spotify/callback", query_string={"state": "old-state", "code": "test"})
    assert reply.location == "/setup/4"
    exchange.assert_not_called()
    assert connection_of(db_app, client) is None


def test_two_workspaces_can_stage_one_app_and_only_the_verified_callback_claims_it(db_app, monkeypatch):
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    first, second = signed_in(db_app), signed_in(db_app)
    for client in (first, second):
        assert client.put(PATH, json={"dashboard_url": dashboard(APP)}).status_code == 200
    assert connection_of(db_app, first) is None and connection_of(db_app, second) is None
    assert spotify_callback(second).location == "/"
    assert spotify_callback(first, profile={"id": "other-account"}).location == "/setup/4"

    assert connection_of(db_app, first) is None
    assert connection_of(db_app, second)["client_id"] == APP
    assert first.get(api_path("/session")).json["setup"]["connect_notice"] == "app_in_use_elsewhere"
    first.put(PATH, json={"dashboard_url": dashboard(OTHER_APP)})
    assert spotify_callback(first, profile={"id": "other-account"}).location == "/"


def test_replacement_requires_a_grant_for_the_same_account_and_keeps_the_old_app_until_success(db_app, monkeypatch):
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    client = signed_in(db_app, client_id=APP)
    before = connection_of(db_app, client)
    client.put(PATH, json={"dashboard_url": dashboard(OTHER_APP)})
    setup = client.get(api_path("/session")).json["setup"]
    assert (setup["spotify_app"], setup["spotify_app_pending"], setup["spotify_connected"]) == ("ok", True, True)
    assert connection_of(db_app, client) == before
    spotify_callback(client)
    assert client.get(api_path("/session")).json["setup"]["connect_notice"] == "wrong_spotify_account"
    assert connection_of(db_app, client) == before
    state = start_connect(client)["state"]
    token, profile = exchanged({**PROFILE, "id": before["spotify_id"]})
    token.pop("refresh_token")
    with patch(EXCHANGE, return_value=(token, profile)):
        client.get("/spotify/callback", query_string={"code": "test", "state": state})
    assert connection_of(db_app, client) == before
    assert spotify_callback(client, profile=profile).location == "/"
    after = connection_of(db_app, client)
    assert (after["client_id"], after["spotify_id"]) == (OTHER_APP, before["spotify_id"])
    assert after["encrypted_refresh_token"] != before["encrypted_refresh_token"]
    assert after["credential_generation"] == before["credential_generation"] + 1
    assert client.get(api_path("/session")).json["setup"]["spotify_app_pending"] is False


@pytest.fixture
def postgres_app(postgres_repository, monkeypatch, tmp_path):
    """The app on the test PostgreSQL schema."""
    engine = postgres_repository.engine
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS", {"execution_options": engine.get_execution_options()})
    app = create_app("testing")
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def backend_app(request):
    return request.getfixturevalue("db_app" if request.param == "sqlite" else "postgres_app")


@pytest.fixture(params=["threaded_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def flow_race_app(request, monkeypatch):
    app = request.getfixturevalue(request.param)
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    return app


def same_session(app, client):
    other = app.test_client()
    name = app.config["SESSION_COOKIE_NAME"]
    other.set_cookie(name, client.get_cookie(name).value)
    return other


@pytest.mark.parametrize("new_app", [APP, OTHER_APP], ids=["same-app", "different-app"])
def test_restaging_during_exchange_prevents_the_previous_claim(flow_race_app, new_app):
    client = signed_in(flow_race_app)
    tab = same_session(flow_race_app, client)
    assert client.put(PATH, json={"dashboard_url": dashboard(APP)}).status_code == 200
    original = start_connect(client)

    def stage_and_cancel():
        assert tab.put(PATH, json={"dashboard_url": dashboard(new_app)}).status_code == 200
        state = start_connect(tab)["state"]
        reply = tab.get("/spotify/callback", query_string={"state": state, "error": "access_denied"})
        assert reply.location == "/setup/4"
        return flow_of(tab)

    with ThreadPoolExecutor(max_workers=1) as pool:
        def exchange(*args, **kwargs):
            nonlocal newer_flow
            newer_flow = pool.submit(stage_and_cancel).result(timeout=10)
            return exchanged()

        newer_flow = None
        with patch(EXCHANGE, side_effect=exchange):
            response = client.get("/spotify/callback", query_string={"state": original["state"], "code": "test"})

    assert response.location == "/setup/4"
    assert connection_of(flow_race_app, client) is None
    assert newer_flow["candidate"]["client_id"] == new_app
    assert newer_flow["connect_notice"] == "access_denied"
    assert flow_of(client) == newer_flow
    client.get("/spotify/callback", query_string={"state": original["state"], "code": "test"})
    assert flow_of(client) == newer_flow
    assert spotify_callback(client).location == "/"
    assert connection_of(flow_race_app, client)["client_id"] == new_app


def test_a_successful_callback_keeps_a_new_stage_after_its_commit(flow_race_app):
    client = signed_in(flow_race_app)
    tab = same_session(flow_race_app, client)
    client.put(PATH, json={"dashboard_url": dashboard(APP)})
    connect = UserService.connect_spotify

    with ThreadPoolExecutor(max_workers=1) as pool:
        def commit_then_stage(*args, **kwargs):
            binding = connect(*args, **kwargs)
            staged = pool.submit(tab.put, PATH, json={"dashboard_url": dashboard(OTHER_APP)}).result(timeout=10)
            assert staged.status_code == 200
            return binding

        with patch.object(UserService, "connect_spotify", side_effect=commit_then_stage):
            assert spotify_callback(client).location == "/"

    assert connection_of(flow_race_app, client)["client_id"] == APP
    assert flow_of(client)["candidate"]["client_id"] == OTHER_APP
    assert spotify_callback(client).location == "/"
    assert connection_of(flow_race_app, client)["client_id"] == OTHER_APP


def test_provider_refusal_marks_only_the_current_verified_app_on_file_sqlite(threaded_app, monkeypatch):
    monkeypatch.setitem(threaded_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    client = signed_in(threaded_app, client_id=APP)
    reply = spotify_callback(client, failure=SpotifyAppRejected("refused"))

    assert reply.location == "/setup/problem"
    assert connection_of(threaded_app, client)["broken_reason"] == "app_rejected"


def test_redis_keeps_flow_and_login_keys_separate_and_bounds_active_ttl(db_app, monkeypatch):
    stored, lifetimes = {}, {}
    redis = Mock(spec=Redis)

    def put(name, value, ex):
        stored[name], lifetimes[name] = value, ex
        return True

    redis.set.side_effect = put
    redis.get.side_effect = stored.get
    redis.delete.side_effect = lambda key: stored.pop(key, None)
    monkeypatch.delitem(db_app.extensions, "spotify_flow_cache", raising=False)
    monkeypatch.setattr(db_app, "session_interface", RedisSessionInterface(
        db_app, client=redis, key_prefix=db_app.config["SESSION_KEY_PREFIX"], permanent=False,
    ))
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    client = signed_in(db_app)
    assert client.put(PATH, json={"dashboard_url": dashboard(APP)}).status_code == 200
    state = start_connect(client)["state"]
    key = next(key for key in stored if key.startswith("spotify-oauth:"))
    assert 0 < lifetimes[key] <= 900
    with client.session_transaction() as login:
        assert login.sid not in key
        assert "spotify_connect" not in login and "spotify_app_candidate" not in login
    client.get("/spotify/callback", query_string={"state": state, "error": "access_denied"})
    assert "attempt" not in flow_of(client)
    assert lifetimes[f"{key}:notice"] == int(db_app.permanent_session_lifetime.total_seconds())
    assert spotify_callback(client).location == "/"
    assert key not in stored and f"{key}:notice" not in stored


def test_a_legacy_binding_requires_a_fresh_link_and_the_original_account(db_app, monkeypatch):
    from raccoon.models.db import SpotifyConnection

    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    client = signed_in(db_app, client_id=APP)
    with db_app.app_context():
        row = SpotifyConnection.query.one()
        row.client_id = None
        row.status = "unchecked"
        row.encrypted_refresh_token = None
        db.session.commit()
        original_account = row.spotify_id
    setup = client.get(api_path("/session")).json["setup"]
    assert (setup["spotify_app"], setup["spotify_connected"], setup["spotify_app_pending"]) == ("none", False, False)
    assert client.get("/spotify/connect").location == "/setup/3"
    client.put(PATH, json={"dashboard_url": dashboard(OTHER_APP)})
    assert spotify_callback(client, profile={"id": "different"}).location == "/setup/4"
    assert client.get(api_path("/session")).json["setup"]["connect_notice"] == "wrong_spotify_account"
    assert connection_of(db_app, client)["client_id"] is None
    assert spotify_callback(client, profile={"id": original_account}).location == "/"
    assert connection_of(db_app, client)["client_id"] == OTHER_APP


@pytest.mark.parametrize("change", ["flow", "credential"])
@pytest.mark.parametrize("blocked_method", ["POST", "GET"])
def test_callback_rechecks_attempt_at_socket_write(flow_race_app, monkeypatch, change, blocked_method):
    app = flow_race_app
    client = signed_in(app, client_id=APP)
    tab = same_session(app, client)
    pending = start_connect(client)
    original = connection_of(app, client)
    writes = []

    class Spotify(BaseHTTPRequestHandler):
        def do_POST(self):
            writes.append("POST")
            self.rfile.read(int(self.headers["Content-Length"]))
            body = b'{"access_token":"fixture","token_type":"Bearer","expires_in":3600}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            writes.append("GET")
            self.send_error(500)

    def supersede():
        if change == "flow":
            assert start_connect(tab)["state"] != pending["state"]
        else:
            with app.app_context():
                connection = db.session.get(SpotifyConnection, original["id"])
                connection.credential_generation += 1
                db.session.commit()

    with ThreadingHTTPServer(("127.0.0.1", 0), Spotify) as server, ThreadPoolExecutor(max_workers=2) as pool:
        serving = pool.submit(server.serve_forever, 0.01)
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(SpotifyAuthManager, "_TOKEN_URL", f"{origin}/token")
        monkeypatch.setattr("raccoon.spotify.http_client.BASE_URL", origin)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        reservations = iter(["POST", "GET"])

        @contextmanager
        def before_socket_write():
            if next(reservations) == blocked_method:
                pool.submit(supersede).result(timeout=10)
            with authorize_spotify_wire():
                yield

        monkeypatch.setattr("raccoon.spotify.transport.authorize_spotify_wire", before_socket_write)
        try:
            response = client.get("/spotify/callback", query_string={"state": pending["state"], "code": "fixture"})
        finally:
            server.shutdown()
            serving.result(timeout=10)

    assert response.location == "/setup/4"
    assert writes == (["POST"] if blocked_method == "GET" else [])
    assert connection_of(app, client)["credential_generation"] == original["credential_generation"] + (
        change == "credential"
    )


def test_same_app_callback_waits_for_refresh_rotation(flow_race_app, monkeypatch):
    app = flow_race_app
    client = signed_in(app, client_id=APP)
    original = connection_of(app, client)
    pending = start_connect(client)
    answering, release, waiting, workspace_locked = Event(), Event(), Event(), Event()

    class HeldRefresh:
        def refresh_token(self, token):
            answering.set()
            assert release.wait(30)
            return TokenInfo(
                access_token="rotated-access", token_type="Bearer",
                expires_at=time.time() + 3600, refresh_token="rotated",
            )

    def refresh():
        with app.app_context():
            CredentialRefresher(
                HeldRefresh(),
                connection_id=original["id"],
                client_id=APP,
                credential_generation=original["credential_generation"],
                control_generation=original["control_generation"],
            ).refresh_token()

    @contextmanager
    def observe_refresh_lock(engine, connection_id):
        assert connection_id == original["id"]
        waiting.set()
        with serialize_refresh(engine, connection_id):
            yield

    def observe_workspace_lock(workspace_id):
        workspace_locked.set()
        lock_workspace_inventory(workspace_id)

    monkeypatch.setattr("raccoon.services.user_service.serialize_refresh", observe_refresh_lock)
    monkeypatch.setattr("raccoon.services.user_service.lock_workspace_inventory", observe_workspace_lock)
    token, profile = exchanged({**PROFILE, "id": original["spotify_id"]})
    token.pop("refresh_token")
    with patch(EXCHANGE, return_value=(token, profile)), ThreadPoolExecutor(max_workers=2) as pool:
        rotating = pool.submit(refresh)
        try:
            if not answering.wait(10):
                rotating.result(timeout=1)
                pytest.fail("Refresh did not reach the provider fixture")
            reconnect = pool.submit(
                client.get, "/spotify/callback", query_string={"state": pending["state"], "code": "fixture"}
            )
            assert waiting.wait(10)
            assert not workspace_locked.is_set()
            assert not reconnect.done()
        finally:
            release.set()
        rotating.result(timeout=10)
        assert reconnect.result(timeout=10).location == "/"

    current = connection_of(app, client)
    assert current["credential_generation"] == original["credential_generation"] + 1
    with app.app_context():
        assert TokenService.decrypt_token(current["encrypted_refresh_token"]) == "rotated"


@pytest.mark.parametrize("callback_commits", [True, False], ids=["commit", "rollback"])
def test_same_app_callback_preserves_unsaved_rotation(flow_race_app, callback_commits):
    app = flow_race_app
    with app.app_context():
        ciphertext = TokenService.encrypt_token("test-refresh-token")
    client = signed_in(app, client_id=APP, encrypted_refresh_token=ciphertext)
    original = connection_of(app, client)
    pending = start_connect(client)
    spotify = RotatingSpotify("test-refresh-token")

    def refresh(connection):
        with app.app_context():
            return CredentialRefresher(
                spotify, connection["id"], client_id=APP,
                credential_generation=connection["credential_generation"],
                control_generation=connection["control_generation"],
            ).refresh_token()

    with app.app_context():
        fail_rotation = failing_commits(2)
        try:
            refresh(original)
        finally:
            event.remove(Session, "before_commit", fail_rotation)
    assert connection_of(app, client) == original
    assert spotify.live == {"refresh-2"}

    def refuse_callback_commit(storage):
        assert storage is db.session()
        raise OperationalError("COMMIT", {}, Exception("connection lost"))

    token, profile = exchanged({**PROFILE, "id": original["spotify_id"]})
    token.pop("refresh_token")
    query = {"state": pending["state"], "code": "fixture"}
    if not callback_commits:
        event.listen(Session, "before_commit", refuse_callback_commit, once=True)
    try:
        with patch(EXCHANGE, return_value=(token, profile)):
            response = client.get("/spotify/callback", query_string=query)
    finally:
        if not callback_commits:
            event.remove(Session, "before_commit", refuse_callback_commit)

    current = connection_of(app, client)
    if callback_commits:
        assert response.location == "/"
        assert current["credential_generation"] == original["credential_generation"] + 1
        with pytest.raises(SpotifyRefreshUnavailable):
            refresh(original)
        with app.app_context():
            assert TokenService.decrypt_token(current["encrypted_refresh_token"]) == "refresh-2"
    else:
        assert response.location == "/setup/4"
        assert flow_of(client)["connect_notice"] == "authentication_failed"
        assert current == original

    with patch(EXCHANGE) as exchange:
        assert client.get("/spotify/callback", query_string=query).location == "/setup/4"
        exchange.assert_not_called()
    assert connection_of(app, client) == current
    refresh(current)
    assert spotify.presented == ["test-refresh-token", "refresh-2"]
    refreshed = connection_of(app, client)
    with app.app_context():
        assert TokenService.decrypt_token(refreshed["encrypted_refresh_token"]) == "refresh-3"
