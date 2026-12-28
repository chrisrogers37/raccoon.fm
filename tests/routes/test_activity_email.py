"""Owner Activity mail choices, account boundaries and prospective consent."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from raccoon.models.activity_email import ActivityEmailPreference as Preference
from raccoon.models.activity_email import ActivityEmailRecipient as Recipient
from raccoon.models.db import AccountClosure, BlockingIncidentAlert, WorkspaceSettings, db
from raccoon.services import account_closure as closure
from raccoon.services import activity_email as consent
from raccoon.services.user_service import UserService
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_account_closure import controls as controls
from tests.services.test_user_service import identity
from tests.workspaces import make_workspace, session_values, workspace_of

PATH = "/api/activity/email"
PARTIAL = "routine_partial"


def choose(client, ws_id, action, **fields):
    return client.post(PATH, json={"workspace_id": ws_id, "action": action, **fields})


def token_in(message):
    link = next(line for line in message.body.splitlines() if line.startswith("https://"))
    return link.removeprefix("https://raccoon.fm/settings#verify-activity-email=")


def issue(client, ws_id, sink, address):
    previous = len(sink)
    response = choose(client, ws_id, "replace", address=address)
    assert response.status_code == 200
    assert response.json["pending"] == address
    assert len(sink) == previous
    with client.application.app_context():
        assert consent.drain_verification_emails()["sent"] == 1
    assert sink[-1].recipient == address
    assert "sign in, open Settings, and paste this code under Activity email" in sink[-1].body
    return token_in(sink[-1])


@pytest.fixture
def sink(db_app, monkeypatch):
    messages = []
    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", messages.append)
    return messages


def test_a_saved_email_choice_that_nothing_records_is_no_longer_listed(auth_client, db_app):
    workspace_id = workspace_of("user123").id
    before = {kind["value"] for kind in auth_client.get(PATH).json["types"]}
    assert "snapshot_restore" in before and "snapshot_create" not in before
    for enabled in (True, False, True):  # a page loaded earlier can still switch it
        reply = choose(auth_client, workspace_id, "preference", type="snapshot_create", enabled=enabled)
        assert reply.status_code == 200
        assert {kind["value"] for kind in reply.json["types"]} == before
        assert not any(kind["enabled"] for kind in reply.json["types"])


def test_legacy_preference_and_other_types_do_not_enroll(auth_client, db_app):
    workspace = workspace_of("user123")
    workspace_id, subject = workspace.id, workspace.user.google_sub
    db.session.get(WorkspaceSettings, workspace_id).notifications_enabled = True
    db.session.commit()
    response = auth_client.get(PATH)
    assert response.cache_control.no_store
    assert not response.json["available"]
    assert response.json["types"] and not any(t["enabled"] for t in response.json["types"])
    assert response.json["types"][0] == {
        "value": "routine_problem", "label": "Only when something goes wrong", "enabled": False,
    }
    assert choose(auth_client, workspace_id, "replace", address="outside@example.test").status_code == 503
    assert choose(auth_client, workspace_id, "preference", type=PARTIAL, enabled=True).status_code == 200
    assert choose(auth_client, workspace_id, "preference", type=["wrong"], enabled=True).status_code == 400
    now = closure.utcnow()
    assert consent.eligible_recipient(db.session, workspace_id, PARTIAL, now) is None
    UserService.sign_in_with_google(identity(subject, email="owner@gmail.com"))
    assert auth_client.get(PATH).json["recipient"] == "owner@gmail.com"
    assert consent.eligible_recipient(db.session, workspace_id, PARTIAL, now) is None
    current = closure.utcnow()
    snap = consent.eligible_recipient(db.session, workspace_id, PARTIAL, current)
    assert snap.address == "owner@gmail.com"
    assert consent.eligible_recipient(db.session, workspace_id, "shuffle", current) is None
    assert choose(auth_client, workspace_id, "preference", type=PARTIAL, enabled=False).status_code == 200
    assert choose(auth_client, workspace_id, "preference", type=PARTIAL, enabled=True).status_code == 200
    assert consent.eligible_recipient(db.session, workspace_id, PARTIAL, current) is None
    new = consent.eligible_recipient(db.session, workspace_id, PARTIAL, closure.utcnow())
    assert new.preference_version == snap.preference_version + 2


def test_current_sign_in_claim_fences_address_and_verification_cycles(auth_client):
    ws = workspace_of("user123")

    def sign(address, verified, domain=None):
        UserService.sign_in_with_google(identity(ws.user.google_sub, email=address, email_verified=verified,
                                                hosted_domain=domain))

    sign("owner@example.test", True, "example.test")
    assert choose(auth_client, ws.id, "preference", type=PARTIAL, enabled=True).status_code == 200
    first_event = closure.utcnow()
    original = consent.eligible_recipient(db.session, ws.id, PARTIAL, first_event)
    assert original.address == "owner@example.test"
    for address, verified in [("owner@example.test", True), (None, False), ("new@example.test", False)]:
        sign(address, verified)
        assert auth_client.get(PATH).json["recipient"] is None
        assert consent.eligible_recipient(db.session, ws.id, PARTIAL, closure.utcnow()) is None
    sign("owner@example.test", True, "example.test")
    new = consent.eligible_recipient(db.session, ws.id, PARTIAL, closure.utcnow())
    assert new.recipient_version > original.recipient_version
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, first_event) is None


def test_recipient_replacement_pauses_and_cannot_cross_owner_or_replay(auth_client, db_app, sink, raccoon_logs):
    ws = workspace_of("user123")
    other = make_workspace("second-owner")
    db.session.commit()
    UserService.sign_in_with_google(identity(ws.user.google_sub, email="signed-in@gmail.com"))
    choose(auth_client, ws.id, "preference", type=PARTIAL, enabled=True)
    first = issue(auth_client, ws.id, sink, "first@example.test")
    token = issue(auth_client, ws.id, sink, "second@example.test")
    event_while_paused = closure.utcnow()
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, event_while_paused) is None
    assert choose(auth_client, ws.id, "confirm", token=first).status_code == 400
    with db_app.test_client() as foreign:
        with foreign.session_transaction() as session:
            session.update(session_values(other))
        assert foreign.get(PATH).json["pending"] is None
        assert choose(foreign, ws.id, "confirm", token=token).status_code == 409
        assert choose(foreign, other.id, "confirm", token=token).status_code == 400
    row = db.session.get(Recipient, ws.id)
    assert token not in repr(row) and row.challenge_digest != token
    # Read-only link previews (and query parameters supplied to GET) cannot confirm.
    assert auth_client.get(PATH, query_string={"action": "confirm"}).json["pending"] == "second@example.test"
    assert choose(auth_client, ws.id, "confirm", token=token).json["recipient"] == "second@example.test"
    assert row.pending is row.challenge_digest is row.expires_at is None
    assert choose(auth_client, ws.id, "confirm", token=token).status_code == 400
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, event_while_paused) is None
    active = closure.utcnow()
    snap = consent.eligible_recipient(db.session, ws.id, PARTIAL, active)
    assert snap.address == "second@example.test"
    cancelled = issue(auth_client, ws.id, sink, "third@example.test")
    assert choose(auth_client, ws.id, "cancel").json["recipient"] == snap.address
    assert choose(auth_client, ws.id, "confirm", token=cancelled).status_code == 400
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, active) is None
    assert choose(auth_client, ws.id, "use_sign_in").json["recipient"] == "signed-in@gmail.com"
    assert all(s not in raccoon_logs.text for s in (first, token, cancelled, "second@example.test"))
    assert token not in repr(sink[1]) and snap.address not in repr(sink[1]) and snap.address not in repr(snap)


def test_challenge_is_bounded_and_expiry_does_not_resume_mail(auth_client, sink, monkeypatch):
    ws = workspace_of("user123")
    now = closure.utcnow()
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    for _ in range(consent.MAX_ISSUANCE):
        token = issue(auth_client, ws.id, sink, "recipient@example.test")
    assert len(sink) == consent.MAX_ISSUANCE
    assert choose(auth_client, ws.id, "replace", address="another@example.test").status_code == 429
    now += consent.CHALLENGE_TTL
    assert choose(auth_client, ws.id, "confirm", token=token).status_code == 400
    assert auth_client.get(PATH).json["pending"] == "recipient@example.test"
    choose(auth_client, ws.id, "cancel")
    assert choose(auth_client, ws.id, "replace", address="another@example.test").status_code == 429
    now += consent.ISSUANCE_WINDOW
    assert issue(auth_client, ws.id, sink, "another@example.test") != token


def test_uncertain_verification_preserves_pause(auth_client, db_app, sink, monkeypatch, raccoon_logs):
    ws = workspace_of("user123")

    def uncertain(message):
        sink.append(message)
        raise TimeoutError(message.recipient)

    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", uncertain)
    assert choose(auth_client, ws.id, "replace", address="pending@example.test").status_code == 200
    assert sink == []
    assert consent.drain_verification_emails()["unknown"] == 1
    assert consent.drain_verification_emails() == {"sent": 0, "unknown": 0, "canceled": 0}
    assert auth_client.get(PATH).json["pending"] == "pending@example.test"
    assert choose(auth_client, ws.id, "cancel").json["pending"] is None
    assert len(sink) == 1 and "pending@example.test" not in raccoon_logs.text
    assert [record.getMessage() for record in raccoon_logs.records if "not confirmed" in record.getMessage()] == [
        "Verification email was not confirmed as sent (TimeoutError, provider status unknown)"]
    assert list(db.session.scalars(select(BlockingIncidentAlert.incident_code))) == ["email_unavailable"]


def test_csrf_and_signed_out_owners_cannot_change_settings(auth_client, db_app, sink, monkeypatch):
    ws = workspace_of("user123")
    assert db_app.test_client().get(PATH).status_code == 401
    before = issue(auth_client, ws.id, sink, "pending@example.test")
    monkeypatch.setitem(db_app.config, "WTF_CSRF_ENABLED", True)
    assert choose(auth_client, ws.id, "confirm", token=before).status_code == 400
    assert auth_client.get(PATH).json["pending"] == "pending@example.test"
    csrf = auth_client.get("/api/session").json["csrf_token"]
    response = auth_client.post(PATH, json={"workspace_id": ws.id, "action": "confirm", "token": before},
                                headers={"X-CSRFToken": csrf})
    assert response.json["recipient"] == "pending@example.test"


@pytest.mark.parametrize("restore_first", [False, True])
def test_closure_fences_then_erases_only_its_enrollment(auth_client, sink, controls, monkeypatch, restore_first):
    ws = workspace_of("user123")
    ws_id, user_id = ws.id, ws.user_id
    other = make_workspace("other")
    other_id = other.id
    now = closure.utcnow()
    monkeypatch.setattr(closure, "utcnow", lambda: now)
    consent.set_preference(db.session, other_id, PARTIAL, True, now)
    choose(auth_client, ws_id, "preference", type=PARTIAL, enabled=True)
    token = issue(auth_client, ws_id, sink, "confirmed@example.test")
    choose(auth_client, ws_id, "confirm", token=token)
    old = consent.eligible_recipient(db.session, ws_id, PARTIAL, now + timedelta(seconds=1))
    pending = issue(auth_client, ws_id, sink, "pending@example.test")
    now += timedelta(seconds=2)
    assert auth_client.post("/api/account/close").status_code == 200
    row = db.session.get(Recipient, ws_id)
    assert row.version > old.recipient_version and row.alternate is row.pending is row.challenge_digest is None
    assert choose(auth_client, ws_id, "confirm", token=pending).status_code == 401
    assert consent.eligible_recipient(db.session, ws_id, PARTIAL, now) is None
    assert closure.maintain_page(db.session, limit=1)["settled"] == 1
    if restore_first:
        assert auth_client.post("/api/account/restore").status_code == 200
        assert not any(t["enabled"] for t in auth_client.get(PATH).json["types"])
        assert choose(auth_client, ws_id, "confirm", token=pending).status_code == 400
        assert consent.eligible_recipient(db.session, ws_id, PARTIAL, now) is None
    else:
        now = db.session.get(AccountClosure, user_id).purge_at
        assert closure.maintain_page(db.session, limit=1)["purged"] == 1
        assert db.session.get(Recipient, ws_id) is None
        assert db.session.get(Preference, (ws_id, PARTIAL)) is None
    assert db.session.get(Preference, (other_id, PARTIAL)).enabled


@pytest.mark.integration
def test_concurrent_confirmation_consumes_one_challenge(postgres_app, monkeypatch):
    from tests.services.operations.test_repository import race

    sink = []
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", sink.append)
    with postgres_app.app_context():
        ws = make_workspace()
        ws_id, identity_values = ws.id, session_values(ws)
        db.session.commit()

    def signed_client():
        client = postgres_app.test_client()
        with client.session_transaction() as sess:
            sess.update(identity_values)
        return client

    assert choose(signed_client(), ws_id, "replace", address="confirmed@example.test").status_code == 200

    def drain(_):
        with postgres_app.app_context():
            return consent.drain_verification_emails()["sent"]

    assert sorted(race(drain)) == [0, 1]
    token = token_in(sink[0])
    results = race(lambda _: choose(signed_client(), ws_id, "confirm", token=token).status_code)
    assert sorted(results) == [200, 400]
    assert len(sink) == 1


@pytest.mark.parametrize(("paused_address", "verified"), [
    (None, False), ("unverified@example.test", False), ("other-verified@gmail.com", True),
])
def test_restore_requires_current_verification_after_a_paused_sign_in(auth_client, controls, paused_address, verified):
    ws = workspace_of("user123")
    subject = ws.user.google_sub
    UserService.sign_in_with_google(identity(subject, email="before-close@gmail.com"))
    assert auth_client.get(PATH).json["recipient"] == "before-close@gmail.com"
    assert choose(auth_client, ws.id, "preference", type=PARTIAL, enabled=True).status_code == 200

    assert auth_client.post("/api/account/close").status_code == 200
    assert ws.user.activity_email_claim_current is False
    assert closure.maintain_page(db.session, limit=1)["settled"] == 1
    # Previously closed accounts can still have the pre-closure claim saved.
    ws.user.activity_email_claim_current = True
    db.session.commit()
    paused = UserService.sign_in_with_google(identity(subject, email=paused_address, email_verified=verified))
    assert paused.paused
    assert auth_client.post("/api/account/restore").status_code == 200
    assert auth_client.get(PATH).json["recipient"] is None
    assert choose(auth_client, ws.id, "preference", type=PARTIAL, enabled=True).status_code == 200
    before_verification = closure.utcnow()
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, before_verification) is None
    # An active sign-in proves the current mailbox and fences events from before this verification.
    UserService.sign_in_with_google(identity(subject, email="current@gmail.com"))
    assert auth_client.get(PATH).json["recipient"] == "current@gmail.com"
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, before_verification) is None
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, closure.utcnow()).address == "current@gmail.com"


def test_api_without_transport_queues_and_worker_delivers_only_latest_request(auth_client, db_app, monkeypatch):
    ws = workspace_of("user123")
    monkeypatch.setitem(db_app.config, "CONFIG_NAME", "production")
    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT_BACKEND", "resend")
    assert auth_client.get(PATH).json["available"]
    for address in ("first@example.test", "second@example.test"):
        assert choose(auth_client, ws.id, "replace", address=address).json["pending"] == address
    assert choose(auth_client, ws.id, "confirm", token="x" * 43).status_code == 400
    assert db.session.get(Recipient, ws.id).challenge_digest is None
    assert consent.drain_verification_emails()["sent"] == 0

    # Only the worker has a configured mail adapter.
    sink = []
    monkeypatch.setitem(db_app.config, "EMAIL_TRANSPORT", sink.append)
    assert consent.drain_verification_emails()["sent"] == 1
    assert [message.recipient for message in sink] == ["second@example.test"]
    assert consent.drain_verification_emails()["sent"] == 0


@pytest.mark.parametrize("action", ["cancel", "replace", "close", "expire"])
def test_worker_rechecks_claim_under_owner_lock_before_contact(auth_client, controls, sink, monkeypatch, action):
    ws_id = workspace_of("user123").id
    assert choose(auth_client, ws_id, "replace", address="before@example.test").status_code == 200
    original = consent._submit_verification

    def change_before_submit(*args):
        if action == "cancel":
            assert choose(auth_client, ws_id, "cancel").status_code == 200
        elif action == "replace":
            assert choose(auth_client, ws_id, "replace", address="next@example.test").status_code == 200
        elif action == "close":
            assert auth_client.post("/api/account/close").status_code == 200
        else:
            expired = closure.utcnow() + consent.CHALLENGE_TTL
            monkeypatch.setattr(closure, "utcnow", lambda: expired)
        return original(*args)

    monkeypatch.setattr(consent, "_submit_verification", change_before_submit)
    assert consent.drain_verification_emails() == {"sent": 0, "unknown": 0, "canceled": 1}
    assert sink == []


@pytest.mark.parametrize("finish", ["confirm", "cancel"])
def test_sign_in_after_challenge_claim_preserves_pending_dispatch(auth_client, sink, monkeypatch, finish):
    ws = workspace_of("user123")
    subject, ws_id = ws.user.google_sub, ws.id
    UserService.sign_in_with_google(identity(subject, email="previous@gmail.com"))
    assert choose(auth_client, ws_id, "preference", type=PARTIAL, enabled=True).status_code == 200
    assert choose(auth_client, ws_id, "replace", address="next@example.test").status_code == 200
    paused_event = closure.utcnow()

    def refresh_during_submission(message):
        db.session.expire_all()
        assert db.session.get(Recipient, ws_id).challenge_digest is not None
        UserService.sign_in_with_google(identity(subject, email="refreshed@gmail.com"))
        assert consent.eligible_recipient(db.session, ws_id, PARTIAL, paused_event) is None
        sink.append(message)

    monkeypatch.setitem(auth_client.application.config, "EMAIL_TRANSPORT", refresh_during_submission)
    assert consent.drain_verification_emails() == {"sent": 1, "unknown": 0, "canceled": 0}
    assert consent.drain_verification_emails() == {"sent": 0, "unknown": 0, "canceled": 0}
    assert [message.recipient for message in sink] == ["next@example.test"]
    token = token_in(sink[0])
    assert choose(auth_client, ws_id, finish, token=token).status_code == 200
    assert consent.eligible_recipient(db.session, ws_id, PARTIAL, paused_event) is None
    expected = "next@example.test" if finish == "confirm" else "refreshed@gmail.com"
    assert consent.eligible_recipient(db.session, ws_id, PARTIAL, closure.utcnow()).address == expected


def test_consumer_google_mailbox_is_eligible_only_after_a_challenge(auth_client, sink):
    ws = workspace_of("user123")
    address = "consumer@example.test"
    UserService.sign_in_with_google(identity(ws.user.google_sub, email=address))
    assert choose(auth_client, ws.id, "preference", type=PARTIAL, enabled=True).json["recipient"] is None
    before = closure.utcnow()
    token = issue(auth_client, ws.id, sink, address)
    assert choose(auth_client, ws.id, "confirm", token=token).json["recipient"] == address
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, before) is None
    assert consent.eligible_recipient(db.session, ws.id, PARTIAL, closure.utcnow()).address == address


def test_expired_pending_confirmations_do_not_starve_other_owners(auth_client, sink):
    now = closure.utcnow()
    for index in range(6):
        old = make_workspace(f"expired-{index}")
        consent.request_replacement(db.session, old.id, "expired@example.test", now - consent.CHALLENGE_TTL)
    db.session.commit()
    ws = workspace_of("user123")
    assert choose(auth_client, ws.id, "replace", address="current@example.test").status_code == 200
    assert consent.drain_verification_emails(limit=1)["sent"] == 1
    assert [message.recipient for message in sink] == ["current@example.test"]


@pytest.mark.integration
def test_worker_maintenance_sends_a_request_queued_by_an_api_without_transport(postgres_app, monkeypatch):
    from threading import Event

    from raccoon.services import account_maintenance

    received = Event()
    messages = []

    def sink(message):
        messages.append(message)
        received.set()

    monkeypatch.setitem(postgres_app.config, "CONFIG_NAME", "production")
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT_BACKEND", "resend")
    monkeypatch.setattr(account_maintenance, "advance", lambda *cursors: cursors)
    client = postgres_app.test_client()
    with postgres_app.app_context():
        workspace = make_workspace()
        workspace_id = workspace.id
        with client.session_transaction() as sess:
            sess.update(session_values(workspace))
        db.session.commit()
    assert choose(client, workspace_id, "replace", address="worker@example.test").status_code == 200
    assert messages == []
    monkeypatch.setitem(postgres_app.config, "EMAIL_TRANSPORT", sink)
    with account_maintenance.account_maintenance(postgres_app):
        assert received.wait(timeout=10)
    assert [m.recipient for m in messages] == ["worker@example.test"]
    token = token_in(messages[0])
    assert choose(client, workspace_id, "confirm", token=token).json["recipient"] == "worker@example.test"
