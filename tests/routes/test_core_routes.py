"""Google sign-in, the Spotify connect pair, safe notices, and native logout."""

import json
import logging
import time
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from shuffify.models.db import AccountClosure, ActivityLog, SpotifyConnection, User, Workspace, db
from shuffify.services import UserService, account_closure, google_oidc
from shuffify.services.auth_notice import AUTH_NOTICE_MESSAGES, GOOGLE_SIGN_IN
from shuffify.services.auth_service import bound_session_token
from shuffify.services.blocking_incidents import BlockingIncident
from shuffify.services.spotify_connect_flow import SpotifyConnectFlow
from shuffify.services.token_service import TokenService
from shuffify.spotify.auth import code_challenge
from shuffify.spotify.credentials import SpotifyCredentials
from shuffify.spotify.dispatch_guard import SpotifyDispatchBusy
from shuffify.spotify.exceptions import SpotifyAppRejected, SpotifyGrantRevoked, SpotifyUserNotAllowed
from tests.google_sign_in import CLIENT_ID, unsigned_id_token
from tests.paths import api_path
from tests.workspaces import make_workspace, workspace_of

GOOGLE_CALLBACK = "/auth/google/callback"
SPOTIFY_CALLBACK = "/spotify/callback"
# The callback's code exchange and profile read, made through clients of its own.
EXCHANGE = "shuffify.routes.core.AuthService.exchange_code_for_account"
VERIFIER = "connect-verifier"
PUBLIC_ORIGIN = "http://127.0.0.1:5000"
REDIRECT_URL = f"{PUBLIC_ORIGIN}{SPOTIFY_CALLBACK}"
APP_ID = "0123456789abcdef0123456789abcdef"
OTHER_APP_ID = "fedcba9876543210fedcba9876543210"
PROFILE = {
    "id": "spotify-account-1",
    "display_name": "Spotify Name",
    "country": "GB",
    "product": "premium",
    "uri": "spotify:user:spotify-account-1",
}


def session_of(client):
    with client.session_transaction() as sess:
        return dict(sess)


def google_callback(client, *, state="valid_state", **claims):
    """Store a Google state, then come back to the callback as Google would, with an ID token for it."""
    with client.session_transaction() as sess:
        sess["google_state"] = state
    with patch("shuffify.services.google_oidc.exchange_code", return_value=unsigned_id_token(state, **claims)):
        return client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": state})


def pending_connect(state, **changes):
    """What Connect keeps in the session for its callback: by default, for a workspace that saved
    ``APP_ID`` and hasn't connected."""
    return {
        "state": state, "verifier": VERIFIER,
        "client_id": APP_ID, "previous_client_id": None, "credential_generation": None,
        **changes,
    }


@contextmanager
def flow_store(client, workspace_id=None):
    app = client.application
    cookie = client.get_cookie(app.config["SESSION_COOKIE_NAME"])
    with app.test_request_context(headers={"Cookie": f"{cookie.key}={cookie.value}"}):
        from flask import session

        yield SpotifyConnectFlow(workspace_id if workspace_id is not None else session["workspace_id"])


def flow_of(client):
    with flow_store(client) as store:
        return store.read()


def set_flow(client, flow, workspace_id=None):
    with flow_store(client, workspace_id) as store:
        store.write(flow)


def set_pending(client, state, workspace_id=None, **changes):
    flow = flow_of(client)
    flow.update(version=state, expires_at=time.time() + 900, attempt=pending_connect(state, **changes))
    set_flow(client, flow, workspace_id)


def connect_notice_of(client):
    return client.get(api_path("/session")).json["setup"]["connect_notice"]


def exchanged(profile=PROFILE):
    """What the callback's code exchange and profile read return: the token data and the profile."""
    token = {"access_token": "spotify-access", "token_type": "Bearer", "expires_at": time.time() + 3600,
             "refresh_token": "spotify-refresh"}
    return token, dict(profile)


def start_connect(client):
    """Press Connect: what it kept in the session for the callback."""
    client.get("/spotify/connect")
    return flow_of(client)["attempt"]


def spotify_callback(client, *, profile=PROFILE, failure=None):
    """Press Connect, then come back as Spotify would, with a code. The exchange and the profile read
    answer with ``profile``, or raise ``failure``."""
    state = start_connect(client)["state"]
    with patch(EXCHANGE, autospec=True, return_value=exchanged(profile), side_effect=failure):
        return client.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": state})


def connection_state(client):
    """The session's workspace's connection, as far as only a successful connect may change it."""
    workspace_id = session_of(client)["workspace_id"]
    with client.application.app_context():
        connection = db.session.get(Workspace, workspace_id).spotify_connection
        if connection is None:
            return None
        return (
            connection.spotify_id,
            connection.status,
            connection.broken_reason,
            connection.encrypted_refresh_token,
            connection.credential_generation,
        )


@pytest.fixture
def new_person(db_app):
    """A client signed in with Google for the first time: their workspace has no Spotify connection."""
    with db_app.test_client() as client:
        google_callback(client)
        yield client


@pytest.fixture
def public_origin(db_app, monkeypatch):
    """The site's public origin, which the Spotify callback URL is built from."""
    monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", PUBLIC_ORIGIN)


@pytest.fixture
def connecting(public_origin, new_person):
    """``new_person`` once their workspace has saved its Spotify app."""
    response = new_person.put(api_path("/workspace/spotify-app"), json={
        "dashboard_url": f"https://developer.spotify.com/dashboard/{APP_ID}"
    })
    assert response.status_code == 200
    return new_person


class TestLoginRoute:
    """Tests for GET /login, which starts Google sign-in."""

    def test_missing_legal_consent_redirects(self, db_app):
        """Login without legal consent redirects with a one-time authored notice."""
        with db_app.test_client() as client:
            resp = client.get("/login")
            assert resp.status_code == 302
            assert session_of(client)["auth_notice"] == {"code": "consent_required", "flow": GOOGLE_SIGN_IN}

    def test_with_legal_consent_redirects_to_google(self, db_app):
        with db_app.test_client() as client:
            resp = client.get("/login?legal_consent=true")
            state = session_of(client)["google_state"]
        location = urlsplit(resp.headers["Location"])
        assert (resp.status_code, location.netloc, location.path) == (302, "accounts.google.com", "/o/oauth2/v2/auth")
        query = parse_qs(location.query)
        assert query["client_id"] == [CLIENT_ID]
        assert query["redirect_uri"] == [db_app.config["GOOGLE_REDIRECT_URI"]]
        assert query["state"] == [state]
        assert query["nonce"] == [google_oidc.nonce_for(state)]

    def test_login_changes_only_the_google_state_of_a_signed_in_session(self, auth_client):
        before = session_of(auth_client)
        assert {"user_id", "workspace_id", "spotify_token"} <= before.keys()

        resp = auth_client.get("/login?legal_consent=1")

        assert resp.status_code == 302
        after = session_of(auth_client)
        assert after.pop("google_state")
        assert after == before

    @pytest.mark.parametrize("path", ["/login?legal_consent=1", "/login", "/spotify/connect"])
    def test_a_sign_in_started_from_another_site_changes_nothing(self, auth_client, path):
        before = session_of(auth_client)

        resp = auth_client.get(path, headers={"Sec-Fetch-Site": "cross-site"})

        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"
        assert session_of(auth_client) == before

    @pytest.mark.parametrize(
        "headers",
        [{"Sec-Fetch-Site": "same-origin"}, {"Sec-Fetch-Site": "same-site"}, {"Sec-Fetch-Site": "none"}, {}],
        ids=["same-origin", "same-site", "none", "no-header"],
    )
    def test_a_sign_in_started_on_the_site_or_from_the_address_bar_goes_to_google(self, db_app, headers):
        with db_app.test_client() as client:
            resp = client.get("/login?legal_consent=1", headers=headers)
            state = session_of(client)["google_state"]

        assert resp.headers["Location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert parse_qs(urlsplit(resp.headers["Location"]).query)["state"] == [state]

    def test_login_without_the_google_settings_goes_home_with_the_login_notice(self, db_app):
        db_app.config["GOOGLE_CLIENT_ID"] = ""
        with db_app.test_client() as client:
            resp = client.get("/login?legal_consent=true")
            sess = session_of(client)
        assert (resp.status_code, resp.headers["Location"]) == (302, "/")
        assert sess["auth_notice"] == {"code": "login_failed", "flow": GOOGLE_SIGN_IN}
        assert "google_state" not in sess

    def test_login_logs_neither_the_state_nor_the_nonce(self, db_app, caplog):
        with caplog.at_level(logging.DEBUG, logger="shuffify.routes.core"):
            with db_app.test_client() as client:
                client.get("/login?legal_consent=1")
                state = session_of(client)["google_state"]
        assert "Redirecting to Google" in caplog.text
        assert state not in caplog.text
        assert google_oidc.nonce_for(state) not in caplog.text


class TestGoogleCallback:
    """Tests for GET /auth/google/callback."""

    @pytest.mark.parametrize("invited", [frozenset(), frozenset({"google-sub-12", "person@example.com"}), None])
    @pytest.mark.parametrize("email", ["person@example.com", "person@gmail.com"])
    def test_production_refuses_uninvited_first_sign_in_before_any_write(self, db_app, invited, email):
        db_app.config["CONFIG_NAME"] = "production"
        if invited is None:
            db_app.config.pop("GOOGLE_SIGNUP_SUBJECTS", None)
        else:
            db_app.config["GOOGLE_SIGNUP_SUBJECTS"] = invited
        with db_app.test_client() as client, patch.object(UserService, "_create", wraps=UserService._create) as create:
            response = google_callback(client, email=email)
            context = client.get(api_path("/session")).get_json()
        assert response.location == "/signin?error=not_admitted"
        create.assert_not_called()
        assert context["signed_in"] is False
        assert context["notice"]["code"] == "invitation_required"
        assert (User.query.count(), Workspace.query.count(), ActivityLog.query.count()) == (0, 0, 0)

    @pytest.mark.parametrize("destination,operator,expected", [
        ("waitlist", True, "/ops/waitlist"), ("waitlist", False, "/"), ("https://example.test", True, "/"),
        ("/activity#entry-72", False, "/activity#entry-72"), ("/activity#run-13", False, "/activity#run-13"),
        ("/activity#incident-4", False, "/activity#incident-4"), ("/activity?url=elsewhere", False, "/"),
        ("/activity/runs/" + "A" * 32, False, "/activity/runs/" + "A" * 32),
        ("/activity?execution_id=731", False, "/activity?execution_id=731"),
        ("/activity?execution_id=0", False, "/"),
        ("/activity?execution_id=2147483648", False, "/"),
        ("/activity?execution_id=1&execution_id=2", False, "/"),
        ("/activity/runs/" + "A-_z09" * 5 + "Zz", False, "/activity/runs/" + "A-_z09" * 5 + "Zz"),
        ("/activity/runs/" + "A" * 31, False, "/"), ("/activity/runs/" + "A" * 33, False, "/"),
        ("/activity/runs/" + "A" * 22, False, "/"),
        ("/activity/runs/" + "A" * 31 + "+", False, "/"), ("/activity/runs/" + "A" * 32 + "?x=1", False, "/"),
        ("/activity/runs/" + "A" * 32 + "#entry-1", False, "/"), ("/activity/runs/../" + "A" * 32, False, "/"),
        ("//evil.test/activity/runs/" + "A" * 32, False, "/"),
    ])
    def test_sign_in_returns_to_an_allowed_destination(self, db_app, destination, operator, expected):
        db_app.config.update(GOOGLE_SIGNUP_SUBJECTS={"google-sub-1"},
                             WAITLIST_OPERATOR_SUBJECTS={"google-sub-1"} if operator else set())
        with db_app.test_client() as client:
            client.get("/login", query_string={"legal_consent": "1", "next": destination})
            result = google_callback(client, state=session_of(client)["google_state"])
            assert result.location == expected
            assert "google_waitlist_return" not in session_of(client)
            assert "google_activity_return" not in session_of(client)

    def test_an_invited_subject_can_enroll_then_return_after_invitation_removal(self, db_app):
        db_app.config.update(CONFIG_NAME="production", GOOGLE_SIGNUP_SUBJECTS=frozenset({"google-sub-1"}))
        with db_app.test_client() as client:
            google_callback(client)
            first = session_of(client)
        db_app.config["GOOGLE_SIGNUP_SUBJECTS"] = frozenset()
        with db_app.test_client() as client:
            google_callback(client, email="changed@example.com")
            second = session_of(client)
        assert first["is_new_user"] and second["is_new_user"] is False
        assert first["workspace_id"] == second["workspace_id"] == Workspace.query.one().id
        assert User.query.one().login_count == 2

    def test_a_state_only_session_rotates_before_it_receives_an_identity(self, db_app):
        with db_app.test_client() as client:
            client.get("/login?legal_consent=1")
            with client.session_transaction() as sess:
                assert set(sess) - {"_permanent"} == {"google_state"}
                state, old_sid = sess["google_state"], sess.sid
            with patch("shuffify.services.google_oidc.exchange_code", return_value=unsigned_id_token(state)):
                resp = client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": state})
            assert resp.status_code == 302
            with client.session_transaction() as sess:
                assert sess.sid != old_sid
                assert sess["google_sub"] == "google-sub-1"
            interface = db_app.session_interface
            assert interface._retrieve_session_data(interface._get_store_id(old_sid)) is None

    def test_oauth_error_redirects(self, db_app):
        """OAuth error parameter should redirect to index."""
        with db_app.test_client() as client:
            resp = client.get(GOOGLE_CALLBACK + "?error=access_denied")
            assert resp.status_code == 302

    @pytest.mark.parametrize(
        "error, matches, expected",
        [
            ("server_error", True, True),
            ("temporarily_unavailable", True, True),
            ("server_error", False, False),
            ("access_denied", True, False),
            ("unknown-error", True, False),
        ],
    )
    def test_provider_redirect_alerts_only_for_valid_blocking_returns(self, db_app, error, matches, expected):
        with db_app.test_client() as client, patch("shuffify.routes.core.report_blocking_incident") as report:
            with client.session_transaction() as state:
                state["google_state"] = "stored-state"
            response = client.get(GOOGLE_CALLBACK, query_string={
                "error": error, "state": "stored-state" if matches else "other-state",
            })
        assert response.status_code == 302
        if expected:
            report.assert_called_once_with(BlockingIncident.SIGN_IN_UNAVAILABLE)
        else:
            report.assert_not_called()

    @pytest.mark.parametrize(
        "status, body, expected",
        [
            (503, {"error": "server_error"}, True),
            (429, {}, True),
            (400, {"error": "invalid_client"}, True),
            (400, {"error": "invalid_grant"}, False),
        ],
    )
    def test_google_exchange_alert_classification(self, db_app, status, body, expected):
        reply = requests.Response()
        reply.status_code = status
        reply._content = json.dumps(body).encode()
        with (
            db_app.test_client() as client,
            patch.object(requests, "post", return_value=reply),
            patch("shuffify.routes.core.report_blocking_incident") as report,
        ):
            with client.session_transaction() as state:
                state["google_state"] = "stored-state"
            response = client.get(GOOGLE_CALLBACK, query_string={"code": "fake-code", "state": "stored-state"})
        assert response.status_code == 302
        if expected:
            report.assert_called_once_with(BlockingIncident.SIGN_IN_UNAVAILABLE)
        else:
            report.assert_not_called()

    @pytest.mark.parametrize(
        "query, marker",
        [
            (
                {"error": "access_denied", "error_description": "Visit example.invalid to restore access"},
                "Visit example.invalid to restore access",
            ),
            ({"error": "not_a_google_error_code"}, "not_a_google_error_code"),
        ],
        ids=["error-description", "unknown-error-code"],
    )
    def test_oauth_error_notice_is_authored_and_consumed_once(self, db_app, query, marker):
        """The signed-out session reads one fixed notice without echoing callback query text."""
        with db_app.test_client() as client:
            client.get(GOOGLE_CALLBACK, query_string=query)
            first = client.get(api_path("/session")).get_json()
            second = client.get(api_path("/session")).get_json()
        code = "access_denied" if query["error"] == "access_denied" else "oauth_failed"
        assert first["signed_in"] is False
        assert first["notice"] == {
            "code": code, "message": AUTH_NOTICE_MESSAGES[GOOGLE_SIGN_IN][code], "category": "error",
        }
        assert marker not in first["notice"]["message"]
        assert second["notice"] is None

    def test_no_google_sign_in_notice_mentions_spotify(self):
        assert all("Spotify" not in message for message in AUTH_NOTICE_MESSAGES[GOOGLE_SIGN_IN].values())

    def test_missing_code_redirects_and_logs_at_info(self, db_app, caplog):
        """No authorization code redirects to index. Anyone can send that callback, so it is logged at INFO,
        below the WARNING level error reporting records."""
        with caplog.at_level(logging.DEBUG, logger="shuffify.routes.core"), db_app.test_client() as client:
            resp = client.get(GOOGLE_CALLBACK)
            assert resp.status_code == 302
            assert session_of(client)["auth_notice"] == {"code": "missing_code", "flow": GOOGLE_SIGN_IN}
        levels = {record.levelno for record in caplog.records if "No authorization code" in record.getMessage()}
        assert levels == {logging.INFO}

    @pytest.mark.parametrize(
        "stored, returned",
        [(None, "some_state"), ("correct_state", "wrong_state"), ("stored_state", None)],
        ids=["no-stored-state", "mismatch", "no-returned-state"],
    )
    def test_a_state_that_does_not_match_gets_the_invalid_state_notice(self, db_app, stored, returned):
        with db_app.test_client() as client:
            if stored:
                with client.session_transaction() as sess:
                    sess["google_state"] = stored
            query = {"code": "google-code", **({"state": returned} if returned else {})}
            with patch("shuffify.services.google_oidc.exchange_code") as exchange:
                resp = client.get(GOOGLE_CALLBACK, query_string=query)
            notice = client.get(api_path("/session")).get_json()["notice"]
        assert resp.status_code == 302
        assert notice["code"] == "invalid_state"
        exchange.assert_not_called()

    @pytest.mark.parametrize(
        "path, notice_of",
        [
            (GOOGLE_CALLBACK, lambda session: session["notice"]["code"]),
            (SPOTIFY_CALLBACK, lambda session: session["setup"]["connect_notice"]),
        ],
        ids=["google", "spotify"],
    )
    def test_non_ascii_state_is_refused(self, auth_client, path, notice_of):
        with auth_client.session_transaction() as sess:
            sess["google_state"] = "stored_state"
        set_pending(auth_client, "stored_state")
        resp = auth_client.get(path, query_string={"code": "test_auth_code", "state": "stored_stäte"})
        assert resp.status_code == 302
        notice = notice_of(auth_client.get(api_path("/session")).get_json())
        if path == SPOTIFY_CALLBACK:
            assert notice is None
            assert flow_of(auth_client)["attempt"]["state"] == "stored_state"
        else:
            assert notice == "invalid_state"

    def test_the_first_sign_in_creates_a_person_and_a_workspace(self, db_app):
        with db_app.test_client() as client:
            resp = google_callback(client)
            sess = session_of(client)
        assert resp.headers["Location"] == "/"
        with db_app.app_context():
            person, workspace = User.query.one(), Workspace.query.one()
            assert (person.google_sub, person.email, person.email_verified, person.display_name) == (
                "google-sub-1", "person@example.com", True, "Person",
            )
            assert (workspace.user_id, workspace.name) == (person.id, "My workspace")
            assert workspace.spotify_connection is None
            assert (sess["user_id"], sess["google_sub"], sess["workspace_id"]) == (
                person.id, "google-sub-1", workspace.id,
            )
        assert (sess["is_new_user"], sess["previous_login_at"]) == (True, None)

    def test_first_sign_in_cannot_take_an_epoch_created_after_its_commit(self, db_app):
        def change_epoch_after_signup(workspace_id):
            workspace = db.session.get(Workspace, workspace_id)
            db.session.add(AccountClosure(
                user_id=workspace.user_id, changed_at=account_closure.utcnow(), session_epoch="new-epoch",
            ))
            db.session.commit()

        with db_app.test_client() as client, patch(
            "shuffify.services.user_settings_service.UserSettingsService.get_or_create",
            side_effect=change_epoch_after_signup,
        ):
            google_callback(client)
            assert client.get(api_path("/session")).json["signed_in"] is False
        assert AccountClosure.query.one().session_epoch == "new-epoch"
        assert ActivityLog.query.count() == 0

    def test_sign_in_lock_failure_gets_a_safe_notice(self, db_app, caplog):
        private = "synthetic-private@example.test"
        with db_app.test_client() as client, patch(
            "shuffify.services.account_closure.lock_sign_in", side_effect=SQLAlchemyError(private),
        ):
            assert google_callback(client).location == "/"
            assert session_of(client)["auth_notice"] == {
                "code": "authentication_failed", "flow": GOOGLE_SIGN_IN,
            }
        assert private not in caplog.text
        assert User.query.count() == Workspace.query.count() == 0

    def test_an_id_token_in_the_callback_address_is_never_read(self, db_app):
        """The person comes from the token endpoint's answer alone."""
        state = "valid_state"
        from_the_address = unsigned_id_token(state, sub="google-sub-from-the-address")
        with db_app.test_client() as client:
            with client.session_transaction() as sess:
                sess["google_state"] = state
            with patch("shuffify.services.google_oidc.exchange_code", return_value=unsigned_id_token(state)):
                client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": state,
                                                          "id_token": from_the_address})
            sess = session_of(client)
        assert sess["google_sub"] == "google-sub-1"
        with db_app.app_context():
            assert [person.google_sub for person in User.query.all()] == ["google-sub-1"]

    def test_a_second_sign_in_reuses_the_person_and_their_workspace(self, db_app):
        with db_app.test_client() as client:
            google_callback(client)
            first = session_of(client)
            client.post("/logout")
            google_callback(client, name="Person Renamed")
            second = session_of(client)
        assert (second["user_id"], second["workspace_id"]) == (first["user_id"], first["workspace_id"])
        assert second["is_new_user"] is False
        with db_app.app_context():
            assert (User.query.count(), Workspace.query.count()) == (1, 1)
            person = User.query.one()
            assert (person.login_count, person.display_name) == (2, "Person Renamed")

    def test_two_first_sign_ins_at_once_leave_one_person_and_neither_fails(self, db_app, monkeypatch):
        """The second loses on the unique Google subject and signs in the person the first created."""
        from shuffify.services.user_service import UserService

        create = UserService._create

        def the_other_tab_commits_first(identity, now):
            create(identity, now)
            return create(identity, now)

        monkeypatch.setattr(UserService, "_create", staticmethod(the_other_tab_commits_first))
        with db_app.test_client() as client:
            resp = google_callback(client)
            sess = session_of(client)
        assert resp.headers["Location"] == "/"
        assert "auth_notice" not in sess
        with db_app.app_context():
            assert (User.query.count(), Workspace.query.count()) == (1, 1)
            assert sess["user_id"] == User.query.one().id

    @pytest.mark.parametrize(
        "query",
        [
            {"code": "google-code", "state": "one_time_state"},
            {"error": "access_denied", "state": "one_time_state"},
            {"state": "one_time_state"},
            {"code": "google-code", "state": "another_state"},
        ],
        ids=["signed-in", "error", "missing-code", "mismatch"],
    )
    def test_the_state_is_used_once_whatever_the_outcome(self, db_app, query):
        with db_app.test_client() as client:
            with client.session_transaction() as sess:
                sess["google_state"] = "one_time_state"
            token = unsigned_id_token("one_time_state")
            with patch("shuffify.services.google_oidc.exchange_code", return_value=token):
                client.get(GOOGLE_CALLBACK, query_string=query)
                assert "google_state" not in session_of(client)
                client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": "one_time_state"})
            assert client.get(api_path("/session")).get_json()["notice"]["code"] == "invalid_state"

    def test_session_regenerated_after_successful_oauth(self, db_app):
        """Session ID must change after sign-in to prevent session fixation."""
        with db_app.test_client() as client:
            with client.session_transaction() as sess:
                sess["pre_auth_marker"] = "should_be_gone"
                sess["spotify_connect"] = pending_connect("connect_state")
                pre_auth_sid = getattr(sess, "sid", None)

            resp = google_callback(client)
            assert resp.status_code == 302

            with client.session_transaction() as sess:
                assert {"user_id", "google_sub", "workspace_id"} <= sess.keys()
                # Pre-sign-in data, a pending Spotify connect included, is cleared.
                assert "pre_auth_marker" not in sess
                assert "spotify_connect" not in sess
                post_auth_sid = getattr(sess, "sid", None)
                if pre_auth_sid is not None:
                    assert post_auth_sid != pre_auth_sid

    @pytest.mark.parametrize("failure", ["exchange", "token", "save"])
    def test_a_failed_sign_in_keeps_the_signed_in_session(self, auth_client, failure):
        from shuffify.services.user_service import UserServiceError

        before = session_of(auth_client)
        assert {"user_id", "workspace_id", "spotify_token"} <= before.keys()
        with auth_client.session_transaction() as sess:
            sess["google_state"] = "valid_state"
        if failure == "exchange":
            exchange = {"side_effect": google_oidc.GoogleSignInRefused("exchange_failed")}
        else:
            # A token for another state carries another nonce.
            exchange = {"return_value": unsigned_id_token("another_state" if failure == "token" else "valid_state")}

        with patch("shuffify.services.google_oidc.exchange_code", **exchange), patch(
            "shuffify.routes.core.UserService.sign_in_with_google", side_effect=UserServiceError("save failed")
        ) as sign_in:
            resp = auth_client.get(GOOGLE_CALLBACK, query_string={"code": "bad_code", "state": "valid_state"})

        assert (resp.status_code, resp.headers["Location"]) == (302, "/")
        after = session_of(auth_client)
        expected = "authentication_failed" if failure == "save" else "oauth_failed"
        assert after.pop("auth_notice") == {"code": expected, "flow": GOOGLE_SIGN_IN}
        assert after == before
        if failure != "save":
            sign_in.assert_not_called()

    def test_a_failed_google_callback_leaves_a_pending_spotify_connect_alone(self, auth_client):
        set_pending(auth_client, "connect_state")
        pending = flow_of(auth_client)["attempt"]

        auth_client.get(GOOGLE_CALLBACK, query_string={"code": "google-code", "state": "unknown"})

        assert flow_of(auth_client)["attempt"] == pending

    def test_callback_does_not_log_auth_code(self, db_app, caplog):
        """Authorization code must not appear in log output."""
        secret_code = "4/0AdQt8qSENSITIVE_AUTH_CODE_12345"
        with caplog.at_level(logging.DEBUG, logger="shuffify.routes.core"):
            with db_app.test_client() as client:
                client.get(f"{GOOGLE_CALLBACK}?code={secret_code}")
        assert secret_code not in caplog.text


class TestSpotifyConnect:
    """GET /spotify/connect and GET /spotify/callback connect a Spotify account to the signed-in workspace."""

    def test_connect_requires_a_signed_in_person(self, db_app):
        with db_app.test_client() as client:
            resp = client.get("/spotify/connect")
            assert (resp.status_code, resp.headers["Location"]) == (302, "/")
            assert "spotify_connect" not in session_of(client)

    def test_connect_keeps_its_state_and_verifier_with_the_workspace_and_goes_to_spotify(self, connecting):
        resp = connecting.get("/spotify/connect")

        location = urlsplit(resp.headers["Location"])
        assert (location.netloc, location.path) == ("accounts.spotify.com", "/authorize")
        query = parse_qs(location.query)
        # As the workspace's own app, back to the site's callback.
        assert (query["client_id"], query["redirect_uri"]) == ([APP_ID], [REDIRECT_URL])
        flow = flow_of(connecting)
        verifier = flow["attempt"]["verifier"]
        assert flow["attempt"] == {
            "state": query["state"][0], "verifier": verifier,
            "client_id": APP_ID, "previous_client_id": None, "credential_generation": None,
        }
        assert flow["expires_at"] == flow["candidate"]["expires_at"]
        assert "spotify_connect" not in session_of(connecting)
        # Only the verifier's S256 challenge leaves the server, with the account dialog asked for.
        assert (query["code_challenge_method"], query["code_challenge"]) == (["S256"], [code_challenge(verifier)])
        assert query["show_dialog"] == ["true"]
        assert verifier not in resp.headers["Location"]

    def test_connect_works_while_the_saved_app_is_broken(self, db_app, public_origin, auth_client):
        with db_app.app_context():
            SpotifyConnection.query.update({"status": "broken", "broken_reason": "app_rejected"})
            db.session.commit()
            client_id = SpotifyConnection.query.one().client_id

        location = urlsplit(auth_client.get("/spotify/connect").headers["Location"])

        assert (location.netloc, location.path) == ("accounts.spotify.com", "/authorize")
        assert parse_qs(location.query)["client_id"] == [client_id]

    def test_each_connect_makes_a_new_verifier(self, connecting):
        verifiers = set()
        for _ in range(2):
            connecting.get("/spotify/connect")
            verifiers.add(flow_of(connecting)["attempt"]["verifier"])
        assert len(verifiers) == 2

    def test_a_connect_start_changes_only_its_own_keys_in_the_session(self, connecting):
        set_flow(connecting, {**flow_of(connecting), "connect_notice": "access_denied"})
        before = session_of(connecting)

        connecting.get("/spotify/connect")

        after = session_of(connecting)
        assert "attempt" in flow_of(connecting)
        assert connect_notice_of(connecting) is None
        assert after == before

    def test_the_callback_exchanges_the_code_as_the_saved_app_with_the_kept_verifier(self, connecting):
        kept = start_connect(connecting)
        with patch(EXCHANGE, autospec=True, return_value=exchanged()) as exchange:
            connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": kept["state"]})
        exchange.assert_called_once()
        assert exchange.call_args.args == (SpotifyCredentials(APP_ID), "spotify-code")
        assert exchange.call_args.kwargs == {"code_verifier": kept["verifier"], "redirect_uri": REDIRECT_URL}

    def test_callback_stores_the_refresh_token_in_the_connection_row_only(self, db_app, connecting):
        resp = spotify_callback(connecting)

        assert (resp.status_code, resp.headers["Location"]) == (302, "/")
        sess = session_of(connecting)
        with db_app.app_context():
            connection = SpotifyConnection.query.one()
            assert (connection.workspace_id, connection.client_id) == (sess["workspace_id"], APP_ID)
            assert (connection.spotify_id, connection.country, connection.spotify_product) == (
                "spotify-account-1", "GB", "premium",
            )
            assert (connection.status, connection.credential_generation) == ("ok", 1)
            assert TokenService.decrypt_token(connection.encrypted_refresh_token) == "spotify-refresh"
            assert "spotify_token" not in sess

    def test_a_connect_never_signs_the_person_out(self, connecting):
        """A Spotify connect clears its own authorization flow."""
        set_flow(connecting, {**flow_of(connecting), "connect_notice": "access_denied"})
        before = session_of(connecting)

        spotify_callback(connecting)

        after = session_of(connecting)
        assert flow_of(connecting) == {}
        assert after == before

    def test_a_spotify_callback_leaves_a_pending_google_state_alone(self, connecting):
        with connecting.session_transaction() as sess:
            sess["google_state"] = "sign_in_state"

        spotify_callback(connecting)

        assert session_of(connecting)["google_state"] == "sign_in_state"

    @pytest.mark.parametrize(
        "query, failure, expected_notice",
        [
            ({"code": "spotify-code"}, None, "invalid_state"),
            ({"code": "spotify-code"}, SpotifyGrantRevoked("refused", error="invalid_grant"), "oauth_failed"),
            ({"error": "access_denied"}, None, "access_denied"),
            ({}, None, "missing_code"),
        ],
        ids=["connected", "failed-exchange", "error", "missing-code"],
    )
    def test_the_connect_state_is_used_once_whatever_the_outcome(self, connecting, query, failure, expected_notice):
        state = start_connect(connecting)["state"]
        with patch(EXCHANGE, autospec=True, return_value=exchanged(), side_effect=failure):
            connecting.get(SPOTIFY_CALLBACK, query_string={"state": state, **query})
            assert "attempt" not in flow_of(connecting)
            connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": state})
        assert connect_notice_of(connecting) == expected_notice

    def test_a_mismatched_callback_leaves_the_current_attempt_intact(self, connecting):
        attempt = start_connect(connecting)

        with patch(EXCHANGE) as exchange:
            response = connecting.get(SPOTIFY_CALLBACK, query_string={"error": "access_denied", "state": "crafted"})

        exchange.assert_not_called()
        assert response.location == "/setup/4"
        assert flow_of(connecting)["attempt"] == attempt
        assert connect_notice_of(connecting) is None

    def test_a_kept_state_without_a_verifier_is_refused_before_any_exchange(self, connecting):
        set_pending(connecting, "connect_state", verifier=None)
        with patch(EXCHANGE, autospec=True) as exchange:
            resp = connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": "connect_state"})
        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup/4")
        exchange.assert_not_called()
        sess = session_of(connecting)
        assert connect_notice_of(connecting) == "invalid_state"
        assert "spotify_connect" not in sess

    def test_a_state_kept_for_another_workspace_gets_the_invalid_state_notice(self, db_app, connecting):
        with db_app.app_context():
            other = make_workspace("someone-else", "Someone else")
            db.session.commit()
            other_id = other.id
        set_pending(connecting, "connect_state", workspace_id=other_id)
        with patch(EXCHANGE, autospec=True, return_value=exchanged()) as exchange:
            connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": "connect_state"})

        exchange.assert_not_called()
        assert connect_notice_of(connecting) == "invalid_state"

    @pytest.mark.parametrize(
        "person, saves",
        [("connecting", [OTHER_APP_ID]), ("connected", [OTHER_APP_ID]), ("connecting", [OTHER_APP_ID, APP_ID])],
        ids=["before-a-first-connect", "after-connecting", "and-back-again"],
    )
    def test_a_callback_for_an_app_replaced_since_connect_gets_the_invalid_state_notice_and_marks_nothing(
        self, request, public_origin, person, saves
    ):
        client = request.getfixturevalue("connecting" if person == "connecting" else "auth_client")
        state = start_connect(client)["state"]
        for client_id in saves:
            response = client.put(api_path("/workspace/spotify-app"), json={
                "dashboard_url": f"https://developer.spotify.com/dashboard/{client_id}"
            })
            assert response.status_code == 200
        before = connection_state(client)

        with patch(EXCHANGE, autospec=True, return_value=exchanged()) as exchange:
            resp = client.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": state})

        exchange.assert_not_called()
        assert (resp.headers["Location"], connect_notice_of(client)) == ("/setup/4", "invalid_state")
        assert connection_state(client) == before

    def test_an_app_verified_while_the_code_is_exchanged_gets_the_invalid_state_notice_and_no_token(self, connecting):
        state = start_connect(connecting)["state"]
        workspace_id = session_of(connecting)["workspace_id"]

        def exchange_while_another_app_is_saved(*args, **kwargs):
            UserService.connect_spotify(
                db.session.get(Workspace, workspace_id), PROFILE, "other-grant",
                client_id=OTHER_APP_ID, expected_version=(None, None),
            )
            return exchanged()

        with patch(EXCHANGE, autospec=True, side_effect=exchange_while_another_app_is_saved):
            resp = connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": state})

        sess = session_of(connecting)
        assert (resp.headers["Location"], connect_notice_of(connecting)) == ("/setup/4", "invalid_state")
        assert "spotify_token" not in sess
        with connecting.application.app_context():
            connection = SpotifyConnection.query.one()
            assert (connection.client_id, connection.status) == (OTHER_APP_ID, "ok")
            assert connection.spotify_id == PROFILE["id"]
            assert TokenService.decrypt_token(connection.encrypted_refresh_token) == "other-grant"
            assert connection.credential_generation == 1

    def test_a_workspace_kept_locked_through_the_exchange_gets_the_invalid_state_notice_and_no_alert(self, connecting):
        state = start_connect(connecting)["state"]
        before = connection_state(connecting)

        with (
            patch("shuffify.spotify.auth.request_with_deadline", side_effect=SpotifyDispatchBusy(retry_after=10)),
            patch("shuffify.routes.core.report_blocking_incident") as report,
        ):
            resp = connecting.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": state})

        assert (resp.headers["Location"], connect_notice_of(connecting)) == ("/setup/4", "invalid_state")
        report.assert_not_called()
        assert connection_state(connecting) == before

    def test_a_connect_refuses_an_account_another_workspace_holds(self, db_app, connecting):
        with db_app.app_context():
            make_workspace(PROFILE["id"], "Someone else")
            db.session.commit()
        before = connection_state(connecting)

        spotify_callback(connecting)

        sess = session_of(connecting)
        assert connect_notice_of(connecting) == "spotify_account_in_use_elsewhere"
        assert "spotify_token" not in sess
        assert connection_state(connecting) == before
        with db_app.app_context():
            assert workspace_of(PROFILE["id"]).user.display_name == "Someone else"

    def test_a_connect_refuses_a_second_account_for_a_workspace_that_has_one(self, db_app, public_origin, auth_client):
        before, connection_before = session_of(auth_client), connection_state(auth_client)

        resp = spotify_callback(auth_client)

        after = session_of(auth_client)
        assert (resp.headers["Location"], connect_notice_of(auth_client)) == ("/setup/4", "wrong_spotify_account")
        assert after == before
        assert connection_state(auth_client) == connection_before

    @pytest.mark.parametrize(
        "status, failure, notice",
        [
            ("unchecked", SpotifyGrantRevoked("refused", error="invalid_grant"), "oauth_failed"),
            ("ok", SpotifyGrantRevoked("refused", error="invalid_grant"), "oauth_failed"),
            ("broken", SpotifyGrantRevoked("refused", error="invalid_grant"), "oauth_failed"),
            ("unchecked", SpotifyAppRejected("refused", error="invalid_client"), "spotify_app_rejected"),
            ("unchecked", SpotifyUserNotAllowed("not registered"), "spotify_user_not_allowed"),
            ("unchecked", requests.ConnectionError("unreachable"), "authentication_failed"),
        ],
        ids=["code-refused-unchecked", "code-refused-ok", "code-refused-broken", "app-rejected",
             "user-not-allowed", "unreachable"],
    )
    def test_a_connect_that_fails_at_spotify_is_its_notice_and_marks_nothing(
        self, request, public_origin, status, failure, notice
    ):
        client = request.getfixturevalue("connecting" if status == "unchecked" else "auth_client")
        if status == "broken":
            with client.application.app_context():
                SpotifyConnection.query.update({"status": "broken", "broken_reason": "access_revoked"})
                db.session.commit()
        before = connection_state(client)

        resp = spotify_callback(client, failure=failure)

        assert resp.headers["Location"] == ("/setup/problem" if status == "broken" else "/setup/4")
        assert connect_notice_of(client) == notice
        assert connection_state(client) == before

    @pytest.mark.parametrize(
        "status, failure, notice, reason",
        [
            ("ok", SpotifyAppRejected("refused", error="invalid_client"), "spotify_app_rejected", "app_rejected"),
            ("ok", SpotifyUserNotAllowed("not registered"), "spotify_user_not_allowed", "user_not_allowed"),
            ("broken", SpotifyUserNotAllowed("not registered"), "spotify_user_not_allowed", "user_not_allowed"),
            ("new-app", SpotifyAppRejected("refused", error="invalid_client"), "spotify_app_rejected", "app_rejected"),
        ],
        ids=["app-rejected-ok", "user-not-allowed-ok", "user-not-allowed-broken", "app-rejected-new-app"],
    )
    def test_a_connect_refused_for_its_app_or_account_marks_a_connection_that_connected_before_broken(
        self, public_origin, auth_client, status, failure, notice, reason
    ):
        if status == "broken":
            with auth_client.application.app_context():
                SpotifyConnection.query.update({"status": "broken", "broken_reason": "access_revoked"})
                db.session.commit()
        if status == "new-app":
            saved = auth_client.put(api_path("/workspace/spotify-app"), json={"dashboard_url": f"https://developer.spotify.com/dashboard/{OTHER_APP_ID}"})
            assert saved.get_json()["status"] == "unchecked"
        spotify_id, _, _, token, generation = connection_state(auth_client)

        resp = spotify_callback(auth_client, failure=failure)

        if status == "new-app":
            assert (resp.location, connect_notice_of(auth_client)) == ("/setup/4", notice)
            assert connection_state(auth_client) == (spotify_id, "ok", None, token, generation)
        else:
            assert (resp.location, connect_notice_of(auth_client)) == ("/setup/problem", notice)
            assert connection_state(auth_client) == (spotify_id, "broken", reason, token, generation)

    @pytest.mark.parametrize(
        "returned, notice, logged",
        [
            ({"error": "access_denied"}, "access_denied", "access_denied"),
            ({"error": "invalid_scope"}, "spotify_error", "invalid_scope"),
            ({"error": "<script>untrusted</script>"}, "spotify_error", "other"),
            ({}, "missing_code", None),
        ],
        ids=["cancelled", "another-authorization-error", "anything-else", "no-code"],
    )
    def test_a_callback_without_a_code_is_its_notice_and_logs_only_a_known_error(
        self, connecting, shuffify_logs, returned, notice, logged
    ):
        state = start_connect(connecting)["state"]
        before = connection_state(connecting)

        with patch(EXCHANGE, autospec=True) as exchange:
            resp = connecting.get(SPOTIFY_CALLBACK, query_string={"state": state, **returned})

        exchange.assert_not_called()
        assert (resp.headers["Location"], connect_notice_of(connecting)) == ("/setup/4", notice)
        assert connection_state(connecting) == before
        if logged is not None:
            assert f"Spotify returned an authorization error: {logged}" in shuffify_logs.text
        assert "untrusted" not in shuffify_logs.text

    def test_a_connect_the_database_refuses_is_the_authentication_failed_notice_and_marks_nothing(self, connecting):
        before = connection_state(connecting)
        timeout = OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))

        with patch("shuffify.services.user_service.bound_lock_wait", autospec=True, side_effect=timeout):
            resp = spotify_callback(connecting)

        sess = session_of(connecting)
        assert (resp.headers["Location"], connect_notice_of(connecting)) == ("/setup/4", "authentication_failed")
        assert "spotify_token" not in sess
        assert connection_state(connecting) == before

    def test_a_reconnect_raises_the_credential_generation_and_retires_the_old_token(
        self, db_app, public_origin, auth_client
    ):
        old_token = session_of(auth_client)["spotify_token"]

        spotify_callback(auth_client, profile={**PROFILE, "id": "user123"})

        with db_app.app_context():
            connection = SpotifyConnection.query.one()
            assert connection.credential_generation == old_token["credential_generation"] + 1
            assert bound_session_token(old_token, connection) is None
            assert session_of(auth_client)["spotify_token"] == old_token

    def test_an_earlier_callback_cannot_cache_a_token_after_a_newer_grant(self, connecting):
        connect = UserService.connect_spotify

        def finish_another_connect(workspace, profile, refresh_token, **kwargs):
            first = connect(workspace, profile, refresh_token, **kwargs)
            connect(workspace, profile, "newer-grant", client_id=OTHER_APP_ID,
                    expected_version=(APP_ID, first["credential_generation"]))
            return first

        with patch.object(UserService, "connect_spotify", side_effect=finish_another_connect):
            assert spotify_callback(connecting).location == "/"
        with connecting.application.app_context():
            latest = SpotifyConnection.query.one()
            assert (latest.client_id, latest.credential_generation) == (OTHER_APP_ID, 2)
            assert "spotify_token" not in session_of(connecting)

    def test_a_connect_whose_profile_request_is_refused_keeps_the_session(self, connecting, monkeypatch):
        """The profile request answers 401. The connect's client has nothing to refresh with, so it sends
        no refresh and the connect fails."""
        grants, profile_reads = [], []

        def spotify(url, **kwargs):
            grant = (kwargs.get("data") or {}).get("grant_type")
            if grant is None:
                profile_reads.append(url)
                status, body = 401, {"error": {"status": 401, "message": "The access token expired"}}
            else:
                grants.append(grant)
                status, body = 200, {"access_token": f"{grant}-access", "token_type": "Bearer", "expires_in": 3600}
                if grant == "authorization_code":
                    body["refresh_token"] = "new-refresh"
            reply = requests.Response()
            reply.status_code, reply._content = status, json.dumps(body).encode()
            return reply

        monkeypatch.setattr("shuffify.spotify.auth.requests.post", spotify)
        monkeypatch.setattr(
            "requests.sessions.Session.request", lambda self, method, url, **kwargs: spotify(url, **kwargs)
        )
        state = start_connect(connecting)["state"]
        before = session_of(connecting)

        resp = connecting.get(SPOTIFY_CALLBACK, query_string={"code": "new_code", "state": state})

        assert resp.headers["Location"] == "/setup/4"
        assert grants == ["authorization_code"]
        assert profile_reads == ["https://api.spotify.com/v1/me"]
        after = session_of(connecting)
        assert connect_notice_of(connecting) == "authentication_failed"
        assert after == before


class TestNoSpotifyAppToConnect:
    """Connecting needs the workspace's saved app and the site's public origin."""

    def test_connect_without_a_saved_app_goes_to_the_setup_step_that_saves_one(self, public_origin, new_person):
        resp = new_person.get("/spotify/connect")
        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup/3")
        sess = session_of(new_person)
        assert "auth_notice" not in sess
        assert "spotify_connect" not in sess

    @patch("shuffify.routes.core.AuthService", autospec=True)
    def test_a_callback_without_a_saved_app_gets_the_invalid_state_notice(
        self, mock_auth_svc, public_origin, new_person
    ):
        set_pending(new_person, "valid_state")
        resp = new_person.get(SPOTIFY_CALLBACK, query_string={"code": "code", "state": "valid_state"})
        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup/4")
        sess = session_of(new_person)
        assert connect_notice_of(new_person) == "invalid_state"
        assert "spotify_token" not in sess
        mock_auth_svc.exchange_code_for_account.assert_not_called()

    @pytest.mark.parametrize("retry", [False, True])
    def test_missing_public_origin_returns_to_setup_with_a_connect_notice(self, db_app, monkeypatch, connecting, retry):
        pending = start_connect(connecting) if retry else None
        monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "")
        before = session_of(connecting)
        resp = connecting.get("/spotify/connect")
        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup/4")
        assert session_of(connecting) == before
        assert "Set-Cookie" not in resp.headers
        assert connect_notice_of(connecting) == "authentication_failed"
        assert flow_of(connecting).get("attempt") == pending

    @patch("shuffify.routes.core.AuthService", autospec=True)
    def test_a_callback_without_a_public_origin_gets_the_authentication_failed_notice(
        self, mock_auth_svc, db_app, monkeypatch, connecting
    ):
        monkeypatch.setitem(db_app.config, "PUBLIC_ORIGIN", "")
        set_pending(connecting, "valid_state")
        resp = connecting.get(SPOTIFY_CALLBACK, query_string={"code": "code", "state": "valid_state"})
        assert (resp.status_code, resp.headers["Location"]) == (302, "/setup/4")
        assert connect_notice_of(connecting) == "authentication_failed"
        mock_auth_svc.exchange_code_for_account.assert_not_called()

    def test_the_old_spotify_callback_path_is_not_served(self, db_app):
        assert db_app.test_client().get("/callback", query_string={"code": "c", "state": "s"}).status_code == 404


class TestLogoutRoute:
    """Tests for POST /logout (CSRF-guarded; GET rejected)."""

    @patch("shuffify.routes.core.AuthService", autospec=True)
    def test_logout_revokes_the_token_as_the_saved_app_clears_the_session_and_redirects(
        self, mock_auth_svc, db_app, auth_client
    ):
        """AuthService is mocked so no token revoke is sent to
        accounts.spotify.com."""
        with db_app.app_context():
            saved_app = SpotifyCredentials(SpotifyConnection.query.one().client_id)
        resp = auth_client.post("/logout")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")
        mock_auth_svc.revoke_access_token.assert_called_once_with(saved_app, "test_token")
        assert session_of(auth_client) == {}

    @patch("shuffify.routes.core.AuthService", autospec=True)
    def test_logout_without_a_saved_app_revokes_nothing(self, mock_auth_svc, new_person):
        with new_person.session_transaction() as sess:
            sess["spotify_token"] = {"access_token": "test_token", "token_type": "Bearer", "expires_at": 0}
        resp = new_person.post("/logout")
        assert resp.status_code == 302
        mock_auth_svc.revoke_access_token.assert_not_called()
        assert session_of(new_person) == {}

    def test_logout_when_not_logged_in(self, db_app):
        """Logout without session should still work."""
        with db_app.test_client() as client:
            resp = client.post("/logout")
            assert resp.status_code == 302

    @patch("shuffify.routes.core.AuthService")
    def test_logout_continues_when_revocation_fails(
        self,
        mock_auth_svc,
        auth_client,
    ):
        """Revocation failure must not block logout."""
        mock_auth_svc.revoke_access_token.side_effect = Exception("boom")
        resp = auth_client.post("/logout")
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/")

    def test_logout_get_is_rejected(self, auth_client):
        """GET /logout must be rejected (405). Logout is a state-changing
        operation, so it is POST-only and CSRF-guarded — a cross-site
        `<img src=".../logout">` or link cannot force-logout users."""
        resp = auth_client.get("/logout")
        assert resp.status_code == 405

    @patch("shuffify.routes.core.AuthService", autospec=True)
    def test_logout_records_the_logout_on_the_person_and_the_activity_on_the_workspace(
        self, mock_auth_svc, db_app, auth_client
    ):
        sess = session_of(auth_client)
        with patch("shuffify.routes.core.LoginHistoryService.record_logout") as record_logout:
            auth_client.post("/logout")

        assert record_logout.call_args.kwargs["user_id"] == sess["user_id"]
        with db_app.app_context():
            logged = ActivityLog.query.filter_by(workspace_id=sess["workspace_id"]).all()
            assert [row.activity_type for row in logged] == ["logout"]


class TestPreviousLogin:
    """The dashboard's "welcome back" and "since your last visit" count from
    the login before this one, which the callback keeps in the session: by the
    time the dashboard renders, the person's last_login_at is this login."""

    def test_callback_keeps_the_login_before_this_one(self, db_app):
        def sign_in(client):
            google_callback(client)
            return session_of(client)["previous_login_at"]

        with db_app.test_client() as client:
            assert sign_in(client) is None
            with db_app.app_context():
                first_login = User.query.one().last_login_at
            assert sign_in(client) == first_login.isoformat()


# NOTE: /health endpoint tests are in tests/test_health_db.py.
# No duplicate tests here.


@pytest.mark.parametrize("stored", [None, "2026-01-02T03:04:05+00:00"])
def test_library_counts_from_the_login_before_this_one(auth_client, stored):
    from datetime import datetime

    from shuffify.services.dashboard_service import DashboardService

    workspace = workspace_of("user123")
    dashboard = DashboardService.get_dashboard_data(workspace.id)
    with auth_client.session_transaction() as session:
        session["previous_login_at"] = stored
    with patch("shuffify.routes.require_auth", autospec=True, return_value=object()), patch(
        "shuffify.routes.contexts.PlaylistService", autospec=True
    ) as playlists, patch(
        "shuffify.routes.contexts.DashboardService.get_dashboard_data", autospec=True, return_value=dashboard
    ) as read_dashboard:
        playlists.return_value.get_user_playlists.return_value = []
        assert auth_client.get("/api/library").status_code == 200
    assert read_dashboard.call_args.kwargs["last_login_at"] == (datetime.fromisoformat(stored) if stored else None)


@pytest.mark.parametrize(
    "error, matches, expected",
    [
        ("server_error", True, True),
        ("temporarily_unavailable", True, True),
        ("unauthorized_client", True, True),
        ("server_error", False, False),
        ("access_denied", True, False),
        ("unknown-error", True, False),
    ],
)
def test_spotify_redirect_alerts_only_for_valid_blocking_returns(auth_client, public_origin, error, matches, expected):
    kept = start_connect(auth_client)
    with (
        patch(EXCHANGE, autospec=True) as exchange,
        patch("shuffify.routes.core.report_blocking_incident") as report,
    ):
        response = auth_client.get(SPOTIFY_CALLBACK, query_string={
            "error": error, "state": kept["state"] if matches else "other-state",
        })
    assert response.status_code == 302
    exchange.assert_not_called()
    if expected:
        report.assert_called_once_with(BlockingIncident.SPOTIFY_UNAVAILABLE)
    else:
        report.assert_not_called()


@pytest.mark.parametrize(
    "failure, expected",
    [
        (SpotifyAppRejected("synthetic app refusal"), True),
        (SpotifyUserNotAllowed("synthetic allowlist refusal"), True),
        (SpotifyGrantRevoked("synthetic expired code"), False),
    ],
)
def test_spotify_exchange_alert_classification(auth_client, public_origin, failure, expected):
    kept = start_connect(auth_client)
    with (
        patch(EXCHANGE, autospec=True, side_effect=failure),
        patch("shuffify.routes.core.report_blocking_incident") as report,
    ):
        response = auth_client.get(SPOTIFY_CALLBACK, query_string={"code": "fake-code", "state": kept["state"]})
    assert response.status_code == 302
    if expected:
        report.assert_called_once_with(BlockingIncident.SPOTIFY_UNAVAILABLE)
    else:
        report.assert_not_called()


def test_disconnect_blocks_old_oauth_callback_before_exchange(auth_client, public_origin):
    kept = start_connect(auth_client)
    response = auth_client.post("/api/account/disconnect")
    assert response.status_code == 200
    assert response.json["state"] == "withdrawn"

    with patch(EXCHANGE, autospec=True, return_value=exchanged()) as exchange:
        auth_client.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": kept["state"]})
        exchange.assert_not_called()
    assert "spotify_token" not in session_of(auth_client)


def test_disconnect_during_exchange_blocks_grant_storage(auth_client, public_origin):
    kept = start_connect(auth_client)

    def exchange(*args, **kwargs):
        from sqlalchemy.orm import Session

        from shuffify.services.workspace_control import withdraw_workspace

        with Session(db.engine) as storage, storage.begin():
            connection = storage.query(SpotifyConnection).one()
            withdraw_workspace(storage, connection.workspace_id)
        return exchanged()

    with patch(EXCHANGE, autospec=True, side_effect=exchange):
        auth_client.get(SPOTIFY_CALLBACK, query_string={"code": "spotify-code", "state": kept["state"]})
    with auth_client.application.app_context():
        connection = SpotifyConnection.query.one()
        assert connection.client_id is None
        assert connection.encrypted_refresh_token is None
