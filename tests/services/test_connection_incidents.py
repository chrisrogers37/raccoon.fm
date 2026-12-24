"""Provider refusals, local repair, and the workspace's own Activity timeline."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import select

from config import HARNESS_FAKE_CLIENT_ID
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import Schedule, SpotifyConnection, db
from raccoon.services import account_closure, activity_feed, connection_incidents, grant_probe
from raccoon.services.auth_service import AuthenticationError
from raccoon.services.scheduler_service import SchedulerService
from raccoon.services.spotify_connection_health import SpotifyConnectionHealth
from raccoon.services.user_service import UserService, connection_version
from raccoon.services.workspace_control import disconnect_workspace, read_control, set_workspace_paused
from raccoon.spotify.exceptions import SpotifyGrantRevoked
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app
from tests.services.test_spotify_connection_health import REFUSALS, connection_of, web_client, workspace_of
from tests.services.test_spotify_connection_health import owner as owner


def roots(workspace_id):
    return db.session.scalars(select(Event).where(
        Event.workspace_id == workspace_id, Event.type == "connection_paused", Event.root_id.is_(None),
    ).order_by(Event.id)).all()


def withdrawal_fact(workspace_id):
    return db.session.scalars(select(Event).where(
        Event.workspace_id == workspace_id, Event.source_kind == "withdrawal_fact",
    )).one()


def new_schedule(owner_id):
    schedule = Schedule(workspace_id=owner_id, job_type="shuffle", target_playlist_id="secret-target",
                        schedule_type="interval", schedule_value="daily", is_enabled=True)
    db.session.add(schedule)
    db.session.commit()
    return schedule


@pytest.mark.parametrize("entry", ["credential", "idle"])
def test_provider_revocation_records_the_pre_withdrawal_fact_and_survives_grant_scrub(owner, fake_spotify, entry):
    alice, bob = owner
    new_schedule(alice)
    old = connection_of(alice)
    old.grant_probe_at = datetime.now(timezone.utc)
    db.session.commit()
    generation = old.credential_generation
    control = old.control_generation
    repeat_hook = SpotifyConnectionHealth.failure_hook(old)
    if entry == "credential":
        fake_spotify.config["FAULTS"].arm(REFUSALS["access_revoked"])
        with pytest.raises(AuthenticationError):
            web_client(workspace_of(alice))
    else:
        with patch.object(grant_probe.CredentialRefresher, "refresh_token", side_effect=SpotifyGrantRevoked("private")):
            assert grant_probe.probe_one()
    repeat_hook(SpotifyGrantRevoked("private"))
    [opening] = roots(alice)
    assert (opening.source_kind, opening.source_id, opening.transition, opening.state) == (
        "connection", f"{control}:{generation}:access_revoked", "opened", "open",
    )
    [source] = db.session.scalars(select(Event).where(Event.workspace_id == alice,
                                                       Event.source_kind == "withdrawal_fact"))
    assert (source.source_id, source.transition) == (f"{control}:{generation}:provider_revoked", "routine_affected")
    assert roots(bob) == []

    def repaired():
        return activity_feed.lookup_entry(db.session, alice, show_spotify=False, entry_id=opening.id)

    assert repaired()["href"] == "/setup/4"
    assert "enable" in repaired()["description"]
    assert activity_feed.lookup_entry(db.session, bob, show_spotify=True, entry_id=opening.id) is None
    user_id = workspace_of(alice).user_id
    account_closure._erase_grant_page(db.session, alice, user_id, 250)
    db.session.commit()
    assert read_control(db.session, alice).state == "disconnected"
    assert "secret-target" not in str(repaired())
    assert all(not schedule.is_enabled and not schedule.target_playlist_id
               for schedule in db.session.scalars(select(Schedule).where(Schedule.workspace_id == alice)))
    connection = connection_of(alice)

    UserService.connect_spotify(workspace_of(alice), {"id": "alice"}, "local-test-refresh-token",
                                client_id=HARNESS_FAKE_CLIENT_ID, expected_version=connection_version(connection),
                                control_generation=read_control(db.session, alice).generation)
    assert repaired()["state"] == "resolved"
    assert repaired()["href"] == "/routines"
    assert "enable" in repaired()["description"]
    repeat_hook(SpotifyGrantRevoked("stale"))
    assert len(roots(alice)) == 1 and roots(alice)[0].state == "resolved"


def test_idle_grant_owner_disconnect_and_closure_have_quiet_distinct_facts(owner):
    alice, bob = owner
    db.session.query(Schedule).filter_by(workspace_id=alice).update({"is_enabled": False})
    db.session.commit()
    SpotifyConnectionHealth.failure_hook(connection_of(alice))(SpotifyGrantRevoked("private"))
    assert roots(alice) == []
    assert withdrawal_fact(alice).transition == "routine_unaffected"
    disconnect_workspace(db.session, bob)
    db.session.commit()
    assert roots(bob) == []
    assert withdrawal_fact(bob).source_id.endswith(":owner_disconnected")


def test_closure_has_no_connection_opening(owner):
    alice, _ = owner
    account_closure.request_close(db.session, workspace_of(alice).user_id, None)
    db.session.commit()
    assert roots(alice) == []
    assert withdrawal_fact(alice).source_id.endswith(":account_closed")


def test_known_refusal_first_affects_an_enabled_routine_and_groups_until_reconnect(owner):
    alice, bob = owner
    connection = connection_of(alice)
    generation = connection.credential_generation
    db.session.query(Schedule).filter_by(workspace_id=alice).update({"is_enabled": False})
    db.session.commit()
    assert SpotifyConnectionHealth.mark_broken(connection, "app_rejected", generation)
    assert roots(alice) == []
    target = db.session.scalar(select(Schedule.id).where(Schedule.workspace_id == alice).limit(1))
    SchedulerService.update_schedule(target, alice, is_enabled=True)
    [root] = roots(alice)
    assert root.source_id.endswith(":app_rejected")
    assert SpotifyConnectionHealth.mark_broken(connection, "user_not_allowed", generation)
    current = activity_feed.lookup_entry(db.session, alice, show_spotify=False, entry_id=root.id)
    assert current["href"] == "/setup/3" and "user list" in current["description"]
    assert len(roots(alice)) == 1 and roots(bob) == []
    partial = Event(workspace_id=alice, source_kind="execution", source_id="91", transition="opened",
                    type="routine_partial", occurred_at=datetime.now(timezone.utc), state="open")
    db.session.add(partial)
    db.session.commit()
    UserService.connect_spotify(workspace_of(alice), {"id": "alice"}, None, client_id=HARNESS_FAKE_CLIENT_ID,
                                expected_version=(HARNESS_FAKE_CLIENT_ID, generation))
    assert not SpotifyConnectionHealth.mark_broken(connection, "user_not_allowed", generation)
    assert roots(alice)[0].state == "resolved" and partial.state == "open"
    assert SpotifyConnectionHealth.mark_broken(connection_of(alice), "app_rejected", generation + 1)
    assert [item.state for item in roots(alice)] == ["resolved", "open"]


def test_owner_pause_does_not_open_but_resuming_a_broken_connection_does(owner):
    alice, _ = owner
    set_workspace_paused(db.session, alice, True)
    db.session.commit()
    connection = connection_of(alice)
    assert SpotifyConnectionHealth.mark_broken(connection, "app_rejected", connection.credential_generation)
    assert roots(alice) == []
    set_workspace_paused(db.session, alice, False)
    db.session.commit()
    assert len(roots(alice)) == 1


@pytest.mark.integration
def test_concurrent_idle_and_active_receipts_record_one_opening_on_postgres(postgres_app):
    ids = add_workspace()
    new_schedule(ids.workspace)
    grant = db.session.get(SpotifyConnection, ids.connection)
    grant.grant_probe_at = datetime.now(timezone.utc)
    db.session.commit()
    claim = grant_probe.claim_due(datetime.now(timezone.utc))
    hook = SpotifyConnectionHealth.failure_hook(grant)
    gate = Barrier(2)

    def report(fn):
        with postgres_app.app_context():
            gate.wait(timeout=10)
            fn()

    with ThreadPoolExecutor(max_workers=2) as pool:
        probe = pool.submit(report, lambda: grant_probe._withdraw_revoked(claim))
        event = pool.submit(report, lambda: hook(SpotifyGrantRevoked("private")))
        probe.result(timeout=10)
        event.result(timeout=10)
    assert len(roots(ids.workspace)) == 1
    assert withdrawal_fact(ids.workspace).transition == "routine_affected"
    assert read_control(db.session, ids.workspace).generation == claim.control_generation + 1


def test_uncommitted_source_and_opening_roll_back_together_then_replay_once(owner, monkeypatch):
    alice, _ = owner
    hook = SpotifyConnectionHealth.failure_hook(connection_of(alice))
    failure = SpotifyGrantRevoked("private")
    insert = connection_incidents.insert_feed_event

    def fail_at_opening(storage, **values):
        if values["transition"] == "opened":
            raise RuntimeError("injected failure before grant mutation")
        return insert(storage, **values)

    with monkeypatch.context() as scope:
        scope.setattr(connection_incidents, "insert_feed_event", fail_at_opening)
        with pytest.raises(RuntimeError, match="injected"):
            hook(failure)
    assert roots(alice) == []
    assert db.session.scalar(select(Event.id).where(Event.workspace_id == alice,
                                                    Event.source_kind == "withdrawal_fact")) is None
    assert connection_of(alice).encrypted_refresh_token and read_control(db.session, alice).state == "active"
    hook(failure)
    hook(failure)
    assert len(roots(alice)) == 1
    assert withdrawal_fact(alice).transition == "routine_affected"
