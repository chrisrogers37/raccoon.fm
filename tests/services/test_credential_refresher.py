"""CredentialRefresher: every refresh uses the refresh token stored on the Spotify connection and stores a rotated one.

The tests marked integration run on PostgreSQL, for the row lock, the
transaction-local lock timeout and two processes refreshing one row; they
depend only on transaction-scoped state, so they cover a transaction-mode
pooler too. The rest run on the default SQLite database.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import create_autospec, patch
from uuid import uuid4

import pytest
import requests
from flask import session as flask_session
from flask.sessions import SecureCookieSession
from sqlalchemy import delete, event, insert, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from werkzeug.serving import make_server

from config import HARNESS_FAKE_CLIENT_ID as FAKE_CLIENT_ID
from config import TestConfig
from harness.fake_spotify import create_app as create_fake_spotify
from harness.fake_spotify import tokens as fake_tokens
from raccoon import create_app
from raccoon.models.db import ActivityLog, PlaylistSnapshot, SpotifyConnection, Workspace, db
from raccoon.routes import require_auth
from raccoon.services import credential_refresher, grant_probe, workspace_control
from raccoon.services.auth_service import AuthService, session_token, token_binding
from raccoon.services.credential_refresher import LOCK_TIMEOUT_SECONDS, CredentialRefresher, expired_token
from raccoon.services.executors import JobExecutorService
from raccoon.services.operations.control import read_retry_delay
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.token_service import TokenEncryptionError, TokenService
from raccoon.services.user_service import UserService
from raccoon.services.workshop_commit_service import WorkshopCommitService
from raccoon.spotify.api import SpotifyAPI
from raccoon.spotify.auth import DEFAULT_SCOPES, SpotifyAuthManager, TokenInfo
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, guard_spotify_dispatch
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyGrantRevoked,
    SpotifyReadTransientError,
    SpotifyRefreshUnavailable,
    SpotifyTokenError,
)
from raccoon.worker import OperationWorker
from tests import spotify_urls
from tests.mutable_spotify import MutableSpotify, uri
from tests.playlist_setup_fixtures import PLAYLISTS, SetupSpotify
from tests.queued_operations import post_and_run
from tests.routes.test_playlist_setup_routes import put_settings, reviewed_body
from tests.routes.test_routine_policy import SOURCE, create, raid_watch, sign_in
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import break_connection, make_workspace, session_values


class RotatingSpotify:
    """Spotify's token endpoint as a PKCE refresh may answer it.

    Each refresh issues a new refresh token, and the one presented stops
    working; presenting it again is ``invalid_grant``. ``rotate=False``
    answers with the token presented, as Spotify may.
    """

    def __init__(self, first="refresh-1", *, rotate=True):
        self.live, self.rotate = {first}, rotate
        self.presented, self.issued = [], 1

    def refresh_token(self, token_info):
        presented = token_info.refresh_token
        self.presented.append(presented)
        if presented not in self.live:
            raise SpotifyGrantRevoked("Token refresh failed: Invalid refresh token", error="invalid_grant")
        token = presented
        if self.rotate:
            self.issued += 1
            token = f"refresh-{self.issued}"
            self.live = {token}
        return TokenInfo(
            access_token=f"access-{len(self.presented)}", token_type="Bearer",
            expires_at=time.time() + 3600, refresh_token=token,
        )


def auth_manager(spotify):
    manager = create_autospec(SpotifyAuthManager, instance=True)
    manager.refresh_token.side_effect = spotify.refresh_token
    return manager


@pytest.fixture(autouse=True)
def no_kept_tokens():
    """Kept tokens live for the process; each test starts and ends without one."""
    credential_refresher._kept.clear()
    yield
    credential_refresher._kept.clear()


@pytest.fixture
def connection(app_ctx):
    workspace = make_workspace(
        "refreshing_user", client_id=FAKE_CLIENT_ID, encrypted_refresh_token=TokenService.encrypt_token("refresh-1")
    )
    db.session.commit()
    return workspace.spotify_connection


def stored(connection_id):
    """The connection row's refresh token, as stored now."""
    with Session(db.engine) as session:
        return session.get(SpotifyConnection, connection_id).encrypted_refresh_token


def failing_commits(count):
    """Make the next ``count`` commits of the refresher's sessions fail, as a dropped connection would."""
    failures = [OperationalError("COMMIT", {}, Exception("connection lost"))] * count

    def fail(session):
        if failures and session is not db.session():
            raise failures.pop()

    event.listen(Session, "before_commit", fail)
    return fail


def bound_refresher(manager, connection_id, *, client_id=FAKE_CLIENT_ID, credential_generation=0, **options):
    return CredentialRefresher(
        manager, connection_id, client_id=client_id, credential_generation=credential_generation, **options,
    )


def answering(spotify, meanwhile):
    """``spotify``'s refresh, with ``meanwhile`` run once it has answered and before the refresher has the answer."""

    def refresh_token(token_info):
        answer = spotify.refresh_token(token_info)
        meanwhile()
        return answer

    return SimpleNamespace(refresh_token=refresh_token)


def next_check():
    """The 12-hour check of the connection that is due next. A connection is first due 12 hours after it was made."""
    return grant_probe.probe_one(now=datetime.now(timezone.utc) + grant_probe.PROBE_INTERVAL)


class TestRefresh:
    def test_a_refresh_uses_the_stored_token_and_stores_the_rotated_one(self, connection):
        spotify = RotatingSpotify()

        token = bound_refresher(auth_manager(spotify), connection.id).refresh_token(expired_token())

        assert spotify.presented == ["refresh-1"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"
        assert token.access_token == "access-1"
        assert token.refresh_token is None

    @pytest.mark.parametrize("client_type", ["web", "worker"])
    @pytest.mark.parametrize("field", ["client_id", "credential_generation"])
    def test_a_stale_client_does_not_send_a_replacement_grant(self, connection, monkeypatch, client_type, field):
        spotify = RotatingSpotify(rotate=False)
        monkeypatch.setattr(SpotifyAuthManager, "refresh_token", lambda self, token: spotify.refresh_token(token))
        if client_type == "web":
            active = TokenInfo(access_token="active", token_type="Bearer", expires_at=time.time() + 3600)
            client = AuthService.get_authenticated_api(
                SpotifyCredentials(connection.client_id), session_token(active, token_binding(connection)),
                connection=connection,
            )
        else:
            client = JobExecutorService._get_spotify_api(connection.workspace)
        calls_before = list(spotify.presented)
        if field == "client_id":
            connection.client_id = "b" * 32
        else:
            connection.credential_generation += 1
        connection.encrypted_refresh_token = TokenService.encrypt_token("replacement")
        db.session.commit()

        with pytest.raises(SpotifyRefreshUnavailable):
            client._handle_token_refresh()

        assert spotify.presented == calls_before
        assert TokenService.decrypt_token(stored(connection.id)) == "replacement"

    def test_the_refresh_token_the_client_holds_is_never_presented(self, connection):
        spotify = RotatingSpotify()
        held = TokenInfo(access_token="old", token_type="Bearer", expires_at=0, refresh_token="refresh-1-copy")

        bound_refresher(auth_manager(spotify), connection.id).refresh_token(held)

        assert spotify.presented == ["refresh-1"]

    def test_each_refresh_reads_the_token_stored_since(self, connection):
        spotify = RotatingSpotify()
        first, second = (bound_refresher(auth_manager(spotify), connection.id) for _ in range(2))

        first.refresh_token()
        second.refresh_token()
        first.refresh_token()

        assert spotify.presented == ["refresh-1", "refresh-2", "refresh-3"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-4"

    def test_a_refresh_that_keeps_the_token_writes_nothing(self, connection):
        """Fernet ciphertext differs on every encryption, so a rewrite of the same token would show."""
        before = stored(connection.id)

        bound_refresher(auth_manager(RotatingSpotify(rotate=False)), connection.id).refresh_token()

        assert stored(connection.id) == before

    def test_an_unexpired_token_is_used_as_it_is(self, connection):
        spotify = RotatingSpotify()
        refresher = bound_refresher(auth_manager(spotify), connection.id)
        fresh = TokenInfo(access_token="fresh", token_type="Bearer", expires_at=time.time() + 600)

        assert refresher.ensure_valid_token(fresh) is fresh
        assert refresher.ensure_valid_token(expired_token()).access_token == "access-1"
        assert spotify.presented == ["refresh-1"]

    def test_a_connection_marked_broken_during_a_refresh_stores_the_new_token_and_gives_no_access(
        self, connection, monkeypatch,
    ):
        spotify = RotatingSpotify()
        marking = answering(spotify, lambda: break_connection(connection, "user_not_allowed"))

        with pytest.raises(SpotifyDispatchBlocked):
            bound_refresher(marking, connection.id).refresh_token()

        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"
        # The check every 12 hours includes a broken connection. It sends the stored token.
        monkeypatch.setattr(SpotifyAuthManager, "refresh_token", lambda self, token: spotify.refresh_token(token))
        assert next_check()
        assert spotify.presented == ["refresh-1", "refresh-2"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-3"

    @pytest.mark.parametrize("change", ["app", "account", "generation"])
    def test_a_connect_during_a_refresh_keeps_its_own_token(self, connection, change):
        connection_id, workspace, account = connection.id, connection.workspace, connection.spotify_id

        def connect():
            grant = {"client_id": FAKE_CLIENT_ID, "expected_version": (FAKE_CLIENT_ID, 0)}
            spotify_id = account
            if change == "app":
                grant["client_id"] = "b" * 32
            elif change == "account":
                # Another account can connect once the first one is disconnected and erased.
                spotify_id = "another_user"
                with Session(db.engine) as storage, storage.begin():
                    workspace_control.withdraw_workspace(storage, workspace.id)
                    storage.execute(delete(SpotifyConnection).where(SpotifyConnection.id == connection_id))
                    control = workspace_control.reopen_workspace(storage, workspace.id)
                db.session.expire_all()
                grant.update(expected_version=(None, None), control_generation=control.generation)
            UserService.connect_spotify(workspace, {"id": spotify_id}, "connected-since", **grant)

        with pytest.raises(SpotifyRefreshUnavailable):
            bound_refresher(answering(RotatingSpotify(), connect), connection_id).refresh_token()

        assert TokenService.decrypt_token(stored(connection_id)) == "connected-since"
        assert credential_refresher._kept == {}

    def test_the_row_is_found_only_when_a_refresh_needs_it(self, connection):
        calls = []

        def find():
            calls.append(1)
            return connection.id

        refresher = bound_refresher(auth_manager(RotatingSpotify()), find)
        refresher.ensure_valid_token(TokenInfo(access_token="fresh", token_type="Bearer", expires_at=time.time() + 60))
        assert calls == []
        refresher.refresh_token()
        assert calls == [1]


class TestNoStoredToken:
    @pytest.mark.parametrize("row", ["no row", "unknown id"])
    def test_there_is_nothing_to_refresh_with(self, connection, row):
        spotify = RotatingSpotify()
        connection_id = None if row == "no row" else connection.id + 1

        with pytest.raises(SpotifyTokenError) as raised:
            bound_refresher(auth_manager(spotify), connection_id).refresh_token()

        assert not isinstance(raised.value, SpotifyReadTransientError)
        assert spotify.presented == []

    def test_a_stored_token_that_cannot_be_decrypted_is_named_without_its_text(self, connection):
        connection.encrypted_refresh_token = "not-a-fernet-token"
        db.session.commit()

        with pytest.raises(SpotifyTokenError) as raised:
            bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()

        assert "not-a-fernet-token" not in str(raised.value)
        assert isinstance(raised.value.__cause__, TokenEncryptionError)


class TestDatabaseErrorsAreTransient:
    def test_a_database_error_finding_the_row(self, connection):
        def find():
            raise OperationalError("SELECT", {}, Exception("connection lost"))

        with pytest.raises(SpotifyRefreshUnavailable) as raised:
            bound_refresher(auth_manager(RotatingSpotify()), find).refresh_token()

        assert raised.value.retry_after == LOCK_TIMEOUT_SECONDS

    def test_a_database_error_before_spotify_answers(self, connection, monkeypatch):
        spotify = RotatingSpotify()

        def unavailable(storage, connection_id, version):
            raise OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))

        monkeypatch.setattr(credential_refresher, "_locked_stored_token", unavailable)
        with pytest.raises(SpotifyRefreshUnavailable):
            bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == []

    def test_the_worker_defers_it_and_the_web_does_not_sign_out(self):
        unavailable = SpotifyRefreshUnavailable("x", retry_after=LOCK_TIMEOUT_SECONDS)

        assert read_retry_delay(unavailable) is not None
        assert not isinstance(unavailable, SpotifyTokenError)

    def test_a_database_error_at_the_dispatch_check(self, connection):
        spotify = RotatingSpotify()

        def check():
            raise OperationalError("SELECT lease", {}, Exception("connection lost"))

        with guard_spotify_dispatch(check), pytest.raises(SpotifyRefreshUnavailable):
            bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == []

    def test_a_database_error_at_the_dispatch_check_after_a_401_takes_the_503_path(self, connection):
        spotify, answered = RotatingSpotify(), []
        token = TokenInfo(access_token="access-0", token_type="Bearer", expires_at=time.time() + 3600)
        api = SpotifyAPI(token, auth_manager=bound_refresher(auth_manager(spotify), connection.id))

        def rejected(method, url, **kwargs):
            answered.append(method)
            response = requests.Response()
            response.status_code = 401
            return response

        def check():
            if answered:  # the database fails once Spotify has answered 401
                raise OperationalError("SELECT lease", {}, Exception("connection lost"))

        api._http._session.request = rejected
        with guard_spotify_dispatch(check), pytest.raises(SpotifyRefreshUnavailable) as raised:
            api._http.put("/playlists/p1/items", json={"uris": ["a"]})

        # The web answers it 503 and keeps the session, where "Session expired" is a 401.
        assert not isinstance(raised.value, SpotifyTokenError)
        assert answered == ["PUT"] and spotify.presented == []

    @pytest.mark.parametrize("where", ["dispatch check", "reservation"])
    def test_a_database_error_at_the_token_requests_guard(self, connection, monkeypatch, where):
        failure = OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))
        checks, reads = [], []
        read_stored = credential_refresher._locked_stored_token

        def check():
            checks.append(True)
            if where == "dispatch check" and len(checks) == 2:  # the token request's own check
                raise failure

        def read(storage, connection_id, version):
            reads.append(True)
            if where == "reservation" and len(reads) == 2:  # the reservation taken inside the token request
                raise failure
            return read_stored(storage, connection_id, version)

        monkeypatch.setattr(credential_refresher, "_locked_stored_token", read)
        manager = SpotifyAuthManager(SpotifyCredentials(FAKE_CLIENT_ID))
        manager._TOKEN_URL = "http://127.0.0.1:9/api/token"  # the guard fails before a connection opens
        with guard_spotify_dispatch(check), pytest.raises(SpotifyRefreshUnavailable) as raised:
            bound_refresher(manager, connection.id).refresh_token()

        assert raised.value.__cause__ is failure

    def test_a_database_error_at_the_check_after_the_store_leaves_the_new_token_stored(self, connection, monkeypatch):
        failure = OperationalError("SELECT current grant", {}, Exception("server closed the connection"))

        def unavailable(engine):
            raise failure

        monkeypatch.setattr(workspace_control, "Session", unavailable)
        with pytest.raises(SpotifyRefreshUnavailable) as raised:
            bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()

        assert raised.value.__cause__ is failure
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"


class TestFailedSave:
    """A rotated token whose store fails is kept by this process for its next refresh, and only that long."""

    @pytest.fixture
    def commits_fail(self):
        listeners = []

        def arm(count):
            listeners.append(failing_commits(count))

        yield arm
        for listener in listeners:
            event.remove(Session, "before_commit", listener)

    def test_a_store_that_fails_once_is_stored_by_the_retry(self, connection, commits_fail):
        commits_fail(1)

        bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()

        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"
        assert credential_refresher._kept == {}

    def test_the_next_refresh_uses_the_kept_token_and_the_store_catches_up(self, connection, commits_fail):
        spotify = RotatingSpotify()
        before = stored(connection.id)
        commits_fail(2)

        bound_refresher(auth_manager(spotify), connection.id).refresh_token()
        assert stored(connection.id) == before
        assert connection.id in credential_refresher._kept

        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == ["refresh-1", "refresh-2"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-3"
        assert credential_refresher._kept == {}

    def test_a_database_failure_after_the_refresh_response_preserves_the_rotation(self, connection, monkeypatch):
        spotify = RotatingSpotify()
        original = credential_refresher._locked_stored_token
        failures = []

        def read(storage, connection_id, version):
            if spotify.presented and not failures:
                failures.append(True)
                raise OperationalError("SELECT current grant", {}, Exception("fixture connection loss"))
            return original(storage, connection_id, version)

        monkeypatch.setattr(credential_refresher, "_locked_stored_token", read)
        fresh = bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert fresh.access_token == "access-1"
        assert spotify.presented == ["refresh-1"]
        assert failures == [True]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"

    def test_kept_rotation_expires_without_another_lookup_after_withdrawal(self, connection, commits_fail, monkeypatch):
        from raccoon.services.workspace_control import withdraw_workspace

        connection_id, workspace_id = connection.id, connection.workspace_id
        monkeypatch.setattr(credential_refresher, "KEPT_TOKEN_TTL_SECONDS", 1.0)
        commits_fail(2)
        bound_refresher(auth_manager(RotatingSpotify()), connection_id).refresh_token()
        timer = credential_refresher._kept[connection_id].timer

        # The withdrawal transaction has no caller-side keeper to invalidate.
        with Session(db.engine) as storage, storage.begin():
            withdraw_workspace(storage, workspace_id)
        assert stored(connection_id) is None
        timer.join(timeout=10)
        assert not timer.is_alive()
        assert connection_id not in credential_refresher._kept

    def test_store_retry_discards_a_rotation_after_the_generation_changes(self, connection, commits_fail, monkeypatch):
        connection_id = connection.id
        before = stored(connection_id)
        store_again = CredentialRefresher._store_again

        def reconnect_first(connection_id, rotated, error):
            # Preserve the ciphertext to prove the generation itself fences the retry.
            connection.credential_generation += 1
            db.session.commit()
            store_again(connection_id, rotated, error)

        monkeypatch.setattr(CredentialRefresher, "_store_again", staticmethod(reconnect_first))
        commits_fail(1)

        with pytest.raises(SpotifyRefreshUnavailable):
            bound_refresher(auth_manager(RotatingSpotify()), connection_id).refresh_token()

        assert stored(connection_id) == before
        assert credential_refresher._kept == {}

    @pytest.mark.parametrize("retry_fails", [False, True])
    def test_a_connection_marked_broken_before_the_retry_gives_no_access(
        self, connection, commits_fail, monkeypatch, retry_fails,
    ):
        before = stored(connection.id)
        store_again = CredentialRefresher._store_again

        def marked_first(connection_id, rotated, error):
            break_connection(connection, "user_not_allowed")
            if retry_fails:
                commits_fail(1)
            store_again(connection_id, rotated, error)

        monkeypatch.setattr(CredentialRefresher, "_store_again", staticmethod(marked_first))
        commits_fail(1)

        with pytest.raises(SpotifyDispatchBlocked):
            bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()

        if retry_fails:
            assert stored(connection.id) == before
            assert credential_refresher._kept[connection.id].token == "refresh-2"
        else:
            assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"
            assert credential_refresher._kept == {}

    def test_new_generation_does_not_inherit_a_kept_token_for_the_same_ciphertext(self, connection, commits_fail):
        commits_fail(2)
        bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()
        connection.credential_generation += 1
        db.session.commit()
        spotify = RotatingSpotify(rotate=False)

        bound_refresher(
            auth_manager(spotify), connection.id, credential_generation=connection.credential_generation,
        ).refresh_token()

        assert spotify.presented == ["refresh-1"]
        assert credential_refresher._kept == {}

    def test_a_refresh_waiting_for_the_row_lock_uses_the_kept_token(self, connection, commits_fail, monkeypatch):
        """The failed commit releases the lock, and the waiting refresh runs before the retry."""
        spotify = RotatingSpotify()
        store_again = CredentialRefresher._store_again

        def waiting_refresh_first(connection_id, rotated, error):
            bound_refresher(auth_manager(spotify), connection_id).refresh_token()
            store_again(connection_id, rotated, error)

        monkeypatch.setattr(CredentialRefresher, "_store_again", staticmethod(waiting_refresh_first))
        commits_fail(1)

        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == ["refresh-1", "refresh-2"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-3"
        assert credential_refresher._kept == {}

    def test_retries_in_lock_order_store_the_newest_token(self, connection, commits_fail, monkeypatch):
        """Both commits fail, the second refresh having used the first's token; the first retries first."""
        spotify = RotatingSpotify()
        store_again, failed = CredentialRefresher._store_again, []

        def in_lock_order(connection_id, rotated, error):
            failed.append((rotated, error))
            if len(failed) == 1:
                bound_refresher(auth_manager(spotify), connection_id).refresh_token()
            else:
                for queued in failed:
                    store_again(connection_id, *queued)

        monkeypatch.setattr(CredentialRefresher, "_store_again", staticmethod(in_lock_order))
        commits_fail(2)

        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == ["refresh-1", "refresh-2"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-3"
        assert credential_refresher._kept == {}

    def test_the_kept_token_stands_in_even_without_a_rotation(self, connection, commits_fail):
        spotify = RotatingSpotify()
        commits_fail(2)
        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        spotify.rotate = False
        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == ["refresh-1", "refresh-2"]
        assert TokenService.decrypt_token(stored(connection.id)) == "refresh-2"
        assert credential_refresher._kept == {}

    def test_the_kept_token_is_dropped_when_the_stored_token_changes(self, connection, commits_fail):
        spotify = RotatingSpotify()
        commits_fail(2)
        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        connection.encrypted_refresh_token = TokenService.encrypt_token("signed-in-again")
        db.session.commit()
        spotify.live.add("signed-in-again")
        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        assert spotify.presented == ["refresh-1", "signed-in-again"]
        assert credential_refresher._kept == {}

    def test_no_log_line_or_exception_text_holds_a_refresh_token(
        self, connection, commits_fail, raccoon_logs, monkeypatch,
    ):
        spotify = RotatingSpotify()
        commits_fail(2)
        bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        def unavailable(storage, connection_id, version):
            raise OperationalError("SELECT ... FOR NO KEY UPDATE", {}, Exception("lock timeout"))

        monkeypatch.setattr(credential_refresher, "_locked_stored_token", unavailable)
        with pytest.raises(SpotifyRefreshUnavailable) as raised:
            bound_refresher(auth_manager(spotify), connection.id).refresh_token()

        kept = credential_refresher._kept[connection.id]
        assert kept.token == "refresh-2"
        assert "Storing the rotated refresh token" in raccoon_logs.text
        for logged in (raccoon_logs.text, str(raised.value), repr(credential_refresher._kept)):
            assert "refresh-2" not in logged
            assert "refresh-1" not in logged

    def test_its_log_lines_name_the_user_by_internal_id(self, connection, commits_fail, raccoon_logs):
        commits_fail(2)

        bound_refresher(auth_manager(RotatingSpotify()), connection.id).refresh_token()

        assert f"refresh token for connection {connection.id} failed again" in raccoon_logs.text
        assert connection.spotify_id not in raccoon_logs.text


class TestTypedFailureHook:
    @pytest.mark.parametrize("failure", [
        SpotifyAppRejected("Token refresh failed: Invalid client", error="invalid_client"),
        SpotifyGrantRevoked("Token refresh failed: Refresh token revoked", error="invalid_grant"),
    ])
    def test_a_refusal_calls_the_hook_once_and_still_raises(self, connection, failure):
        manager = create_autospec(SpotifyAuthManager, instance=True)
        manager.refresh_token.side_effect = failure
        seen = []

        with pytest.raises(type(failure)) as raised:
            bound_refresher(manager, connection.id, on_typed_failure=seen.append).refresh_token()

        assert raised.value is failure
        assert seen == [failure]

    def test_no_hook_for_a_success_or_another_refusal(self, connection):
        seen = []
        bound_refresher(
            auth_manager(RotatingSpotify()), connection.id, on_typed_failure=seen.append,
        ).refresh_token()
        manager = create_autospec(SpotifyAuthManager, instance=True)
        manager.refresh_token.side_effect = SpotifyTokenError("Token refresh failed: server error")
        with pytest.raises(SpotifyTokenError):
            bound_refresher(manager, connection.id, on_typed_failure=seen.append).refresh_token()

        assert seen == []

    def test_a_hook_that_raises_does_not_change_the_failure(self, connection):
        failure = SpotifyGrantRevoked("Token refresh failed: Refresh token revoked", error="invalid_grant")
        manager = create_autospec(SpotifyAuthManager, instance=True)
        manager.refresh_token.side_effect = failure

        def broken(_failure):
            raise RuntimeError("hook failed")

        with pytest.raises(SpotifyGrantRevoked) as raised:
            bound_refresher(manager, connection.id, on_typed_failure=broken).refresh_token()

        assert raised.value is failure


# ---------------------------------------------------------------------------
# PostgreSQL
# ---------------------------------------------------------------------------

REDIRECT = "http://127.0.0.1:8000/callback"
# Every connection the app under test opens carries this name, so a test can find them in pg_stat_activity.
APPLICATION = "credential-refresher-" + uuid4().hex
# Enough rotations for any test here: each refresh the fake answers with a new token uses one.
ROTATE = {"operation": "POST /api/token", "kind": "rotate_refresh", "times": 20}
EXPIRED_SESSION_TOKEN = {"access_token": "expired-access", "token_type": "Bearer", "expires_at": 0}


def fake_refresh_token(user="alice"):
    return fake_tokens.mint("refresh", user=user, scope=" ".join(DEFAULT_SCOPES), client_id=FAKE_CLIENT_ID)


@pytest.fixture(scope="module")
def fake_spotify_server():
    app = create_fake_spotify()
    registered = app.test_client().post("/_fake/apps", json={"client_id": FAKE_CLIENT_ID, "redirect_uris": [REDIRECT]})
    assert registered.status_code == 201, registered.get_json()
    server = make_server("127.0.0.1", 0, app, threaded=True)
    app.config["ORIGIN"] = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield app
    server.shutdown()


@pytest.fixture
def fake_spotify(fake_spotify_server, monkeypatch):
    """The fake Spotify, reset, with every Spotify URL the app uses pointed at it."""
    config = fake_spotify_server.config
    config["STORE"].reset()
    config["FAULTS"].clear()
    config["VIOLATIONS"].clear()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    spotify_urls.repoint(monkeypatch, config["ORIGIN"])
    yield fake_spotify_server
    assert list(config["VIOLATIONS"]) == [], "the app sent Spotify something it does not document"


@pytest.fixture
def make_postgres_app(postgres_repository, monkeypatch, tmp_path):
    """Build the app on the test PostgreSQL schema, with the Spotify credentials the fake takes."""
    engine = postgres_repository.engine
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
    apps = []

    def make(**engine_options):
        monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS", {
            "execution_options": engine.get_execution_options(),
            "connect_args": {"application_name": APPLICATION}, **engine_options,
        })
        app = create_app("testing")
        apps.append(app)
        return app

    yield make
    for app in apps:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


@pytest.fixture
def postgres_app(make_postgres_app):
    app = make_postgres_app()
    with app.app_context():
        yield app


def add_workspace(spotify_id="alice", refresh_token=None):
    """A workspace connected to ``spotify_id`` through the fake's app, holding a refresh token: its id and its
    connection's."""
    workspace = make_workspace(
        spotify_id, spotify_id, client_id=FAKE_CLIENT_ID,
        encrypted_refresh_token=TokenService.encrypt_token(refresh_token or fake_refresh_token(spotify_id)),
    )
    db.session.commit()
    ids = SimpleNamespace(
        workspace=workspace.id, connection=workspace.spotify_connection.id,
        session=session_values(workspace, access_token=None), binding=token_binding(workspace.spotify_connection),
    )
    db.session.remove()
    return ids


def stored_token(engine, connection_id):
    """The connection row's refresh token, decrypted, as stored now."""
    with Session(engine) as storage:
        return TokenService.decrypt_token(storage.get(SpotifyConnection, connection_id).encrypted_refresh_token)


def refresher(connection_id, **options):
    return bound_refresher(SpotifyAuthManager(SpotifyCredentials(FAKE_CLIENT_ID)), connection_id, **options)


def in_app(app, function):
    def run():
        with app.app_context():
            return function()

    return run


def wait_for(condition, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


class HeldRefresh:
    """An auth manager whose first refresh waits at Spotify, the connection row locked, until released."""

    def __init__(self, manager):
        self.manager, self.presented = manager, []
        self.held, self.release = threading.Event(), threading.Event()
        self._lock = threading.Lock()

    def refresh_token(self, token_info):
        with self._lock:
            self.presented.append(token_info.refresh_token)
            first = len(self.presented) == 1
        if first:
            self.held.set()
            assert self.release.wait(30)
        return self.manager.refresh_token(token_info)


def row_locked(engine, row_id, model=SpotifyConnection):
    """Whether another transaction holds a lock on the row that a refresh (or an inventory write) would wait for."""
    try:
        with engine.begin() as connection:
            connection.execute(
                select(model.id).where(model.id == row_id).with_for_update(key_share=True, nowait=True)
            ).all()
    except OperationalError as error:
        if getattr(error.orig, "pgcode", None) == "55P03":
            return True
        raise
    return False


@contextmanager
def row_lock_held(engine, connection_id):
    """Hold the connection row's lock in another transaction, as a refresh in the other process does."""
    with engine.connect() as holder, holder.begin():
        holder.execute(
            select(SpotifyConnection.id).where(SpotifyConnection.id == connection_id).with_for_update(key_share=True)
        ).all()
        yield


def waiting_backends(engine):
    """The app's connections that are waiting for a lock."""
    with engine.connect() as observer:
        return observer.scalars(text(
            "SELECT pid FROM pg_stat_activity WHERE application_name = :name AND wait_event_type = 'Lock'"
        ), {"name": APPLICATION}).all()


@pytest.fixture(params=["lock timeout", "dropped connection"])
def refusal(request, postgres_repository, monkeypatch):
    """The database refusing the next refresh of a connection row.

    Another transaction holds the row's lock, and the refresh either waits
    past its lock timeout or has its connection dropped while it waits.
    """
    engine = postgres_repository.engine
    dropping = request.param == "dropped connection"
    monkeypatch.setattr(credential_refresher, "LOCK_TIMEOUT_SECONDS", 30 if dropping else 1)
    dropped = []

    def drop_the_waiting_refresh(stop):
        while not stop.is_set():
            waiting = waiting_backends(engine)
            if waiting:
                with engine.connect() as admin:
                    admin.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": waiting[0]})
                dropped.append(waiting[0])
                return
            time.sleep(0.02)

    @contextmanager
    def refuse(connection_id):
        stop = threading.Event()
        dropper = threading.Thread(target=drop_the_waiting_refresh, args=(stop,))
        with row_lock_held(engine, connection_id):
            if dropping:
                dropper.start()
            started = time.monotonic()
            try:
                yield
            finally:
                stop.set()
                if dropping:
                    dropper.join()
            elapsed = time.monotonic() - started
        if dropping:
            assert len(dropped) == 1 and elapsed < 20, "the refresh's connection was not dropped while it waited"

    return refuse


@pytest.mark.integration
class TestOneStoredToken:
    def test_the_web_and_the_worker_each_refresh_with_the_others_rotated_token(
        self, postgres_app, fake_spotify, postgres_repository,
    ):
        fake_spotify.config["FAULTS"].arm(ROTATE)
        first = fake_refresh_token()
        ids = add_workspace(refresh_token=first)
        engine = postgres_repository.engine

        JobExecutorService._get_spotify_api(db.session.get(Workspace, ids.workspace))  # a run's client refreshes first
        after_worker = stored_token(engine, ids.connection)
        with postgres_app.test_request_context():
            flask_session.update(ids.session)
            assert require_auth() is not None  # no access token in the session: one is minted
        after_web = stored_token(engine, ids.connection)
        JobExecutorService._get_spotify_api(db.session.get(Workspace, ids.workspace))

        # The fake refuses a replaced token, so each refresh presented the newest one.
        assert len({first, after_worker, after_web, stored_token(engine, ids.connection)}) == 4
        assert fake_spotify.config["STORE"].replaced_refresh_tokens == {first, after_worker, after_web}

    def test_two_refreshes_at_once_both_succeed_one_after_the_other(
        self, postgres_app, fake_spotify, postgres_repository,
    ):
        fake_spotify.config["FAULTS"].arm(ROTATE)
        first = fake_refresh_token()
        ids = add_workspace(refresh_token=first)
        held = HeldRefresh(SpotifyAuthManager(SpotifyCredentials(FAKE_CLIENT_ID)))

        with ThreadPoolExecutor(max_workers=2) as pool:
            web = pool.submit(in_app(postgres_app, bound_refresher(held, ids.connection).refresh_token))
            try:
                assert held.held.wait(10)
                worker = pool.submit(in_app(postgres_app, bound_refresher(held, ids.connection).refresh_token))
                assert wait_for(lambda: waiting_backends(postgres_repository.engine)), "the second refresh never waited"
            finally:
                held.release.set()
            refreshed = web.result(timeout=20), worker.result(timeout=20)

        assert all(token.access_token for token in refreshed)
        assert held.presented[0] == first and held.presented[1] not in (None, first)
        assert stored_token(postgres_repository.engine, ids.connection) not in held.presented

    def test_a_web_refresh_does_not_wait_for_a_run_holding_its_credential_lock(
        self, postgres_app, fake_spotify,
    ):
        ids = add_workspace()
        repository = OperationRepository(db.engine)
        holding, done = threading.Event(), threading.Event()

        def long_run():
            with repository.target_locks([f"credential:{ids.connection}"], timeout_s=5) as acquired:
                assert acquired
                holding.set()
                assert done.wait(20)

        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(in_app(postgres_app, long_run))
            try:
                assert holding.wait(10)
                started = time.monotonic()
                with postgres_app.test_request_context():
                    flask_session.update(ids.session, spotify_token={**EXPIRED_SESSION_TOKEN, **ids.binding})
                    api = require_auth()
                elapsed = time.monotonic() - started
            finally:
                done.set()
            run.result(timeout=20)

        assert api is not None and api.token_info.access_token != "expired-access"
        assert elapsed < 5


@pytest.mark.integration
class TestTheLockIsTransactionLocal:
    def test_the_lock_timeout_lasts_for_the_refresh_transaction_only(
        self, make_postgres_app, fake_spotify, postgres_repository, monkeypatch,
    ):
        app = make_postgres_app(pool_size=1, max_overflow=0)
        with app.app_context():
            ids = add_workspace()
            refreshing = refresher(ids.connection)

            def pooled_lock_timeout():
                # The pool holds one connection, so this is the one each refresh used.
                with db.engine.connect() as connection:
                    return connection.scalar(text("SHOW lock_timeout"))

            refreshing.refresh_token()
            assert pooled_lock_timeout() == "0"
            monkeypatch.setattr(credential_refresher, "LOCK_TIMEOUT_SECONDS", 1)
            started = time.monotonic()
            with row_lock_held(postgres_repository.engine, ids.connection), pytest.raises(SpotifyRefreshUnavailable):
                refreshing.refresh_token()
            assert time.monotonic() - started < 5
            assert pooled_lock_timeout() == "0"

    def test_a_refresh_waiting_for_a_response_does_not_hold_the_connection_row(
        self, postgres_app, fake_spotify, postgres_repository,
    ):
        ids = add_workspace()
        engine = postgres_repository.engine
        held = HeldRefresh(SpotifyAuthManager(SpotifyCredentials(FAKE_CLIENT_ID)))

        with ThreadPoolExecutor(max_workers=1) as pool:
            refreshing = pool.submit(in_app(postgres_app, bound_refresher(held, ids.connection).refresh_token))
            try:
                assert held.held.wait(10)
                assert not row_locked(engine, ids.connection)
                with engine.begin() as connection:
                    connection.execute(text("SET LOCAL lock_timeout = '2s'"))
                    connection.execute(insert(ActivityLog).values(
                        workspace_id=ids.workspace, activity_type="login", description="During a refresh",
                    ))
            finally:
                held.release.set()
            refreshing.result(timeout=20)

        with Session(engine) as storage:
            assert storage.scalars(select(ActivityLog.description)).all() == ["During a refresh"]

    def test_the_hook_for_a_refused_refresh_runs_after_the_row_lock_is_released(
        self, postgres_app, fake_spotify, postgres_repository,
    ):
        ids = add_workspace()
        fake_spotify.config["FAULTS"].arm({"operation": "POST /api/token", "kind": "grant_revoked"})
        marked = []

        def mark(failure):
            # A hook that updates the same row, in a transaction of its own.
            with postgres_repository.engine.begin() as connection:
                connection.execute(text("SET LOCAL lock_timeout = '2s'"))
                connection.execute(
                    update(SpotifyConnection).where(SpotifyConnection.id == ids.connection)
                    .values(spotify_display_name="marked")
                )
            marked.append(failure.error)

        started = time.monotonic()
        with pytest.raises(SpotifyGrantRevoked):
            refresher(ids.connection, on_typed_failure=mark).refresh_token()

        assert marked == ["invalid_grant"]
        assert time.monotonic() - started < 2


@pytest.mark.integration
class TestADatabaseRefusalIsTransient:
    @pytest.mark.parametrize("where", ["client construction", "401 retry"])
    def test_the_request_answers_503_and_keeps_the_session(self, postgres_app, fake_spotify, refusal, where):
        ids = add_workspace()
        client = postgres_app.test_client()
        token = (EXPIRED_SESSION_TOKEN if where == "client construction" else
                 {"access_token": "not-a-fake-token", "token_type": "Bearer", "expires_at": time.time() + 3600})
        with client.session_transaction() as sess:
            sess.update(ids.session, spotify_token={**token, **ids.binding})
            before = dict(sess)
        # The review constructs a Spotify client, then reads the playlist. An
        # expired token refreshes at construction and a rejected token refreshes on 401.
        path = "/api/playlist/alicemix/operation-review"

        with refusal(ids.connection):
            response = client.get(path)

        assert response.status_code == 503, response.get_json()
        assert response.headers["Retry-After"] == str(credential_refresher.LOCK_TIMEOUT_SECONDS)
        with client.session_transaction() as sess:
            assert dict(sess) == before

    def test_a_run_whose_refresh_is_refused_is_deferred_not_failed(self, postgres_app, fake_spotify, refusal):
        ids = add_workspace()
        repository = OperationRepository(db.engine)
        row = repository.enqueue(kind="example", workspace_id=ids.workspace, targets=["alicemix"], payload={})
        clients = []

        def handler(runtime):
            clients.append(runtime.api)
            return {"success": True}

        worker = OperationWorker(postgres_app, repository=repository, handlers={"example": handler},
                                 heartbeat_interval=0)
        with refusal(ids.connection):
            assert worker.run_once(row.id) is False

        pending = repository.get(row.id)
        assert pending.state == "running" and pending.completed_at is None
        assert pending.journal["read_retry"]["next_attempt_at"]
        assert clients == []


@pytest.mark.integration
def test_a_failed_save_keeps_the_rotated_token_for_the_next_refresh(
    postgres_app, fake_spotify, postgres_repository, raccoon_logs,
):
    fake_spotify.config["FAULTS"].arm(ROTATE)
    first = fake_refresh_token()
    ids = add_workspace(refresh_token=first)
    engine = postgres_repository.engine
    failing = failing_commits(2)  # the store and its retry
    try:
        refresher(ids.connection).refresh_token()
    finally:
        event.remove(Session, "before_commit", failing)
    kept = credential_refresher._kept[ids.connection].token
    assert stored_token(engine, ids.connection) == first
    assert first in fake_spotify.config["STORE"].replaced_refresh_tokens  # Spotify takes only the kept one now

    refresher(ids.connection).refresh_token()

    assert stored_token(engine, ids.connection) not in (first, kept)
    assert credential_refresher._kept == {}
    assert first not in raccoon_logs.text and kept not in raccoon_logs.text


@pytest.mark.integration
def test_a_connection_marked_broken_during_a_refresh_keeps_the_token_spotify_answered_with(
    postgres_app, fake_spotify, postgres_repository,
):
    fake_spotify.config["FAULTS"].arm(ROTATE)
    replaced = fake_spotify.config["STORE"].replaced_refresh_tokens
    first = fake_refresh_token()
    ids = add_workspace(refresh_token=first)
    engine = postgres_repository.engine

    def mark():
        break_connection(db.session.get(SpotifyConnection, ids.connection), "user_not_allowed")

    marking = answering(SpotifyAuthManager(SpotifyCredentials(FAKE_CLIENT_ID)), mark)
    with pytest.raises(SpotifyDispatchBlocked):
        bound_refresher(marking, ids.connection).refresh_token()
    rotated = stored_token(engine, ids.connection)
    assert rotated != first and replaced == {first}

    # Spotify takes only the new token now, and that is the one the 12-hour check sends.
    assert next_check()
    assert replaced == {first, rotated}
    with Session(engine) as storage:
        connection = storage.get(SpotifyConnection, ids.connection)
        assert (connection.status, connection.broken_reason) == ("broken", "user_not_allowed")


class LockProbe:
    """A Spotify stand-in's calls, each checking first whether a transaction holds a workspace row's lock."""

    def __init__(self, spotify, engine, workspace_id):
        self._spotify, self._engine, self._workspace_id = spotify, engine, workspace_id
        self.probed, self.locked_calls = 0, []

    def __getattr__(self, name):
        value = getattr(self._spotify, name)
        if not callable(value):
            return value

        def call(*args, **kwargs):
            self.probed += 1
            if row_locked(self._engine, self._workspace_id, Workspace):
                self.locked_calls.append(name)
            return value(*args, **kwargs)

        return call


LOCKING_PATHS = ["raid watch", "playlist setup save", "routine activation", "worker workshop commit",
                 "workshop commit whose snapshot fails"]


@pytest.mark.integration
@pytest.mark.parametrize("path", LOCKING_PATHS)
def test_a_path_that_locks_the_users_row_ends_its_transaction_before_calling_spotify(
    path, postgres_app, postgres_repository, sample_token, monkeypatch, no_scraping,
):
    """A Spotify call while the workspace row is locked would hold up every other write to its inventory.

    These are the paths that take the lock (lock_workspace_inventory) and call
    Spotify in the same request or run. The routes that save or delete a
    snapshot or a saved session take it and call Spotify not at all.
    """
    monkeypatch.setattr("raccoon.services.worker_control.WorkerControlClient.poke", lambda self: None)
    monkeypatch.setattr("raccoon.services.worker_control.WorkerControlClient.registrations", lambda *args: None)
    workshop = path.startswith("worker") or path.startswith("workshop")
    owner = "alice" if workshop else "user123"
    stand_in = (MutableSpotify(SimpleNamespace(spotify_id=owner), target=[uri(1)]) if workshop else SetupSpotify(
        playlists={**PLAYLISTS, "mix0": {"name": "Mix 0", "collaborative": True},
                   "mix1": {"name": "Mix 1", "collaborative": True}, SOURCE: {"name": "External", "owner": "external"}},
    ))
    ids = add_workspace(owner)
    spotify = LockProbe(stand_in, postgres_repository.engine, ids.workspace)
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: spotify)
    client = sign_in(postgres_app, owner)

    if path == "raid watch":
        assert raid_watch(client, "mix0").status_code == 200
    elif path == "playlist setup save":
        _, body = reviewed_body(client, spotify, [{"op": "add_search_source", "search_query": "lofi"}])
        assert put_settings(client, spotify, body).status_code == 200
    elif path == "routine activation":
        response, _ = create(client, "mix1")
        assert response.status_code == 200, response.json
    elif path == "worker workshop commit":
        applied = post_and_run(client, spotify, "/api/workshop/target/commit",
                               json={"baseline_track_uris": [uri(1)], "track_uris": [uri(2)]})
        assert applied.operation["state"] == "succeeded"
    else:
        # The snapshot fails after it has taken the lock; the write to Spotify goes ahead.
        with postgres_app.test_request_context(), patch(
            "raccoon.services.playlist_snapshot_service.check_storage_growth", side_effect=RuntimeError("unexpected"),
        ):
            WorkshopCommitService(spotify).commit(
                "target", db.session.get(Workspace, ids.workspace), SecureCookieSession(), [uri(1)], [uri(2)],
            )
        assert stand_in.writes == [("update", "target", [uri(2)])]
        assert db.session.query(PlaylistSnapshot).count() == 0

    assert spotify.probed > 0
    assert spotify.locked_calls == []


@pytest.mark.parametrize("paused", [False, True])
def test_consent_probe_can_check_broken_retained_grant_without_issuing_access(connection, paused):
    from raccoon.services.workspace_control import set_workspace_paused

    connection.status = "broken"
    connection.broken_reason = "user_not_allowed"
    db.session.commit()
    connection_id, workspace_id = connection.id, connection.workspace_id
    if paused:
        with Session(db.engine) as storage, storage.begin():
            set_workspace_paused(storage, workspace_id, True)
    spotify = RotatingSpotify()
    manager = auth_manager(spotify)

    with pytest.raises(SpotifyDispatchBlocked):
        bound_refresher(manager, connection_id).refresh_token()
    assert spotify.presented == []

    failures = []
    probe = bound_refresher(manager, connection_id, probe_retained_grant=True, on_typed_failure=failures.append)
    with pytest.raises(SpotifyTokenError, match="cannot supply an access token"):
        probe.ensure_valid_token(expired_token())
    assert probe.refresh_token() is None
    assert TokenService.decrypt_token(stored(connection_id)) == "refresh-2"
    spotify.live.clear()
    with pytest.raises(SpotifyGrantRevoked) as rejected:
        probe.refresh_token()
    assert failures == [rejected.value]
    assert spotify.presented == ["refresh-1", "refresh-2"]


def test_consent_probe_refuses_withdrawal_and_stale_control_generation(connection):
    from raccoon.services.workspace_control import withdraw_workspace

    connection_id, workspace_id = connection.id, connection.workspace_id
    spotify = RotatingSpotify()
    manager = auth_manager(spotify)
    with pytest.raises(SpotifyRefreshUnavailable):
        bound_refresher(manager, connection_id, probe_retained_grant=True, control_generation=9).refresh_token()
    with Session(db.engine) as storage, storage.begin():
        withdraw_workspace(storage, workspace_id)
    with pytest.raises(SpotifyRefreshUnavailable):
        bound_refresher(manager, connection_id, probe_retained_grant=True).refresh_token()
    assert spotify.presented == []
