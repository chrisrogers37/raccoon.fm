import hashlib
import smtplib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from urllib.parse import parse_qs, urlsplit

import pytest
from itsdangerous import URLSafeSerializer
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import (
    InvitationEmailOutbox,
    User,
    WaitlistEntry,
    WaitlistInvitation,
    WaitlistOperatorEmailOutbox,
    Workspace,
    db,
)
from raccoon.routes.waitlist import INVITATION_COOKIE, INVITATION_COOKIE_PATH
from raccoon.services import google_oidc, invitations, waitlist
from raccoon.services.google_oidc import GoogleIdentity
from raccoon.services.user_service import GoogleInvitationRequired, UserService, UserServiceError
from tests.google_sign_in import unsigned_id_token
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.routes.test_spotify_app import postgres_repository as postgres_repository

EMAIL = "person@example.com"
CLAIM = "/api/waitlist/claim"


@pytest.fixture
def waitlist_entry_id(app):
    """Production signup rules, a public origin and one waiting entry."""
    app.config.update(CONFIG_NAME="production", PUBLIC_ORIGIN="http://localhost")
    with app.app_context():
        waitlist.join(EMAIL)
        return db.session.scalar(db.select(WaitlistEntry.id))


def _cli(app, *args):
    return app.test_cli_runner().invoke(args=["waitlist", *args])


def _deliver(app):
    messages = []
    app.config["EMAIL_TRANSPORT"] = messages.append
    result = _cli(app, "dispatch")
    assert result.exit_code == 0, result.output
    assert len(messages) == 1
    url = next(line for line in messages[0].body.splitlines() if line.startswith("http"))
    assert urlsplit(url).path == "/invite"
    return parse_qs(urlsplit(url).fragment)["token"][0]


def _google_signup(app, monkeypatch, token, **claims):
    client = app.test_client()
    if token is not None:
        assert client.post(CLAIM, json={"token": token}).status_code == 200
    response = client.get("/login?legal_consent=1")
    state = parse_qs(urlsplit(response.location).query)["state"][0]
    monkeypatch.setattr(google_oidc, "exchange_code", lambda **_: unsigned_id_token(state, **claims))
    return client.get("/auth/google/callback", query_string={"code": "synthetic", "state": state})


def test_operator_admission_has_no_side_effects_until_opt_in_dispatch(app, waitlist_entry_id):
    entry_id = str(waitlist_entry_id)
    assert _cli(app, "admit", entry_id).exit_code == 0
    assert _cli(app, "admit", entry_id).exit_code == 1
    assert "active/pending" in _cli(app, "review").output
    assert "transport is disabled" in _cli(app, "dispatch").output
    first = _deliver(app)
    assert _cli(app, "resend", entry_id).exit_code == 0
    second = _deliver(app)
    assert first != second
    with app.test_client() as client:
        app.config["WTF_CSRF_ENABLED"] = True
        assert client.post(
            CLAIM, json={"token": second}, headers={"Origin": "https://elsewhere.test"}
        ).status_code == 403
        assert client.post(CLAIM, json={"token": first}).status_code == 400
        assert client.post(CLAIM, json={"token": second + "x"}).status_code == 400
        response = client.post(CLAIM, json={"token": second}, headers={"Origin": "http://localhost"})
        assert response.status_code == 200
        assert response.json == {"accepted": True, "success": True}
        assert response.headers["Cache-Control"] == "no-store"
    with app.app_context():
        assert {row.status for row in db.session.scalars(db.select(InvitationEmailOutbox))} == {"sent"}


def test_invitation_email_explains_both_signup_paths(app, waitlist_entry_id):
    with app.app_context():
        invitation_id = invitations.issue(waitlist_entry_id)
        message = invitations._invitation_email(invitation_id, "https://raccoon.example")
        assert message.recipient == EMAIL
        assert f"one-time link and sign in with Google as {EMAIL}" in message.body
        assert "Gmail or Google Workspace" in message.body
        assert "https://raccoon.example/signin" in message.body
        assert "you can ignore it" in message.body


def test_preexisting_v1_email_link_redeems_at_google_return(app, waitlist_entry_id, monkeypatch):
    with app.app_context():
        invitation_id = invitations.issue(waitlist_entry_id)
        old_signer = URLSafeSerializer(
            app.secret_key, salt="shuffify-waitlist-invitation-v1", signer_kwargs={"digest_method": hashlib.sha256}
        )
        token = old_signer.dumps(invitation_id)
    assert _google_signup(app, monkeypatch, token).location == "/"
    with app.app_context():
        assert db.session.get(WaitlistInvitation, invitation_id).consumed_at is not None


def test_verified_google_signup_consumes_link_and_erasure_follows_consumed_user(
    app, waitlist_entry_id, monkeypatch
):
    assert _cli(app, "admit", str(waitlist_entry_id)).exit_code == 0
    token = _deliver(app)
    assert _google_signup(app, monkeypatch, token, email_verified=False).location == "/signin?error=claim_refused"
    assert _google_signup(app, monkeypatch, token, email="wrong@example.test").location == "/signin?error=claim_refused"
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(User)) == 0
    assert _google_signup(app, monkeypatch, token).location == "/"
    assert app.test_client().post(CLAIM, json={"token": token}).status_code == 400

    with app.app_context():
        person = db.session.scalars(db.select(User)).one()
        workspace = db.session.scalars(db.select(Workspace)).one()
        invitation = db.session.scalars(db.select(WaitlistInvitation)).one()
        assert workspace.user_id == invitation.consumed_user_id == person.id
        assert invitation.consumed_at is not None
        waitlist.join("changed@example.test")
        waitlist.join("keep@example.test")
        invitations.erase_waitlist_data(db.session, person.id, "changed@example.test")
        db.session.commit()
        assert db.session.scalars(db.select(WaitlistEntry.email)).all() == ["keep@example.test"]
        assert db.session.scalars(db.select(WaitlistInvitation)).all() == []
        assert db.session.scalars(db.select(InvitationEmailOutbox)).all() == []


@pytest.mark.parametrize(("email", "claims", "accepted"), [
    ("person@gmail.com", {}, True),
    (EMAIL, {"hd": "example.com"}, True),
    (EMAIL, {}, False),
    (EMAIL, {"hd": "primary-workspace.example"}, True),
    (EMAIL, {"hd": "   "}, False),
    (EMAIL, {"hd": "example.com", "email_verified": False}, False),
])
def test_direct_google_admission(app, waitlist_entry_id, monkeypatch, email, claims, accepted):
    with app.app_context():
        waitlist.join(email)
        entry = db.session.scalar(db.select(WaitlistEntry.id).where(WaitlistEntry.email == email))
        invitations.issue(entry)
    response = _google_signup(app, monkeypatch, None, email=email, **claims)
    assert response.location == ("/" if accepted else "/signin?error=not_admitted")
    with app.app_context():
        invite = db.session.scalars(db.select(WaitlistInvitation)).one()
        assert (invite.consumed_at is not None) == accepted
        assert db.session.scalar(db.select(db.func.count()).select_from(Workspace)) == int(accepted)
    if accepted:
        assert _google_signup(app, monkeypatch, None, email=email, sub="another", **claims).location == (
            "/signin?error=not_admitted"
        )


@pytest.mark.parametrize("state", ["revoked", "expired"])
def test_direct_google_admission_requires_live_invitation(app, waitlist_entry_id, monkeypatch, state):
    with app.app_context():
        invitation = db.session.get(WaitlistInvitation, invitations.issue(waitlist_entry_id))
        if state == "revoked":
            invitation.revoked_at = invitations.now_utc()
        else:
            invitation.expires_at = invitations.now_utc()
        db.session.commit()
    assert _google_signup(app, monkeypatch, None, hd="example.com").location == "/signin?error=not_admitted"


def test_google_email_must_match_without_unicode_folding(app, waitlist_entry_id, monkeypatch):
    with app.app_context():
        waitlist.join("k@example.test")
        entry = db.session.scalar(db.select(WaitlistEntry.id).where(WaitlistEntry.email == "k@example.test"))
        invitations.issue(entry)
    token = _deliver(app)
    _google_signup(app, monkeypatch, token, email="K@example.test")
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(User)) == 0
        assert invitations.probe(token)


def test_claim_finishing_after_logout_does_not_restore_the_old_session(app, waitlist_entry_id, monkeypatch):
    owner = app.test_client()
    login = owner.get("/login?legal_consent=1")
    state = parse_qs(urlsplit(login.location).query)["state"][0]
    with monkeypatch.context() as fixtures:
        fixtures.setitem(app.config, "GOOGLE_SIGNUP_SUBJECTS", {"google-sub-1"})
        fixtures.setattr(google_oidc, "exchange_code", lambda **_: unsigned_id_token(state, email="owner@example.test"))
        owner.get("/auth/google/callback", query_string={"code": "synthetic", "state": state})

    cookie_name = app.config["SESSION_COOKIE_NAME"]
    cookie = owner.get_cookie(cookie_name)
    claiming = app.test_client()
    claiming.set_cookie(cookie_name, cookie.value)
    assert claiming.get("/api/session").json["signed_in"] is True

    with app.app_context():
        token = invitations._signer().dumps(invitations.issue(waitlist_entry_id))

    probe = invitations.probe

    def logout_during_probe(token):
        assert owner.post("/logout").status_code == 302
        return probe(token)

    monkeypatch.setattr(invitations, "probe", logout_during_probe)
    assert claiming.post(CLAIM, json={"token": token}).status_code == 200
    assert claiming.get("/api/session").json["signed_in"] is False


def test_smtp_acceptance_survives_a_quit_error(app, waitlist_entry_id, monkeypatch):
    with app.app_context():
        invitation_id = invitations.issue(waitlist_entry_id)
    app.config.update(
        EMAIL_TRANSPORT_BACKEND="smtp", EMAIL_FROM="sender@example.test", EMAIL_SMTP_HOST="mail.example.test",
    )
    accepted = []

    class FakeSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            raise smtplib.SMTPServerDisconnected("synthetic QUIT failure")

        def send_message(self, message, *, from_addr, to_addrs):
            accepted.append(list(to_addrs))
            return {}

    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *args, **kwargs: FakeSMTP())
    result = _cli(app, "dispatch")
    assert result.exit_code == 0, result.output
    assert "sent=1" in result.output
    assert _cli(app, "dispatch").exit_code == 0
    assert accepted == [[EMAIL]]
    with app.app_context():
        assert db.session.get(InvitationEmailOutbox, invitation_id).status == "sent"


def test_expired_and_ambiguous_delivery_do_not_retry_automatically(app, waitlist_entry_id, monkeypatch):
    with app.app_context():
        invitations.issue(waitlist_entry_id)
    attempted = []

    def uncertain(message):
        attempted.append(message.delivery_id)
        raise TimeoutError("synthetic receipt lost")

    app.config["EMAIL_TRANSPORT"] = uncertain
    assert "uncertain=1" in _cli(app, "dispatch").output
    assert "uncertain=0" in _cli(app, "dispatch").output
    assert len(attempted) == 1
    assert _cli(app, "resend", str(waitlist_entry_id)).exit_code == 0
    token = _deliver(app)
    after_expiry = invitations.now_utc() + timedelta(days=8)
    monkeypatch.setattr(invitations, "now_utc", lambda: after_expiry)
    assert app.test_client().post(CLAIM, json={"token": token}).status_code == 400


def test_delivery_receipt_commit_failure_preserves_claim_and_continues_batch(
    app, waitlist_entry_id, monkeypatch
):
    with app.app_context():
        waitlist.join("second@example.test")
        entries = db.session.scalars(db.select(WaitlistEntry.id).order_by(WaitlistEntry.id)).all()
    assert _cli(app, "admit", *map(str, entries)).exit_code == 0

    delivered = []
    commit = db.session.commit
    fail_next_commit = False

    def deliver(message):
        nonlocal fail_next_commit
        delivered.append(message)
        fail_next_commit = len(delivered) == 1

    def commit_with_lost_receipt():
        nonlocal fail_next_commit
        if fail_next_commit:
            fail_next_commit = False
            db.session.flush()
            raise SQLAlchemyError("synthetic receipt commit failure")
        commit()

    app.config["EMAIL_TRANSPORT"] = deliver
    monkeypatch.setattr(db.session, "commit", commit_with_lost_receipt)
    result = _cli(app, "dispatch")
    assert result.exit_code == 1
    assert "sent=1" in result.output
    assert "uncertain=1" in result.output
    assert "Review uncertain deliveries" in result.output
    assert len(delivered) == 2

    with app.app_context():
        first, second = [
            db.session.get(InvitationEmailOutbox, message.delivery_id.removeprefix("raccoon-invite-"))
            for message in delivered
        ]
        assert (first.status, second.status) == ("sending", "sent")
    assert "sending" in _cli(app, "review").output
    assert _cli(app, "dispatch").exit_code == 0
    assert len(delivered) == 2


def test_signup_commit_failure_leaves_invitation_unconsumed(app, waitlist_entry_id, monkeypatch):
    assert _cli(app, "admit", str(waitlist_entry_id)).exit_code == 0
    token = _deliver(app)
    with app.app_context():
        identity = GoogleIdentity("test-sub", EMAIL, True, None, None)

        def fail_commit():
            raise RuntimeError("synthetic commit failure")

        with monkeypatch.context() as patched:
            patched.setattr(db.session, "commit", fail_commit)
            with pytest.raises(UserServiceError):
                UserService.sign_in_with_google(identity, invitation_token=token)
        assert db.session.scalar(db.select(db.func.count()).select_from(User)) == 0
        assert db.session.scalar(db.select(db.func.count()).select_from(Workspace)) == 0
        assert invitations.probe(token)
        assert UserService.sign_in_with_google(identity, invitation_token=token).is_new


@pytest.mark.integration
def test_postgres_parallel_claims_can_create_only_one_workspace(postgres_app):
    postgres_app.config.update(CONFIG_NAME="production", PUBLIC_ORIGIN="http://localhost")
    with postgres_app.app_context():
        waitlist.join(EMAIL)
        invitations.issue(db.session.scalar(db.select(WaitlistEntry.id)))
    token = _deliver(postgres_app)
    simultaneous = Barrier(2)

    def sign_up(subject, link):
        with postgres_app.app_context():
            simultaneous.wait(timeout=10)
            try:
                identity = GoogleIdentity(subject, EMAIL, True, None, None, "example.com")
                UserService.sign_in_with_google(identity, invitation_token=link)
            except GoogleInvitationRequired:
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(sign_up, "synthetic-first", None)
        second = pool.submit(sign_up, "synthetic-second", token)
        assert sorted([first.result(timeout=15), second.result(timeout=15)]) == [False, True]
    with postgres_app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(User)) == 1
        assert db.session.scalar(db.select(db.func.count()).select_from(Workspace)) == 1


def test_operator_notice_is_durable_and_deduplicated_without_issuing_invitations(app, client):
    app.config.update(WAITLIST_OPERATOR_EMAIL=" Operator@example.test ")
    for email in [EMAIL, EMAIL.upper()]:
        assert client.post("/api/waitlist", json={"email": email}).status_code == 202
    assert "transport is disabled" in _cli(app, "dispatch").output
    with app.app_context():
        entry = db.session.scalars(db.select(WaitlistEntry)).one()
        notice = db.session.scalars(db.select(WaitlistOperatorEmailOutbox)).one()
        assert (notice.entry_id, notice.status, notice.recipient) == (entry.id, "pending", "operator@example.test")
    assert "operator/pending" in _cli(app, "review").output
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append
    assert "sent=1" in _cli(app, "dispatch").output
    assert "sent=0" in _cli(app, "dispatch").output
    assert len(sent) == 1
    assert sent[0].recipient == "operator@example.test"
    assert EMAIL not in sent[0].body

    with app.app_context():
        invitations.erase_waitlist_data(db.session, 999, EMAIL)
        db.session.commit()
        assert db.session.scalars(db.select(WaitlistOperatorEmailOutbox)).all() == []


def test_missing_invitation_origin_surfaces_without_holding_operator_mail(app, client):
    app.config.update(
        WAITLIST_OPERATOR_EMAIL="operator@example.test",
    )
    assert client.post("/api/waitlist", json={"email": EMAIL}).status_code == 202
    with app.app_context():
        invitation_id = invitations.issue(db.session.scalar(db.select(WaitlistEntry.id)))
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append
    result = _cli(app, "dispatch")
    assert result.exit_code == 1
    assert "PUBLIC_ORIGIN" in result.output
    assert [message.recipient for message in sent] == ["operator@example.test"]
    with app.app_context():
        assert db.session.get(InvitationEmailOutbox, invitation_id).status == "pending"
    app.config["PUBLIC_ORIGIN"] = "http://localhost"
    assert "sent=1" in _cli(app, "dispatch").output
    assert [message.recipient for message in sent] == ["operator@example.test", EMAIL]


def _queue_operator_notices(app, count):
    app.config["WAITLIST_OPERATOR_EMAIL"] = "operator@example.test"
    with app.app_context():
        for index in range(count):
            waitlist.join(f"notice-{index}@example.test")
        return db.session.scalars(db.select(WaitlistEntry.id).order_by(WaitlistEntry.id)).all()


def _notice_statuses(app):
    with app.app_context():
        return {row.status for row in db.session.scalars(db.select(WaitlistOperatorEmailOutbox))}


def test_each_dispatch_sends_one_digest_of_up_to_limit_new_entries(app):
    entries = _queue_operator_notices(app, 3)
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append
    assert "sent=1" in _cli(app, "dispatch", "--limit", "2").output
    assert "sent=1" in _cli(app, "dispatch", "--limit", "2").output
    assert "sent=0" in _cli(app, "dispatch").output
    assert [message.recipient for message in sent] == ["operator@example.test"] * 2
    assert "ready for review: 2." in sent[0].body and f"--after {entries[0] - 1} " in sent[0].body
    assert "ready for review: 1." in sent[1].body and f"--after {entries[2] - 1} " in sent[1].body
    assert sent[0].delivery_id != sent[1].delivery_id
    assert not any("notice-" in message.body for message in sent)
    assert _notice_statuses(app) == {"sent"}


def test_an_uncertain_digest_leaves_each_entry_it_covers_for_review(app):
    _queue_operator_notices(app, 2)
    attempted = []

    def uncertain(message):
        attempted.append(message)
        raise TimeoutError("synthetic receipt lost")

    app.config["EMAIL_TRANSPORT"] = uncertain
    assert "uncertain=1" in _cli(app, "dispatch").output
    assert "uncertain=0" in _cli(app, "dispatch").output
    assert len(attempted) == 1
    assert _notice_statuses(app) == {"uncertain"}


def test_a_lost_digest_receipt_keeps_its_entries_claimed(app, monkeypatch):
    _queue_operator_notices(app, 2)
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append
    commit = db.session.commit

    def commit_until_sent():
        if sent:
            raise SQLAlchemyError("synthetic receipt commit failure")
        commit()

    with monkeypatch.context() as failure:
        failure.setattr(db.session, "commit", commit_until_sent)
        assert "uncertain=1" in _cli(app, "dispatch").output
    assert _notice_statuses(app) == {"sending"}
    assert "sent=0" in _cli(app, "dispatch").output
    assert len(sent) == 1


def test_claim_per_ip_exact_and_one_over_do_not_replace_pending_token(app, client, waitlist_entry_id):
    with app.app_context():
        first_id = invitations.issue(waitlist_entry_id)
        waitlist.join("second@example.test")
        second_entry = db.session.scalar(
            db.select(WaitlistEntry.id).where(WaitlistEntry.email == "second@example.test")
        )
        second_id = invitations.issue(second_entry)
        first = invitations._signer().dumps(first_id)
        second = invitations._signer().dumps(second_id)

    for _ in range(10):
        assert client.post(CLAIM, json={"token": first}).status_code == 200
    assert client.post(CLAIM, json={"token": second}).status_code == 429
    cookie = client.get_cookie(INVITATION_COOKIE, path=INVITATION_COOKIE_PATH)
    assert cookie.value == first
    assert cookie.http_only and cookie.same_site == "Strict" and cookie.max_age == 600
    assert client.get(CLAIM).status_code == 405
    with app.app_context():
        assert db.session.get(WaitlistInvitation, first_id).consumed_at is None
        assert db.session.get(WaitlistInvitation, second_id).consumed_at is None
        assert db.session.scalar(db.select(db.func.count()).select_from(User)) == 0


def test_claim_refuses_a_token_that_cannot_be_encoded_and_clears_the_cookie(client, waitlist_entry_id):
    client.set_cookie(INVITATION_COOKIE, "earlier", path=INVITATION_COOKIE_PATH)
    # JSON can carry a lone surrogate, which no signed token contains.
    response = client.post(CLAIM, data='{"token":"\\ud800"}', content_type="application/json")
    assert response.status_code == 400
    assert response.json["accepted"] is False
    assert client.get_cookie(INVITATION_COOKIE, path=INVITATION_COOKIE_PATH) is None


def _invitation_state():
    return db.session.execute(
        db.select(
            WaitlistInvitation.id,
            WaitlistInvitation.revoked_at,
            InvitationEmailOutbox.status,
        ).join(InvitationEmailOutbox).order_by(WaitlistInvitation.id)
    ).all()


def test_resend_rolling_cap_cooldown_and_reopening(app, waitlist_entry_id, monkeypatch):
    now = invitations.now_utc()
    start = now
    monkeypatch.setattr(invitations, "now_utc", lambda: now)

    with app.app_context():
        invitations.issue(waitlist_entry_id)
        first_resend = invitations.issue(waitlist_entry_id, resend=True)
        before = _invitation_state()
        now = start + timedelta(hours=1) - timedelta(microseconds=1)
        with pytest.raises(invitations.InvitationRefused, match="one hour"):
            invitations.issue(waitlist_entry_id, resend=True)
        assert _invitation_state() == before

        now = start + timedelta(hours=1)
        invitations.issue(waitlist_entry_id, resend=True)
        now = start + timedelta(hours=2)
        last_resend = invitations.issue(waitlist_entry_id, resend=True)
        assert first_resend != last_resend
        before = _invitation_state()
        assert len(before) == 4
        assert db.session.get(InvitationEmailOutbox, last_resend).status == "pending"

        now = start + timedelta(days=1) - timedelta(microseconds=1)
        with pytest.raises(invitations.InvitationRefused, match="rolling 24 hours"):
            invitations.issue(waitlist_entry_id, resend=True)
        assert _invitation_state() == before

        now = start + timedelta(days=1)
        invitations.issue(waitlist_entry_id, resend=True)
        assert len(_invitation_state()) == 5


def test_admit_batch_default_cap_and_one_over_have_atomic_outcomes(app, waitlist_entry_id):
    with app.app_context():
        for index in range(21):
            waitlist.join(f"batch-{index}@example.test")
        entry_ids = list(db.session.scalars(db.select(WaitlistEntry.id).order_by(WaitlistEntry.id)))

    allowed = tuple(map(str, entry_ids[-10:]))
    over = tuple(map(str, entry_ids[:11]))
    assert _cli(app, "admit", *allowed).exit_code == 0
    with app.app_context():
        before = _invitation_state()
        assert len(before) == 10
    rejected = _cli(app, "admit", *over)
    assert rejected.exit_code == 1
    assert "between 1 and 10" in rejected.output
    # The smaller ID is queued first, then the existing invitation refuses the batch.
    assert _cli(app, "admit", str(entry_ids[-1]), str(entry_ids[0])).exit_code == 1
    with app.app_context():
        assert _invitation_state() == before


@pytest.mark.integration
@pytest.mark.parametrize("resend", [False, True], ids=["admit", "resend"])
def test_postgres_concurrent_operator_attempts_enqueue_once(postgres_app, resend):
    with postgres_app.app_context():
        waitlist.join(EMAIL)
        entry_id = db.session.scalar(db.select(WaitlistEntry.id))
        if resend:
            invitations.issue(entry_id)
    simultaneous = Barrier(2)

    def issue():
        with postgres_app.app_context():
            simultaneous.wait(timeout=10)
            try:
                invitations.issue(entry_id, resend=resend)
            except invitations.InvitationRefused:
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(issue) for _ in range(2)]
        assert sorted(attempt.result(timeout=15) for attempt in attempts) == [False, True]

    with postgres_app.app_context():
        rows = _invitation_state()
        assert len(rows) == (2 if resend else 1)
        assert [row.status for row in rows].count("pending") == 1
        assert [row.status for row in rows].count("cancelled") == int(resend)


def test_dispatch_default_cap_leaves_one_over_pending(app, waitlist_entry_id):
    with app.app_context():
        for index in range(10):
            waitlist.join(f"dispatch-{index}@example.test")
        entry_ids = list(db.session.scalars(db.select(WaitlistEntry.id).order_by(WaitlistEntry.id)))
        invitations.admit_batch(entry_ids[:10])
        last = invitations.issue(entry_ids[-1])
    sent = []
    app.config["EMAIL_TRANSPORT"] = sent.append

    assert "sent=10" in _cli(app, "dispatch").output
    assert len(sent) == 10
    with app.app_context():
        assert db.session.get(InvitationEmailOutbox, last).status == "pending"
    assert "sent=1" in _cli(app, "dispatch").output
    assert len(sent) == 11


@pytest.mark.integration
def test_erasure_keeps_invitation_history_when_google_email_is_reassigned(postgres_app):
    postgres_app.config["WAITLIST_OPERATOR_EMAIL"] = "operator@example.test"
    with postgres_app.app_context():
        new_holder = UserService.sign_in_with_google(
            GoogleIdentity("new-holder", "new-holder@example.test", True, None, None)
        ).workspace.user
        postgres_app.config["CONFIG_NAME"] = "production"
        waitlist.join(EMAIL)
        entry_id = db.session.scalar(db.select(WaitlistEntry.id))
        invitation_id = invitations.issue(entry_id)
        original_holder = UserService.sign_in_with_google(
            GoogleIdentity("original-holder", EMAIL, True, None, None),
            invitation_token=invitations._signer().dumps(invitation_id),
        ).workspace.user
        UserService.sign_in_with_google(GoogleIdentity("original-holder", "changed@example.test", True, None, None))
        UserService.sign_in_with_google(GoogleIdentity("new-holder", EMAIL, True, None, None))

        before = _invitation_state()
        invitations.erase_waitlist_data(db.session, new_holder.id, new_holder.email)
        db.session.commit()
        assert db.session.get(WaitlistEntry, entry_id).email == EMAIL
        assert _invitation_state() == before
        assert db.session.get(WaitlistInvitation, invitation_id).consumed_user_id == original_holder.id
        assert "operator/pending" in _cli(postgres_app, "review", "--entry", str(entry_id)).output

        invitations.erase_waitlist_data(db.session, original_holder.id, original_holder.email)
        db.session.commit()
        assert db.session.get(WaitlistEntry, entry_id) is None
        assert _invitation_state() == []


def test_review_caps_attempts_and_can_find_older_uncertain_receipts(app, waitlist_entry_id, monkeypatch):
    issued = []
    now = invitations.now_utc()
    monkeypatch.setattr(invitations, "now_utc", lambda: now)
    with app.app_context():
        for attempt in range(8):
            invitation_id = invitations.issue(waitlist_entry_id, resend=attempt > 0)
            issued.append(invitation_id)
            if attempt == 0:
                db.session.get(InvitationEmailOutbox, invitation_id).status = "uncertain"
                db.session.commit()
            now += timedelta(days=2)
        before = _invitation_state()

    review = _cli(app, "review")
    assert review.exit_code == 0
    assert all(invitation_id in review.output for invitation_id in issued[-5:])
    assert all(invitation_id not in review.output for invitation_id in issued[:-5])
    assert "--attempt-offset 5" in review.output

    args = ("review", "--entry", str(waitlist_entry_id))
    older = _cli(app, *args, "--attempt-offset", "5")
    assert older.exit_code == 0
    assert all(invitation_id in older.output for invitation_id in issued[:-5])
    uncertain = _cli(app, *args, "--delivery", "uncertain")
    assert uncertain.exit_code == 0
    assert f"revoked/uncertain {issued[0]}" in uncertain.output
    assert all(invitation_id not in uncertain.output for invitation_id in issued[1:])
    with app.app_context():
        assert _invitation_state() == before
