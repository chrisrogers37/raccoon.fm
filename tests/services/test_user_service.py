"""Signing in with Google, and connecting a Spotify account to the workspace."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from raccoon.models.db import LoginHistory, SpotifyConnection, User, Workspace, WorkspaceSettings, db
from raccoon.services import account_closure, user_service
from raccoon.services.google_oidc import GoogleIdentity
from raccoon.services.token_service import TokenService
from raccoon.services.user_service import (
    SpotifyAccountInUse,
    SpotifyAppInUse,
    SpotifyConnectionChanged,
    UserService,
    UserServiceError,
    WrongSpotifyAccount,
    connection_version,
)
from tests.routes.test_spotify_app import backend_app as backend_app
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.routes.test_spotify_app import postgres_repository as postgres_repository
from tests.services.test_scheduler_state_lock import threaded_app as threaded_app
from tests.workspaces import make_workspace

APP = "0123456789abcdef0123456789abcdef"


def identity(sub="google-sub-1", *, email="person@example.com", email_verified=True, name="Person",
             picture="https://example.com/person.png", hosted_domain=None):
    return GoogleIdentity(sub=sub, email=email, email_verified=email_verified, name=name, picture=picture,
                          hosted_domain=hosted_domain)


def profile(spotify_id="spotify-1", **fields):
    return {"id": spotify_id, "display_name": "Spotify Name", "uri": f"spotify:user:{spotify_id}", **fields}


class TestSignInWithGoogle:
    def test_the_first_sign_in_creates_the_person_and_a_first_workspace(self, app_ctx):
        result = UserService.sign_in_with_google(identity())

        assert result.is_new is True and result.previous_login_at is None
        person = User.query.one()
        assert (person.google_sub, person.email, person.email_verified) == ("google-sub-1", "person@example.com", True)
        assert (person.display_name, person.profile_image_url) == ("Person", "https://example.com/person.png")
        assert (person.login_count, person.last_login_at is not None) == (1, True)
        assert result.workspace.user_id == person.id
        assert result.workspace.name == "My workspace"
        assert result.workspace.spotify_connection is None

    @pytest.mark.parametrize(("address", "verified", "domain", "authoritative"), [
        (" Listener@Gmail.Com ", True, None, True),
        ("listener@example.com", True, "example.com", True),
        ("listener@example.com", True, None, False),
        ("listener@example.com", True, "  ", False),
        ("listener@example.com", False, "example.com", False),
        ("invalid", True, "example.com", False),
    ])
    def test_new_person_activity_address_requires_google_mailbox_authority(
        self, app_ctx, address, verified, domain, authoritative,
    ):
        claim = identity(email=address, email_verified=verified, hosted_domain=domain)
        created = UserService.sign_in_with_google(claim)
        person = created.workspace.user
        assert person.email == address and person.email_verified is verified
        assert person.activity_email_claim_current is authoritative

    def test_the_first_sign_in_creates_the_workspace_s_default_settings(self, app_ctx):
        result = UserService.sign_in_with_google(identity())

        assert WorkspaceSettings.query.filter_by(workspace_id=result.workspace.id).count() == 1

    def test_a_settings_failure_does_not_block_the_first_sign_in(self, app_ctx, shuffify_logs):
        with patch(
            "raccoon.services.user_settings_service.UserSettingsService.get_or_create",
            side_effect=RuntimeError("settings unavailable"),
        ):
            result = UserService.sign_in_with_google(identity())

        assert result.is_new is True
        assert User.query.count() == 1
        # The whole line is pinned: it names the workspace by internal id, and neither the email nor the Google subject.
        failure = f"Failed to create default settings for workspace {result.workspace.id}: settings unavailable"
        assert failure in shuffify_logs.messages

    def test_a_later_sign_in_finds_the_person_and_their_first_workspace(self, app_ctx):
        first = UserService.sign_in_with_google(identity())
        first_login = first.workspace.user.last_login_at
        UserService.sign_in_with_google(identity("google-sub-2"))

        again = UserService.sign_in_with_google(identity())

        assert again.is_new is False
        assert again.workspace.id == first.workspace.id
        assert again.previous_login_at == first_login
        assert again.workspace.user.login_count == 2
        assert (User.query.count(), Workspace.query.count()) == (2, 2)

    def test_identity_keys_on_the_google_subject_never_on_the_email(self, app_ctx):
        UserService.sign_in_with_google(identity("google-sub-1", email="shared@example.com"))

        other = UserService.sign_in_with_google(identity("google-sub-2", email="shared@example.com"))

        assert other.is_new is True
        assert User.query.count() == 2

    def test_an_unverified_email_is_stored_as_unverified(self, app_ctx):
        UserService.sign_in_with_google(identity(email="unverified@example.com", email_verified=False))

        person = User.query.one()
        assert (person.email, person.email_verified) == ("unverified@example.com", False)

    def test_signing_in_again_writes_what_the_token_carries_and_keeps_the_rest(self, app_ctx):
        UserService.sign_in_with_google(identity())

        UserService.sign_in_with_google(identity(name=None, picture=None, email=None, email_verified=False))
        person = User.query.one()
        assert (person.display_name, person.profile_image_url) == ("Person", "https://example.com/person.png")
        assert (person.email, person.email_verified) == ("person@example.com", True)

        UserService.sign_in_with_google(identity(name="Renamed", email="new@example.com", email_verified=False))
        person = User.query.one()
        assert (person.display_name, person.email, person.email_verified) == ("Renamed", "new@example.com", False)

    def test_a_person_without_a_workspace_gets_one(self, app_ctx):
        first = UserService.sign_in_with_google(identity())
        db.session.delete(first.workspace)
        db.session.commit()

        again = UserService.sign_in_with_google(identity())

        assert again.workspace.user_id == User.query.one().id
        assert Workspace.query.count() == 1

    def test_two_invited_first_sign_ins_at_once_leave_one_person(self, db_app):
        """The second loses on the unique Google subject and signs in the person the first created."""
        db_app.config.update(CONFIG_NAME="production", GOOGLE_SIGNUP_SUBJECTS=frozenset({"google-sub-1"}))
        create = UserService._create

        def the_other_tab_commits_first(found, now):
            create(found, now)
            return create(found, now)

        with patch.object(UserService, "_create", staticmethod(the_other_tab_commits_first)):
            result = UserService.sign_in_with_google(identity())

        assert result.is_new is False
        assert (User.query.count(), Workspace.query.count()) == (1, 1)

    def test_a_save_that_fails_is_a_user_service_error(self, app_ctx):
        with patch.object(db.session, "commit", side_effect=RuntimeError("database gone")):
            with pytest.raises(UserServiceError):
                UserService.sign_in_with_google(identity())

    @pytest.mark.integration
    def test_concurrent_allowlisted_sign_ins_share_one_workspace_on_postgres(self, postgres_app, monkeypatch):
        postgres_app.config.update(CONFIG_NAME="production", GOOGLE_SIGNUP_SUBJECTS=frozenset({"google-sub-1"}))
        both_read_no_user = Barrier(2)
        lock_sign_in = account_closure.lock_sign_in

        def lock_after_both_lookups(storage):
            both_read_no_user.wait(timeout=10)
            lock_sign_in(storage)

        def sign_in():
            with postgres_app.app_context():
                result = UserService.sign_in_with_google(
                    identity(), oauth_return=True, started_at=account_closure.utcnow(),
                )
                return result.workspace.id, result.is_new

        monkeypatch.setattr(account_closure, "lock_sign_in", lock_after_both_lookups)
        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(sign_in) for _ in range(2)]
            results = [attempt.result(timeout=15) for attempt in attempts]
        with postgres_app.app_context():
            workspace_id = Workspace.query.one().id
            assert User.query.one().login_count == 2
        assert sorted(results) == [(workspace_id, False), (workspace_id, True)]

    def test_login_history_is_not_written_by_the_service(self, app_ctx):
        """The route records the login, best effort, once the sign-in is saved."""
        UserService.sign_in_with_google(identity())
        assert LoginHistory.query.count() == 0


def connect(workspace, account, refresh_token, *, app=None):
    """Connect as the callback does, for the workspace's connection as it is now."""
    connection = workspace.spotify_connection
    UserService.connect_spotify(
        workspace,
        account,
        refresh_token,
        client_id=app or (connection.client_id if connection is not None else APP),
        expected_version=connection_version(connection),
    )
    return workspace.spotify_connection


def connect_fields(connection):
    """What a refused connect leaves as it was."""
    if connection is None:
        return None
    return (
        connection.spotify_id,
        connection.status,
        connection.encrypted_refresh_token,
        connection.credential_generation,
    )


class TestConnectSpotify:
    @pytest.fixture
    def workspace(self, app_ctx):
        """A first sign-in's workspace, before any verified connect."""
        return UserService.sign_in_with_google(identity()).workspace

    def test_a_first_connect_claims_the_app_with_its_verified_account_and_token(self, workspace):
        connection = connect(workspace, profile(country="GB", product="premium"), "refresh-1")

        assert (connection.workspace_id, connection.client_id) == (workspace.id, APP)
        assert (connection.spotify_id, connection.spotify_display_name) == ("spotify-1", "Spotify Name")
        assert (connection.country, connection.spotify_product, connection.spotify_uri) == (
            "GB", "premium", "spotify:user:spotify-1",
        )
        assert (connection.status, connection.broken_reason, connection.credential_generation) == ("ok", None, 1)
        assert TokenService.decrypt_token(connection.encrypted_refresh_token) == "refresh-1"

    def test_connecting_again_updates_the_account_and_raises_the_generation(self, workspace):
        connect(workspace, profile(country="GB", product="premium"), "refresh-1")

        connection = connect(workspace, profile(display_name="New Name"), None)

        assert connection.spotify_display_name == "New Name"
        # The profile may omit country and product; a connect without a token keeps the stored one.
        assert (connection.country, connection.spotify_product) == ("GB", "premium")
        assert TokenService.decrypt_token(connection.encrypted_refresh_token) == "refresh-1"
        assert connection.credential_generation == 2

    def test_a_broken_connection_is_ok_again_once_connected(self, workspace):
        connection = connect(workspace, profile(), "refresh-1")
        connection.status, connection.broken_reason = "broken", "access_revoked"
        connection.status_changed_at = datetime(2030, 1, 1, tzinfo=timezone.utc)
        db.session.commit()

        connection = connect(workspace, profile(), "refresh-2")

        assert (connection.status, connection.broken_reason) == ("ok", None)
        assert connection.status_changed_at != datetime(2030, 1, 1, tzinfo=timezone.utc)

    @pytest.mark.parametrize("version", [("f" * 32, 1), (APP, 0), (None, None)])
    def test_a_connect_its_connection_has_moved_on_from_is_refused_and_nothing_changes(self, workspace, version):
        before = connect_fields(connect(workspace, profile(), "first-refresh"))
        with pytest.raises(SpotifyConnectionChanged):
            UserService.connect_spotify(workspace, profile(), "refresh-1", client_id=APP, expected_version=version)
        db.session.expire_all()
        assert connect_fields(SpotifyConnection.query.one()) == before

    def test_an_account_another_workspace_holds_is_refused_and_nothing_changes(self, workspace):
        make_workspace("spotify-1", "Someone else")
        db.session.commit()
        before = connect_fields(workspace.spotify_connection)

        with pytest.raises(SpotifyAccountInUse):
            connect(workspace, profile(), "refresh-1")

        db.session.expire_all()
        assert connect_fields(db.session.get(Workspace, workspace.id).spotify_connection) == before

    def test_a_second_account_for_a_workspace_that_has_one_is_refused(self, workspace):
        connect(workspace, profile("spotify-1"), "refresh-1")

        with pytest.raises(WrongSpotifyAccount):
            connect(workspace, profile("spotify-2"), "refresh-2")

        connection = SpotifyConnection.query.one()
        assert (connection.spotify_id, connection.credential_generation) == ("spotify-1", 1)
        assert TokenService.decrypt_token(connection.encrypted_refresh_token) == "refresh-1"

    def test_a_profile_without_an_id_is_refused(self, workspace):
        with pytest.raises(UserServiceError):
            connect(workspace, {"display_name": "No id"}, "refresh-1")
        assert SpotifyConnection.query.count() == 0

    def test_a_first_connect_with_no_refresh_token_leaves_the_app_unclaimed(self, workspace):
        with pytest.raises(UserServiceError):
            connect(workspace, profile(), None)

        assert SpotifyConnection.query.count() == 0


def account_check_once_too_late(monkeypatch, *, recheck=True):
    """The first check that no other workspace holds the account finds nothing, as when another
    workspace's connect commits between the check and the write; the check after the refused write is
    the real one unless ``recheck`` is False. The checks made."""
    real, checks = user_service._refuse_account_held_elsewhere, []

    def check(workspace, spotify_id):
        checks.append(spotify_id)
        if recheck and len(checks) > 1:
            real(workspace, spotify_id)

    monkeypatch.setattr(user_service, "_refuse_account_held_elsewhere", check)
    return checks


@pytest.mark.parametrize(
    "recheck, refusal",
    [(True, SpotifyAccountInUse), (False, IntegrityError)],
    ids=["held-elsewhere", "unexplained"],
)
def test_a_connect_that_loses_the_race_for_an_account_is_refused_and_changes_nothing(
    backend_app, monkeypatch, recheck, refusal
):
    with backend_app.app_context():
        make_workspace("spotify-1", "Someone else")
        workspace = make_workspace(None, "Alice")
        db.session.commit()
        before = connect_fields(workspace.spotify_connection)
        checks = account_check_once_too_late(monkeypatch, recheck=recheck)

        with pytest.raises(refusal):
            connect(workspace, profile("spotify-1"), "refresh-1", app=APP)

        assert checks == ["spotify-1", "spotify-1"]
        db.session.expire_all()
        assert connect_fields(db.session.get(Workspace, workspace.id).spotify_connection) == before


@pytest.fixture
def postgres_sql(app_ctx):
    """Every ORM statement the session executes, as PostgreSQL SQL. The suite runs on SQLite, which
    drops row locks, so a lock is read from what the service would send to PostgreSQL."""
    statements = []

    def capture(state):
        statements.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(db.session, "do_orm_execute", capture)
    yield statements
    event.remove(db.session, "do_orm_execute", capture)


def test_an_existing_connect_locks_the_connection_as_a_refresh_does(postgres_sql):
    workspace = UserService.sign_in_with_google(identity()).workspace
    connect(workspace, profile(), "refresh-1")
    postgres_sql.clear()

    connect(workspace, profile(), "refresh-2")
    locks = [sql for sql in postgres_sql if " FOR " in sql]
    assert len(locks) == 1 and "FROM spotify_connections" in locks[0], postgres_sql
    assert locks[0].endswith("FOR NO KEY UPDATE"), locks[0]


@pytest.mark.parametrize("existing", [False, True])
def test_the_database_refuses_two_verified_claims_for_one_app(backend_app, monkeypatch, existing):
    with backend_app.app_context():
        make_workspace("someone-else", client_id=APP)
        workspace = UserService.sign_in_with_google(identity()).workspace
        if existing:
            connect(workspace, profile(), "first-refresh", app="f" * 32)
        before = connect_fields(workspace.spotify_connection)
        original = user_service._refuse_app_held_elsewhere
        checks = []

        def check_after_write(workspace, client_id):
            checks.append(client_id)
            if len(checks) > 1:
                original(workspace, client_id)

        monkeypatch.setattr(user_service, "_refuse_app_held_elsewhere", check_after_write)
        with pytest.raises(SpotifyAppInUse):
            connect(workspace, profile(), "refresh", app=APP)
        assert checks == [APP, APP]
        db.session.expire_all()
        assert connect_fields(workspace.spotify_connection) == before


@pytest.mark.integration
@pytest.mark.parametrize("same_workspace", [False, True], ids=["competing-workspaces", "same-workspace"])
def test_concurrent_first_connects_leave_one_verified_claim(postgres_app, same_workspace):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    with postgres_app.app_context():
        first = UserService.sign_in_with_google(identity("first")).workspace.id
        second = first if same_workspace else UserService.sign_in_with_google(identity("second")).workspace.id
    ready = Barrier(2)

    def finish(workspace_id, account):
        with postgres_app.app_context():
            workspace = db.session.get(Workspace, workspace_id)
            observed = connection_version(workspace.spotify_connection)
            ready.wait(timeout=10)
            try:
                UserService.connect_spotify(workspace, profile(account), "test-refresh",
                                            client_id=APP, expected_version=observed)
            except (SpotifyAppInUse, SpotifyConnectionChanged) as refusal:
                return type(refusal)
            return "connected"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(finish, [first, second], ["alice", "bob"]))
    assert outcomes.count("connected") == 1
    assert (SpotifyConnectionChanged if same_workspace else SpotifyAppInUse) in outcomes
    with postgres_app.app_context():
        claim = SpotifyConnection.query.one()
        assert (claim.client_id, claim.status, claim.credential_generation) == (APP, "ok", 1)


def test_file_sqlite_competing_replacements_cannot_both_spend_one_generation(threaded_app):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    workspace = make_workspace("owner", client_id=APP)
    db.session.commit()
    workspace_id = workspace.id
    observed = connection_version(workspace.spotify_connection)
    contenders = []
    ready = Barrier(2)

    def begin_at_once(conn, cursor, statement, parameters, context, executemany):
        if statement == "BEGIN IMMEDIATE":
            contenders.append(conn)
            ready.wait(timeout=10)

    def replace_app(target):
        with threaded_app.app_context():
            workspace = db.session.get(Workspace, workspace_id)
            try:
                UserService.connect_spotify(workspace, profile("owner"), "grant-" + target,
                                            client_id=target, expected_version=observed)
                return target
            except SpotifyConnectionChanged:
                return None

    engine = db.engine
    event.listen(engine, "before_cursor_execute", begin_at_once)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(replace_app, ["a" * 32, "b" * 32]))
    finally:
        event.remove(engine, "before_cursor_execute", begin_at_once)

    assert len(contenders) == 2 and contenders[0] is not contenders[1]
    winner, = [target for target in outcomes if target is not None]
    db.session.expire_all()
    claim = workspace.spotify_connection
    assert (claim.client_id, claim.credential_generation) == (winner, observed[1] + 1)
    assert TokenService.decrypt_token(claim.encrypted_refresh_token) == "grant-" + winner
