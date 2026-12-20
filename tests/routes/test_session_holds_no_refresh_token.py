"""The session never holds a Spotify refresh token: the Spotify connection is its only home.

The session keeps the access token and its expiry, a cache, bound to the
connection it was issued for. A request without a usable one gets one from
the stored refresh token, and a workspace without a stored token is not
connected.
"""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from flask import request, session
from sqlalchemy.exc import OperationalError

from raccoon.models.db import User, db
from raccoon.routes import get_db_workspace, require_auth
from raccoon.services import credential_refresher
from raccoon.services.token_service import TokenService
from tests.paths import api_path
from tests.routes.test_core_routes import google_callback
from tests.workspaces import make_workspace, session_values, workspace_of

REFRESH_KEYS = {"refresh_token", "encrypted_refresh_token"}
BINDING_KEYS = {"connection_id", "credential_generation", "spotify_id"}
EXPIRED = {"access_token": "expired-5d41", "token_type": "Bearer", "expires_at": 0}


@pytest.fixture
def spotify_app(db_app):
    """The app, with no refresh token kept in this process before or after the test."""
    credential_refresher._kept.clear()
    yield db_app
    credential_refresher._kept.clear()


def reply(status, body):
    response = requests.Response()
    response.status_code, response._content = status, json.dumps(body).encode()
    return response


class Spotify:
    """Spotify's token endpoint and Web API, answered here: every grant issues a new refresh token."""

    def __init__(self, monkeypatch):
        self.grants, self.presented = [], []
        # A token request inside a request's Spotify deadline goes through a Session, as every API call does.
        monkeypatch.setattr("raccoon.spotify.auth.requests.post", self.token)
        monkeypatch.setattr("requests.sessions.Session.request", self.request)

    def request(self, method, url, **kwargs):
        # Patched onto requests.Session as a bound method, so the session is not passed.
        if url.endswith("/api/token"):
            return self.token(url, **kwargs)
        if url.endswith("/v1/me/playlists"):
            return reply(200, {"items": [], "next": None})
        return self.web_api()

    def token(self, url, data=None, **kwargs):
        self.grants.append(data["grant_type"])
        if data["grant_type"] == "refresh_token":
            self.presented.append(data["refresh_token"])
        number = len(self.grants)
        return reply(200, {"access_token": f"access-{number}", "token_type": "Bearer", "expires_in": 3600,
                           "refresh_token": f"refresh-{number}"})

    def web_api(self):
        return reply(200, {"id": "alice", "display_name": "Alice"})


def add_workspace(spotify_id="alice", refresh_token="refresh-0"):
    workspace = make_workspace(
        spotify_id, encrypted_refresh_token=TokenService.encrypt_token(refresh_token) if refresh_token else None,
    )
    db.session.commit()
    return workspace


def stored(spotify_id="alice"):
    db.session.expire_all()
    return TokenService.decrypt_token(workspace_of(spotify_id).spotify_connection.encrypted_refresh_token)


def session_of(client):
    with client.session_transaction() as sess:
        return dict(sess)


def signed_in(app, workspace):
    """A client signed in as the workspace's person, holding no access token."""
    identity = session_values(workspace, access_token=None)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess.update(identity)
    return client


def staged_connect(app, monkeypatch):
    monkeypatch.setitem(app.config, "PUBLIC_ORIGIN", "http://127.0.0.1:5000")
    workspace = make_workspace(None, "Alice", encrypted_refresh_token=None)
    db.session.commit()
    client = signed_in(app, workspace)
    client_id = "a" * 32
    response = client.put(api_path("/workspace/spotify-app"), json={
        "dashboard_url": f"https://developer.spotify.com/dashboard/{client_id}",
    })
    assert response.status_code == 200
    authorize = client.get("/spotify/connect")
    return client, parse_qs(urlsplit(authorize.location).query)["state"][0]


def test_a_connect_stores_the_refresh_token_in_the_connection_row_only(spotify_app, monkeypatch):
    spotify = Spotify(monkeypatch)
    client, state = staged_connect(spotify_app, monkeypatch)
    response = client.get("/spotify/callback", query_string={"code": "code-5d41", "state": state})

    assert response.status_code == 302 and spotify.grants == ["authorization_code"]
    assert "Set-Cookie" not in response.headers and "Cookie" in response.vary
    assert "spotify_token" not in session_of(client)
    assert stored() == "refresh-1"

    assert client.get(api_path("/library")).status_code == 200

    assert spotify.presented == ["refresh-1"]
    token = session_of(client)["spotify_token"]
    assert set(token) == {"access_token", "token_type", "expires_at"} | BINDING_KEYS
    assert token["access_token"] == "access-2"
    assert stored() == "refresh-2"


@pytest.mark.parametrize("operation", ["stage", "start"])
def test_staging_and_starting_connect_cannot_restore_a_retired_login(spotify_app, monkeypatch, operation):
    replacement = spotify_app.test_client()
    retire_on_response = False

    @spotify_app.after_request
    def retire_login_before_session_save(response):
        if retire_on_response and request.endpoint in {"api.save_spotify_app", "auth.spotify_connect"}:
            with spotify_app.app_context():
                assert replacement.post("/logout").status_code == 302
        return response

    original, _ = staged_connect(spotify_app, monkeypatch)
    cookie_name = spotify_app.config["SESSION_COOKIE_NAME"]
    original_cookie = original.get_cookie(cookie_name)
    replacement.set_cookie(original_cookie.key, original_cookie.value)
    with original.session_transaction() as login:
        old_sid = login.sid

    retire_on_response = True
    if operation == "stage":
        response = original.put(api_path("/workspace/spotify-app"), json={
            "dashboard_url": f"https://developer.spotify.com/dashboard/{'b' * 32}",
        })
        assert response.status_code == 200
    else:
        response = original.get("/spotify/connect")
        assert response.status_code == 302
    assert "Set-Cookie" not in response.headers and "Cookie" in response.vary
    interface = spotify_app.session_interface
    assert interface._retrieve_session_data(interface._get_store_id(old_sid)) is None


@pytest.mark.parametrize("identity_change", ["logout", "google_sign_in"])
@pytest.mark.parametrize("callback_result", ["success", "failure"])
def test_a_late_spotify_callback_cannot_restore_a_retired_login(
    spotify_app, monkeypatch, identity_change, callback_result,
):
    Spotify(monkeypatch)
    replacement = spotify_app.test_client()

    @spotify_app.after_request
    def change_identity_before_session_save(response):
        # Flask runs this after the view's grant commit or refusal but before its session write.
        if request.endpoint == "auth.spotify_callback":
            with spotify_app.app_context():
                changed = (
                    replacement.post("/logout")
                    if identity_change == "logout"
                    else google_callback(replacement, sub="new-google-account")
                )
                assert changed.status_code == 302
        return response

    original, state = staged_connect(spotify_app, monkeypatch)
    cookie_name = spotify_app.config["SESSION_COOKIE_NAME"]
    original_cookie = original.get_cookie(cookie_name)
    replacement.set_cookie(original_cookie.key, original_cookie.value)
    with original.session_transaction() as old_login:
        old_sid = old_login.sid
    params = {"code": "code-5d41"} if callback_result == "success" else {"error": "access_denied"}

    response = original.get("/spotify/callback", query_string={"state": state, **params})

    assert response.location == ("/" if callback_result == "success" else "/setup/4")
    assert "Set-Cookie" not in response.headers and "Cookie" in response.vary
    interface = spotify_app.session_interface
    assert interface._retrieve_session_data(interface._get_store_id(old_sid)) is None
    assert original.get(api_path("/session")).get_json()["signed_in"] is False
    if identity_change == "google_sign_in":
        assert replacement.get_cookie(cookie_name).value != original_cookie.value
        assert session_of(replacement)["google_sub"] == "new-google-account"
    else:
        assert replacement.get_cookie(cookie_name) is None


def test_a_refresh_writes_the_access_token_to_the_session_and_the_rotated_token_to_the_row(
    spotify_app, monkeypatch,
):
    spotify = Spotify(monkeypatch)
    with spotify_app.test_request_context():
        workspace = add_workspace()
        session.update(session_values(workspace, access_token=None), spotify_token=EXPIRED)
        assert require_auth() is not None
        token = dict(session["spotify_token"])

    assert spotify.presented == ["refresh-0"]
    assert set(token) == {"access_token", "token_type", "expires_at"} | BINDING_KEYS
    assert token["access_token"] == "access-1"
    assert stored() == "refresh-1"


@pytest.mark.parametrize("key", sorted(REFRESH_KEYS))
def test_a_live_session_that_still_carries_a_refresh_token_has_it_dropped_on_its_next_request(auth_client, key):
    with auth_client.session_transaction() as sess:
        token = {name: value for name, value in sess["spotify_token"].items() if name not in REFRESH_KEYS}
        carried = "refresh-5d41" if key == "refresh_token" else TokenService.encrypt_token("refresh-5d41")
        sess["spotify_token"] = {**token, key: carried}

    response = auth_client.get(api_path("/session"))

    assert response.status_code == 200 and response.get_json()["signed_in"] is True
    assert session_of(auth_client)["spotify_token"] == token


class TestWhoSignedIn:
    """The session's person must be the one who signed in, and its workspace theirs."""

    def test_the_session_names_its_person_and_their_workspace(self, spotify_app):
        workspace = add_workspace()
        with spotify_app.test_request_context():
            session.update(session_values(workspace, access_token=None))
            assert get_db_workspace().id == workspace.id

    def test_a_person_who_holds_another_google_subject_signs_the_session_out(self, spotify_app):
        workspace = add_workspace()
        identity = session_values(workspace, access_token=None)
        # As after the database was rebuilt while the session lived: the id now
        # names someone else.
        db.session.get(User, identity["user_id"]).google_sub = "google-someone-else"
        db.session.commit()
        with spotify_app.test_request_context():
            session.update(identity)
            assert get_db_workspace() is None
            assert not {"user_id", "google_sub", "workspace_id"} & session.keys()

    def test_a_workspace_that_is_not_the_persons_signs_the_session_out(self, spotify_app):
        mine, theirs = add_workspace(), add_workspace("bob", "refresh-bob")
        identity = {**session_values(mine, access_token=None), "workspace_id": theirs.id}
        with spotify_app.test_request_context():
            session.update(identity)
            assert get_db_workspace() is None
            assert not {"user_id", "google_sub", "workspace_id"} & session.keys()

    def test_a_session_whose_workspace_is_gone_is_signed_out(self, spotify_app, monkeypatch):
        spotify = Spotify(monkeypatch)
        workspace = add_workspace()
        identity = session_values(workspace, access_token=None)
        db.session.delete(workspace)
        db.session.commit()
        with spotify_app.test_request_context():
            session.update(identity, spotify_token=EXPIRED)
            assert require_auth() is None
        assert spotify.grants == []


class TestNoAccessToken:
    """A signed-in session with no access token, as one signed in again elsewhere."""

    def test_with_a_stored_token_it_loads_data_without_reconnecting(self, spotify_app, monkeypatch):
        spotify = Spotify(monkeypatch)
        client = signed_in(spotify_app, add_workspace())

        response = client.get(api_path("/user-playlists"))

        assert response.status_code == 200, response.get_json()
        assert spotify.presented == ["refresh-0"]
        assert session_of(client)["spotify_token"]["access_token"] == "access-1"

    def test_without_a_stored_token_it_is_not_connected(self, spotify_app, monkeypatch):
        spotify = Spotify(monkeypatch)
        client = signed_in(spotify_app, add_workspace(refresh_token=None))

        response = client.get(api_path("/user-playlists"))

        assert response.status_code == 401
        assert response.get_json()["error_code"] == "spotify_not_connected"
        assert spotify.grants == []
        assert "spotify_token" not in session_of(client)

    def test_a_database_refusal_finding_its_row_answers_503_and_keeps_the_session(self, spotify_app, monkeypatch):
        spotify = Spotify(monkeypatch)
        client = signed_in(spotify_app, add_workspace())

        def unavailable(workspace_id):
            raise OperationalError("SELECT workspaces", {}, Exception("connection lost"))

        monkeypatch.setattr("raccoon.routes._load_workspace", unavailable)
        before = session_of(client)

        response = client.get(api_path("/user-playlists"))

        assert response.status_code == 503, response.get_json()
        assert response.headers["Retry-After"] == str(credential_refresher.LOCK_TIMEOUT_SECONDS)
        assert session_of(client) == before
        assert spotify.grants == []


@pytest.mark.parametrize("token", [EXPIRED, None], ids=["expired-access-token", "no-access-token"])
def test_an_unreadable_stored_token_blocks_spotify_access_and_logs_safely(
    spotify_app, monkeypatch, shuffify_logs, token,
):
    spotify = Spotify(monkeypatch)
    ciphertext = "not-a-fernet-token"
    workspace = make_workspace("alice", encrypted_refresh_token=ciphertext)
    db.session.commit()
    client = signed_in(spotify_app, workspace)
    if token is not None:
        with client.session_transaction() as sess:
            sess["spotify_token"] = {**session_values(workspace)["spotify_token"], **token}

    response = client.get(api_path("/user-playlists"))

    assert response.status_code == 401
    assert session_of(client)["workspace_id"] == workspace.id
    assert spotify.grants == []
    assert "Token decryption failed: invalid token or a different key" in shuffify_logs.text
    auth_errors = [
        record for record in shuffify_logs.records
        if record.name == "raccoon.services.auth_service" and record.levelname == "ERROR"
    ]
    assert [record.getMessage() for record in auth_errors] == ["Token initialization failed (SpotifyTokenError)"]
    assert auth_errors[0].exc_info is None
    assert ciphertext not in shuffify_logs.text
    assert ciphertext not in response.get_data(as_text=True)


def test_a_database_refusal_answers_503_with_retry_after_and_keeps_the_session(spotify_app, monkeypatch):
    spotify = Spotify(monkeypatch)
    workspace = add_workspace()

    def unavailable(storage, connection_id, version):
        raise OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))

    monkeypatch.setattr(credential_refresher, "_locked_stored_token", unavailable)
    client = signed_in(spotify_app, workspace)
    with client.session_transaction() as sess:
        sess["spotify_token"] = EXPIRED
    before = session_of(client)

    response = client.get(api_path("/user-playlists"))

    assert response.status_code == 503, response.get_json()
    assert response.headers["Retry-After"] == str(credential_refresher.LOCK_TIMEOUT_SECONDS)
    assert session_of(client) == before
    assert spotify.grants == []
