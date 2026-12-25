"""Local closure deadlines, purge scope and browser lifecycle fencing."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from raccoon.models.db import (
    AccountClosure,
    InvitationEmailOutbox,
    LoginHistory,
    PlaylistPair,
    PlaylistShuffleMethod,
    PlaylistSnapshot,
    Schedule,
    SpotifyConnection,
    SpotifyGrantErasure,
    User,
    WaitlistEntry,
    WaitlistInvitation,
    WaitlistOperatorEmailOutbox,
    Workspace,
    WorkspaceSettings,
    db,
)
from raccoon.services import account_closure as closure
from raccoon.spotify.cache import SpotifyCache
from tests.google_sign_in import unsigned_id_token
from tests.routes.test_core_routes import GOOGLE_CALLBACK, google_callback, session_of
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import session_values


def _google_account(storage, subject="closed-google"):
    workspace = Workspace(user=User(google_sub=subject))
    storage.add(workspace)
    storage.flush()
    return workspace


@pytest.fixture
def controls(monkeypatch):
    """Drive lifecycle boundary tests through a controllable workspace fence."""
    from raccoon.services import workspace_control

    states = {}
    controls = Mock(spec=workspace_control)

    def withdraw(storage, workspace_id, *, cause="owner_disconnected"):
        previous = states.get(workspace_id)
        if previous is None or previous.state != "withdrawn":
            generation = previous.generation + 1 if previous else 1
            states[workspace_id] = SimpleNamespace(
                state="withdrawn", generation=generation, changed_at=closure.utcnow(),
            )
        return states[workspace_id]

    def reopen(storage, workspace_id):
        states[workspace_id] = SimpleNamespace(
            state="disconnected", generation=states[workspace_id].generation + 1, changed_at=closure.utcnow(),
        )

    controls.states = states
    controls.withdraw_workspace.side_effect = withdraw
    controls.reopen_workspace.side_effect = reopen
    controls.read_control.side_effect = lambda storage, ws: states.get(ws, SimpleNamespace(state="active"))
    controls.withdrawal_is_settled.return_value = True

    def candidates(storage, after_id, limit):
        withdrawn = [
            ws for ws, control in states.items()
            if control.state == "withdrawn" and not closure.grant_erasure_complete(storage, ws, control.generation)
        ]
        disconnected = [ws for ws, control in states.items() if control.state == "disconnected"]
        withdrawn.extend(storage.scalars(select(SpotifyConnection.workspace_id).where(
            SpotifyConnection.workspace_id.in_(disconnected), SpotifyConnection.spotify_id.is_not(None),
        )))
        withdrawn.extend(storage.scalars(select(SpotifyGrantErasure.workspace_id).where(
            SpotifyGrantErasure.local_erased_at.is_not(None), SpotifyGrantErasure.erased_at.is_(None),
        )))
        return list(storage.execute(select(Workspace.id, Workspace.user_id).where(
            Workspace.id.in_(withdrawn), Workspace.id > after_id,
        ).order_by(Workspace.id).limit(limit)))

    monkeypatch.setattr(closure, "_controls", lambda: controls)
    monkeypatch.setattr(closure, "_grant_candidates", candidates)
    return controls


def test_account_browser_lifecycle_and_expired_google_return(app, monkeypatch, controls):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    first, stale, returning = (app.test_client() for _ in range(3))
    from tests.google_sign_in import CLIENT_ID
    app.config["GOOGLE_CLIENT_ID"] = CLIENT_ID
    with app.app_context():
        workspace = _google_account(db.session)
        values = session_values(workspace)
        db.session.commit()
    for browser in (first, stale):
        with browser.session_transaction() as sess:
            sess.update(values)
    assert first.get("/api/account/status").json["state"] == "active"
    response = first.post("/api/account/close")
    assert response.status_code == 200
    assert response.json == {
        "success": True, "state": "closing", "paused": True, "connected": False, "broken": False,
        "reconnect_ready": False, "requested_at": now.isoformat(), "settled_at": None, "purge_at": None,
    }
    assert stale.get("/api/account/status").status_code == 401
    assert first.get("/spotify/connect").location == "/"
    assert first.post("/api/account/restore").status_code == 409
    with app.app_context():
        assert closure.maintain_page(db.session)["settled"] == 1

    # A Google return begun after close signs in only to the account endpoints.
    now += timedelta(seconds=1)
    google_callback(returning, state=f"{now.isoformat()}|fresh-google", sub=values["google_sub"])
    assert returning.get("/api/account/status").json["state"] == "closed"
    assert returning.get("/spotify/connect").location == "/"
    assert returning.post("/api/account/restore").json["state"] == "active"
    assert first.get("/api/account/status").status_code == 401
    assert returning.get("/api/account/status").json["connected"] is False
    google_callback(stale, state=f"{(now - timedelta(seconds=2)).isoformat()}|stale", sub=values["google_sub"])
    assert stale.get("/api/account/status").status_code == 401


def test_account_status_keeps_workspace_pause_independent_of_account_closure(app, controls):
    with app.app_context():
        workspace = _google_account(db.session)
        workspace.spotify_connection = SpotifyConnection(
            spotify_id="synthetic-spotify", encrypted_refresh_token="synthetic", status="ok",
        )
        values = session_values(workspace, access_token=None)
        db.session.commit()
    controls.read_control.side_effect = None
    controls.read_control.return_value = SimpleNamespace(state="paused", generation=2)
    browser = app.test_client()
    with browser.session_transaction() as sess:
        sess.update(values)
    assert browser.get("/api/account/status").json == {
        "workspace_id": values["workspace_id"], "user_id": str(values["user_id"]),
        "success": True, "state": "active", "paused": True, "connected": True, "broken": False, "reconnect_ready": True,
        "requested_at": None, "settled_at": None, "purge_at": None,
    }


@pytest.mark.integration
def test_purge_boundary_and_no_stale_google_fallthrough(app, postgres_repository, monkeypatch, controls):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    admission = Mock()
    monkeypatch.setattr(closure, "_erase_admissions", lambda storage, user: admission(user.id))
    with Session(postgres_repository.engine) as storage:
        workspace = _google_account(storage)
        user, owner = workspace.user.id, workspace.id
        storage.add(LoginHistory(user_id=user, ip_address="127.0.0.1", login_type="oauth_initial"))
        storage.add(PlaylistSnapshot(
            workspace_id=owner, playlist_id="playlist", playlist_name="cache", track_uris_json="[]",
        ))
        schedule = Schedule(workspace_id=owner, job_type="shuffle", target_playlist_id="playlist")
        storage.add(schedule)
        unrelated = _google_account(storage, "unrelated-google").user.id
        storage.commit()
        epoch = closure.request_close(storage, user, None).session_epoch
        storage.commit()
        assert storage.get(Schedule, schedule.id).is_enabled is False
        assert closure.maintain_page(storage, limit=1)["settled"] == 1
        assert closure.maintain_page(storage, limit=1)["grants_erased"] == 1
        deadline = storage.get(AccountClosure, user).purge_at
        assert deadline == now + timedelta(days=14)
        now = deadline - timedelta(microseconds=1)
        assert closure.maintain_page(storage)["purged"] == 0
        assert storage.query(LoginHistory).count() == 1
        now = deadline
        with pytest.raises(closure.AccountConflict):
            closure.restore(storage, user, epoch)
        storage.rollback()
        assert closure.maintain_page(storage)["purged"] == 1
        assert closure.maintain_page(storage)["purged"] == 0
        admission.assert_called_once_with(user)
        assert storage.get(User, user) is None
        assert storage.get(User, unrelated) is not None
        assert storage.query(LoginHistory).count() == 0
        assert not closure.google_return_is_current(storage, deadline - timedelta(seconds=1), creating=True)
        assert not closure.google_return_is_current(storage, None, creating=True)


@pytest.mark.integration
def test_google_returns_during_and_after_an_unrelated_account_purge(postgres_app, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: None)
    tokens = {}
    monkeypatch.setattr("raccoon.services.google_oidc.exchange_code", lambda *, code, **kwargs: tokens[code])

    def start_return(subject):
        browser = postgres_app.test_client()
        assert browser.get("/login", query_string={"legal_consent": "yes"}).status_code == 302
        state = session_of(browser)["google_state"]
        code = str(len(tokens))
        tokens[code] = unsigned_id_token(state, sub=subject)
        return browser, {"state": state, "code": code}

    def finish_return(started):
        browser, query = started
        assert browser.get(GOOGLE_CALLBACK, query_string=query).status_code == 302
        return browser.get("/api/session").json

    alice = start_return("alice")
    bob = start_return("bob")
    alice_id = finish_return(alice)["user"]["id"]
    bob_id = finish_return(bob)["user"]["id"]
    assert alice[0].post("/api/account/close").json["state"] == "closing"
    with postgres_app.app_context():
        engine = db.engine
        assert closure.maintain_page(db.session)["settled"] == 1
        deadline = db.session.get(AccountClosure, int(alice_id)).purge_at

    now = deadline - timedelta(seconds=1)
    alice_stale = start_return("alice")
    bob_during = start_return("bob")
    bob_after = start_return("bob")
    bob_expired = start_return("bob")
    now = deadline

    entered_purge, release_purge = Event(), Event()
    erase_admissions = closure._erase_admissions

    def pause_purge(storage, user):
        entered_purge.set()
        assert release_purge.wait(timeout=15)
        erase_admissions(storage, user)

    def maintain():
        with postgres_app.app_context(), Session(engine) as storage:
            return closure.maintain_page(storage)

    monkeypatch.setattr(closure, "_erase_admissions", pause_purge)
    with ThreadPoolExecutor(max_workers=1) as pool:
        purging = pool.submit(maintain)
        try:
            assert entered_purge.wait(timeout=10)
            bob_while_purging = finish_return(bob_during)
        finally:
            release_purge.set()
        assert purging.result(timeout=10)["purged"] == 1

    bob_after_purge = finish_return(bob_after)
    rejected = finish_return(alice_stale)
    assert rejected["signed_in"] is False
    assert rejected["notice"]["code"] == "invalid_state"
    with postgres_app.app_context():
        assert db.session.scalars(select(User.google_sub)).all() == ["bob"]
    assert bob_while_purging["signed_in"] is True
    assert bob_after_purge["signed_in"] is True
    assert bob_while_purging["user"]["id"] == bob_after_purge["user"]["id"] == bob_id

    now += closure.GOOGLE_RETURN_TTL
    expired = finish_return(bob_expired)
    assert expired["signed_in"] is False
    assert expired["notice"]["code"] == "invalid_state"
    assert finish_return(start_return("alice"))["signed_in"] is True


def test_grant_purge_waits_for_withdrawal_and_cache_pages(app, monkeypatch, controls):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    controls.withdrawal_is_settled.return_value = False
    cache = Mock()
    cache.purge_account_page.side_effect = [(315, False), (0, True)]
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    with app.app_context():
        workspace = _google_account(db.session)
        workspace.spotify_connection = SpotifyConnection(spotify_id="synthetic-spotify")
        db.session.commit()
        user, owner = workspace.user_id, workspace.id
        epoch = closure.request_close(db.session, user, None).session_epoch
        db.session.commit()
        controls.withdraw_workspace.assert_called_once_with(db.session, owner, cause="account_closed")
        assert closure.maintain_page(db.session)["pending"] == 1
        cache.purge_account_page.assert_not_called()
        controls.withdrawal_is_settled.return_value = True
        assert closure.maintain_page(db.session)["settled"] == 1
        assert db.session.get(AccountClosure, user).purge_at == now + timedelta(days=14)
        cache.purge_account_page.assert_not_called()
        closure.restore(db.session, user, epoch)
        db.session.commit()
        controls.reopen_workspace.assert_called_once_with(db.session, owner)
        assert not closure.grant_erasure_complete(db.session, owner, 1)
        now += timedelta(minutes=15)
        assert closure.maintain_page(db.session)["grants_pending"] == 1
        assert closure.maintain_page(db.session)["grants_erased"] == 1
        assert cache.purge_account_page.call_args_list == [
            (("synthetic-spotify", 0, 100), {}), (("synthetic-spotify", 315, 100), {}),
        ]
        controls.reopen_workspace.assert_called_once_with(db.session, owner)
        assert db.session.get(Workspace, owner).spotify_connection.spotify_id is None


def test_cache_page_deletes_only_reserved_account_keys():
    from hashlib import sha256

    redis = Mock()
    account = "synthetic-spotify"
    digest = sha256(account.encode()).hexdigest()
    expected = f"shuffify:cache:tracks_account_v2:playlist-hash:{digest}".encode()
    other = f"shuffify:cache:search:{digest}".encode()
    fresh = f"shuffify:cache:grant:fresh:tracks_account_v2:playlist-hash:{digest}".encode()
    redis.scan.return_value = 4, [expected, other, fresh]
    assert SpotifyCache(redis).purge_account_page(account, 3, 1) == (4, False)
    assert redis.delete.call_args_list == [
        ((expected,), {}),
        (("shuffify:cache:user:synthetic-spotify", "shuffify:cache:playlists:synthetic-spotify"), {}),
    ]


def test_cache_page_restarts_when_scan_returns_more_than_count():
    redis = Mock()
    cache = SpotifyCache(redis)
    redis.setex.return_value = True
    account = "synthetic"
    for playlist in ("first", "second"):
        cache.set_playlist(playlist, {}, user_id=account)
    keys = [write.args[0] for write in redis.setex.call_args_list]
    assert [write.args[1] for write in redis.setex.call_args_list] == [60, 60]
    redis.scan.side_effect = [(31, keys), (0, keys[1:])]
    assert cache.purge_account_page(account, limit=1) == (0, False)
    assert cache.purge_account_page(account, limit=1) == (0, True)
    assert [call.args for call in redis.delete.call_args_list[::2]] == [(key,) for key in keys]


def test_standalone_sql_erasure_precedes_reopen_and_preserves_generation(app, controls):
    with app.app_context():
        workspace = _google_account(db.session)
        workspace.spotify_connection = SpotifyConnection(
            spotify_id="scope-a", spotify_display_name="provider profile", credential_generation=6,
        )
        db.session.add(PlaylistSnapshot(
            workspace=workspace, playlist_id="playlist", playlist_name="Spotify history", track_uris_json="[]",
        ))
        other = _google_account(db.session, "unrelated")
        other.spotify_connection = SpotifyConnection(spotify_id="scope-b")
        db.session.commit()
        user, owner, other_id = workspace.user_id, workspace.id, other.id
        controls.withdraw_workspace(db.session, owner)
        assert closure.maintain_page(db.session, limit=1)["grants_pending"] == 1
        controls.reopen_workspace.assert_not_called()
        assert closure.maintain_page(db.session, limit=1)["grants_erased"] == 1
        controls.reopen_workspace.assert_called_once_with(db.session, owner)
        assert closure.grant_erasure_complete(db.session, owner, 1)
        assert db.session.get(User, user).is_active
        assert db.session.get(Workspace, owner).spotify_connection.credential_generation == 6
        assert db.session.get(Workspace, owner).spotify_connection.spotify_id is None
        assert db.session.get(Workspace, other_id).spotify_connection.spotify_id == "scope-b"
        controls.withdraw_workspace(db.session, owner)
        assert not closure.grant_erasure_complete(db.session, owner, 3)
        assert closure.maintain_page(db.session)["grants_erased"] == 1
        assert closure.grant_erasure_complete(db.session, owner, 3)
        assert closure.grant_erasure_complete(db.session, owner, 1)


@pytest.mark.integration
def test_restore_wins_before_deadline_while_purge_waits_on_postgres(
    postgres_repository, monkeypatch, controls,
):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    engine = postgres_repository.engine
    with Session(engine) as storage:
        user = _google_account(storage).user_id
        epoch = closure.request_close(storage, user, None).session_epoch
        storage.commit()
        assert closure.maintain_page(storage)["settled"] == 1
        deadline = storage.get(AccountClosure, user).purge_at
        storage.rollback()
        now = deadline - timedelta(microseconds=1)
        closure.restore(storage, user, epoch)
        now = deadline
        started = Event()

        def maintain():
            with Session(engine) as concurrent:
                started.set()
                return closure.maintain_page(concurrent)

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(maintain)
            try:
                assert started.wait(10)
            finally:
                storage.commit()
            assert future.result(timeout=10)["purged"] == 0
        assert storage.get(User, user).is_active


def test_legacy_disconnected_grant_scrubs_identifiers_before_reopen(app, controls):
    from raccoon.services.scheduler_service import ScheduleError, SchedulerService

    with app.app_context():
        workspace = _google_account(db.session)
        workspace.spotify_connection = SpotifyConnection(spotify_id="old-account", credential_generation=5)
        workspace.settings = WorkspaceSettings(
            theme="dark", default_algorithm_params={"spotify_uri": "old-track"}, extra={"playlist": "old-target"},
        )
        schedule = Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id="old-target",
            target_playlist_name="Private name", source_playlist_ids=["old-source"],
            algorithm_params={"provider_uri": "old-track"},
        )
        unbound = Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id="",
            target_playlist_name="Legacy Spotify name", source_playlist_ids=["legacy-source"],
            algorithm_params={"provider_uri": "legacy-track"}, last_error="legacy-track",
        )
        db.session.add_all([schedule, unbound])
        db.session.add(PlaylistPair(
            workspace_id=workspace.id, production_playlist_id="old-target", archive_playlist_id="old-archive",
        ))
        db.session.add(PlaylistShuffleMethod(
            workspace_id=workspace.id, spotify_playlist_id="old-target", algorithm="BasicShuffle", params={},
        ))
        db.session.commit()
        owner = workspace.id
        controls.states[owner] = SimpleNamespace(state="disconnected", generation=7, changed_at=closure.utcnow())
        assert closure.maintain_page(db.session)["grants_erased"] == 1
        assert closure.grant_erasure_complete(db.session, owner, 8)
        assert schedule.target_playlist_id == ""
        assert schedule.target_playlist_name is None
        assert schedule.source_playlist_ids == []
        assert schedule.algorithm_params == {}
        assert not schedule.is_enabled
        assert unbound.target_playlist_name is None
        assert unbound.source_playlist_ids == []
        assert unbound.algorithm_params == {}
        assert unbound.last_error is None
        assert not unbound.is_enabled
        assert db.session.query(PlaylistPair).count() == db.session.query(PlaylistShuffleMethod).count() == 0
        assert workspace.spotify_connection.spotify_id is None
        assert workspace.spotify_connection.credential_generation == 5
        assert workspace.settings.theme == "dark"
        assert workspace.settings.default_algorithm_params == {}
        assert workspace.settings.extra is None
        with pytest.raises(ScheduleError):
            SchedulerService.update_schedule(schedule.id, owner, is_enabled=True)
        SchedulerService.update_schedule(schedule.id, owner, target_playlist_id="new-target")
        assert schedule.target_playlist_id == "new-target"


def test_overdue_erasure_uses_original_withdrawal_and_reports_retained_field_names(app, controls, monkeypatch):
    from redis.exceptions import ConnectionError

    withdrew = datetime(2026, 1, 1, tzinfo=timezone.utc)
    now = withdrew + timedelta(days=5)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    report = Mock()
    monkeypatch.setattr(closure, "_report_overdue_grants", report)
    cache = Mock()
    cache.purge_account_page.side_effect = ConnectionError("synthetic Redis outage")
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    with app.app_context():
        workspace = _google_account(db.session)
        workspace.spotify_connection = SpotifyConnection(spotify_id="private-spotify-id")
        db.session.commit()
        owner = workspace.id
        controls.states[owner] = SimpleNamespace(state="withdrawn", generation=7, changed_at=withdrew)
        result = closure.maintain_page(db.session)
        cache.purge_account_page.assert_called_once_with("private-spotify-id", 0, 100)
        assert result["grants_overdue"] == result["grants_pending"] == 1
        assert result["retained_identifiers"] == [{
            "workspace_id": owner, "generation": 7, "withdrawn_at": withdrew.isoformat(),
            "overdue": True, "retained_identifiers": ["spotify_id"],
        }]
        assert "private-spotify-id" not in str(result)
        report.assert_called_once_with()


def test_close_preserves_legacy_disconnect_deadline(db_app, monkeypatch):
    from redis.exceptions import ConnectionError

    from raccoon.models.workspace_control import WorkspaceControl

    now = datetime.now(timezone.utc)
    withdrew = now - timedelta(days=5)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    report = Mock()
    monkeypatch.setattr(closure, "_report_overdue_grants", report)
    cache = Mock()
    cache.purge_account_page.side_effect = ConnectionError("synthetic outage")
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    workspace = _google_account(db.session)
    workspace.spotify_connection = SpotifyConnection(spotify_id="synthetic-spotify")
    workspace_id = workspace.id
    db.session.add(WorkspaceControl(workspace_id=workspace_id, state="disconnected", generation=4, changed_at=withdrew))
    db.session.commit()

    closure.request_close(db.session, workspace.user_id, None)
    db.session.commit()
    result = closure.maintain_page(db.session)
    assert result["grants_pending"] == result["grants_overdue"] == 1
    assert result["retained_identifiers"][0]["withdrawn_at"] == withdrew.isoformat()
    report.assert_called_once_with()


def test_identity_deadline_purges_sql_without_cache_receipt(db_app, monkeypatch):
    from redis.exceptions import ConnectionError

    now = datetime.now(timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    report = Mock()
    monkeypatch.setattr(closure, "_report_overdue_grants", report)
    cache = Mock()
    cache.purge_account_page.side_effect = ConnectionError("synthetic outage")
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    workspace = _google_account(db.session)
    workspace_id, user_id = workspace.id, workspace.user_id
    workspace.spotify_connection = SpotifyConnection(spotify_id="synthetic-spotify")
    entry = WaitlistEntry(email="closed@example.test", created_at=now)
    db.session.add(entry)
    db.session.flush()
    invitation = WaitlistInvitation(
        id="synthetic-invite", entry_id=entry.id, expires_at=now, consumed_at=now, consumed_user_id=user_id,
    )
    db.session.add(invitation)
    db.session.flush()
    db.session.add(InvitationEmailOutbox(invitation_id=invitation.id, status="pending", updated_at=now))
    db.session.add(LoginHistory(user_id=user_id, login_type="oauth_initial"))
    db.session.commit()
    epoch = closure.request_close(db.session, user_id, None).session_epoch
    db.session.commit()
    assert closure.maintain_page(db.session)["settled"] == 1
    deadline = db.session.get(AccountClosure, user_id).purge_at
    now = deadline - timedelta(microseconds=1)
    assert closure.maintain_page(db.session)["purged"] == 0
    cache.purge_account_page.assert_called()
    assert db.session.get(User, user_id) is not None
    report.reset_mock()

    now = deadline
    with pytest.raises(closure.AccountConflict):
        closure.restore(db.session, user_id, epoch)
    db.session.rollback()
    erase_admissions = closure._erase_admissions
    during_purge = deadline + timedelta(seconds=1)

    def erase_admissions_after_google_started(storage, user):
        nonlocal now
        now = during_purge + timedelta(seconds=1)
        erase_admissions(storage, user)

    monkeypatch.setattr(closure, "_erase_admissions", erase_admissions_after_google_started)
    result = closure.maintain_page(db.session)
    assert result["purged"] == 1
    assert result["purged_without_grant_receipt"] == 1
    assert db.session.get(User, user_id) is None
    assert db.session.get(Workspace, workspace_id) is None
    for model in (LoginHistory, SpotifyConnection, WaitlistEntry, WaitlistInvitation, InvitationEmailOutbox):
        assert db.session.query(model).count() == 0
    assert not closure.google_return_is_current(db.session, during_purge, creating=True)
    report.assert_called_once_with()


@pytest.mark.integration
def test_independent_maintenance_commits_identity_and_admission_erasure_together(postgres_app, monkeypatch):
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    with postgres_app.app_context(), Session(db.engine) as maintenance:
        account = _google_account(maintenance)
        user_id, workspace_id = account.user_id, account.id
        entry = WaitlistEntry(email="redeemed@example.test", created_at=now)
        maintenance.add(entry)
        maintenance.flush()
        maintenance.add(WaitlistInvitation(
            id="redeemed", entry_id=entry.id, expires_at=now, consumed_at=now, consumed_user_id=user_id,
        ))
        maintenance.flush()
        maintenance.add_all([
            InvitationEmailOutbox(invitation_id="redeemed", status="sent", updated_at=now),
            WaitlistOperatorEmailOutbox(
                id="notice", entry_id=entry.id, recipient=entry.email, status="pending", updated_at=now,
            ),
        ])
        entry_id = entry.id
        closure.request_close(maintenance, user_id, None)
        maintenance.commit()
        assert closure.maintain_page(maintenance)["settled"] == 1
        now = maintenance.get(AccountClosure, user_id).purge_at
        rows = (
            (User, user_id), (Workspace, workspace_id), (WaitlistEntry, entry_id),
            (WaitlistInvitation, "redeemed"), (InvitationEmailOutbox, "redeemed"),
            (WaitlistOperatorEmailOutbox, "notice"),
        )
        erase = closure._erase

        def fail_after_deletes(storage, user, lifecycle):
            erase(storage, user, lifecycle)
            raise RuntimeError("synthetic failure after SQL deletes")

        with monkeypatch.context() as failure:
            failure.setattr(closure, "_erase", fail_after_deletes)
            assert closure.maintain_page(maintenance)["failed"] == 1
        with Session(db.engine) as reader:
            assert all(reader.get(model, key) is not None for model, key in rows)

        assert closure.maintain_page(maintenance)["purged"] == 1
        with Session(db.engine) as reader:
            assert all(reader.get(model, key) is None for model, key in rows)


@pytest.mark.integration
def test_busy_grant_does_not_hold_up_following_erasures(postgres_repository, monkeypatch):
    from raccoon.services.workspace_control import withdraw_workspace

    engine = postgres_repository.engine
    with Session(engine) as storage:
        first = _google_account(storage, "busy")
        second = _google_account(storage, "ready")
        first_id, second_id, first_user = first.id, second.id, first.user_id
        for workspace_id in (first_id, second_id):
            withdraw_workspace(storage, workspace_id)
        storage.commit()

    def short_lock_wait(storage):
        storage.execute(text("SET LOCAL lock_timeout = '50ms'"))

    monkeypatch.setattr(closure, "bound_lock_wait", short_lock_wait)
    with Session(engine) as holder, holder.begin(), Session(engine) as maintenance:
        holder.execute(select(User.id).where(User.id == first_user).with_for_update()).one()
        result = closure.maintain_page(maintenance, limit=2)
        assert result["grants_contended"] == result["grants_erased"] == 1
        assert result["next_grant_after_id"] == second_id
        assert closure.grant_erasure_complete(maintenance, second_id, 1)
        assert not closure.grant_erasure_complete(maintenance, first_id, 1)
    with Session(engine) as maintenance:
        assert closure.maintain_page(maintenance)["grants_erased"] == 1


def test_a_failing_account_does_not_delay_the_closures_after_it(app, monkeypatch, controls, raccoon_logs):
    with app.app_context():
        failing, following = [_google_account(db.session, subject).user_id for subject in ("failing", "following")]
        for user_id in (failing, following):
            closure.request_close(db.session, user_id, None)
        db.session.commit()
        settle = closure._settle

        def settle_unless_failing(storage, lifecycle):
            if lifecycle.user_id == failing:
                raise RuntimeError("synthetic failure naming person@example.test")
            return settle(storage, lifecycle)

        monkeypatch.setattr(closure, "_settle", settle_unless_failing)
        result = closure.maintain_page(db.session, limit=1)
        assert (result["failed"], result["next_after_id"]) == (1, failing)
        assert closure.maintain_page(db.session, after_id=failing, limit=1)["settled"] == 1
        assert db.session.get(AccountClosure, following).settled_at is not None
        assert db.session.get(AccountClosure, failing).settled_at is None
    assert f"failed for account {failing} (RuntimeError)" in raccoon_logs.text
    assert '"incident_code": "server_failure"' in raccoon_logs.text
    assert "person@example.test" not in raccoon_logs.text


def test_a_failing_grant_erasure_does_not_delay_the_workspaces_after_it(app, monkeypatch, controls, raccoon_logs):
    with app.app_context():
        failing, following = [_google_account(db.session, subject).id for subject in ("failing", "following")]
        db.session.commit()
        for workspace_id in (failing, following):
            controls.withdraw_workspace(db.session, workspace_id)
        erase_grant_page = closure._erase_grant_page

        def erase_unless_failing(storage, workspace_id, user_id, limit):
            if workspace_id == failing:
                raise RuntimeError("synthetic failure naming person@example.test")
            return erase_grant_page(storage, workspace_id, user_id, limit)

        monkeypatch.setattr(closure, "_erase_grant_page", erase_unless_failing)
        result = closure.maintain_page(db.session, limit=1)
        assert (result["grants_failed"], result["next_grant_after_id"]) == (1, failing)
        assert closure.maintain_page(db.session, grant_after_id=failing, limit=1)["grants_erased"] == 1
        assert closure.grant_erasure_complete(db.session, following, 1)
        assert not closure.grant_erasure_complete(db.session, failing, 1)
    assert f"failed for workspace {failing} (RuntimeError)" in raccoon_logs.text
    assert "person@example.test" not in raccoon_logs.text


def test_overtaken_settings_request_cannot_write_after_withdrawal(db_app, monkeypatch):
    from raccoon.services.user_settings_service import UserSettingsService
    from raccoon.services.workspace_control import withdraw_workspace
    from tests.workspaces import new_workspace

    workspace = new_workspace("synthetic-account")
    db.session.add(workspace)
    db.session.commit()
    workspace_id = workspace.id
    browser = db_app.test_client()
    with browser.session_transaction() as sess:
        sess.update(session_values(workspace))
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: Mock())
    update_settings = UserSettingsService.update

    def update_after_withdrawal(workspace_id, **kwargs):
        with Session(db.engine) as storage, storage.begin():
            withdraw_workspace(storage, workspace_id)
        return update_settings(workspace_id, **kwargs)

    monkeypatch.setattr(UserSettingsService, "update", update_after_withdrawal)
    response = browser.post("/api/settings", json={"theme": "dark"})
    assert response.status_code == 401
    assert db.session.scalar(select(WorkspaceSettings).where(WorkspaceSettings.workspace_id == workspace_id)) is None


def test_overtaken_routine_pause_cannot_add_history_after_withdrawal(db_app, monkeypatch):
    from raccoon.models.db import ActivityLog
    from raccoon.services import routine_activation_service as routines
    from raccoon.services.workspace_control import withdraw_workspace
    from tests.workspaces import new_workspace

    workspace = new_workspace("synthetic-account")
    schedule = Schedule(workspace=workspace, job_type="shuffle", target_playlist_id="synthetic-playlist")
    db.session.add(schedule)
    db.session.commit()
    workspace_id = workspace.id
    original_revision = routines.schedule_revision
    expected = original_revision(schedule)

    def revision_during_withdrawal(row):
        revision = original_revision(row)
        with Session(db.engine) as storage, storage.begin():
            withdraw_workspace(storage, workspace_id)
        return revision

    monkeypatch.setattr(routines, "schedule_revision", revision_during_withdrawal)
    payload, status = routines.RoutineActivationService.set_state(
        Mock(), workspace, schedule.id, {"desired_enabled": False, "expected_revision": expected},
    )
    assert status == 409
    assert payload["error_code"] == "spotify_not_connected"
    assert db.session.query(ActivityLog).count() == 0


def test_close_reports_unconfirmed_database_failure_without_error_details(db_app, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    workspace = _google_account(db.session)
    db.session.commit()
    browser = db_app.test_client()
    with browser.session_transaction() as sess:
        sess.update(session_values(workspace, access_token=None))

    def fail(*args):
        raise SQLAlchemyError("synthetic private database details")

    monkeypatch.setattr(closure, "request_close", fail)
    response = browser.post("/api/account/close")
    assert response.status_code == 503
    assert "synthetic private" not in response.get_data(as_text=True)
    assert "no-store" in response.headers["Cache-Control"]
    assert browser.get("/api/account/status").json["state"] == "active"


@pytest.mark.integration
def test_maintenance_filters_idle_closures_before_locking(postgres_repository, controls, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    sign_in_lock = Mock(wraps=closure.lock_sign_in)
    monkeypatch.setattr(closure, "lock_sign_in", sign_in_lock)
    monkeypatch.setattr(closure, "_erase_admissions", lambda storage, user: None)

    with Session(postgres_repository.engine) as storage:
        idle = _google_account(storage, "idle").user_id
        due = _google_account(storage, "due").user_id
        for user_id in (idle, due):
            closure.request_close(storage, user_id, None)
        storage.commit()

        assert closure.maintain_page(storage)["settled"] == 2
        sign_in_lock.assert_not_called()
        # The lower-ID idle closure cannot consume the sole page slot.
        due_record = storage.get(AccountClosure, due)
        due_record.purge_at = now
        due_record.requested_at = due_record.settled_at = now - timedelta(days=14)
        storage.commit()
        result = closure.maintain_page(storage, limit=1)
        assert result["purged"] == 1
        assert result["next_after_id"] == due
        assert storage.get(User, idle) is not None
        sign_in_lock.assert_called_once_with(storage)
        sign_in_lock.reset_mock()
        assert closure.maintain_page(storage, limit=1)["next_after_id"] is None
        sign_in_lock.assert_not_called()
