from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import (
    InvitationEmailOutbox,
    User,
    WaitlistEntry,
    WaitlistInvitation,
    WaitlistOperatorEmailOutbox,
    db,
)
from raccoon.services import email_delivery, invitations, waitlist_telegram
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.routes.test_spotify_app import postgres_repository as postgres_repository
from tests.workspaces import saved_workspace, session_values


def test_operator_can_review_and_queue_once(app, client):
    app.config.update(PUBLIC_ORIGIN="http://localhost")
    uri = "/api/ops/waitlist"
    assert client.post("/api/waitlist", json={"email": "listener@example.test"}).status_code == 202
    assert client.get(uri).status_code == 401
    with app.app_context():
        workspace = saved_workspace()
        subject, identity = workspace.user.google_sub, session_values(workspace)
        entry_id = db.session.scalar(db.select(WaitlistEntry.id))
    with client.session_transaction() as sess:
        sess.update(identity)
    action = f"{uri}/{entry_id}/admit"
    assert client.post(action).status_code == 403
    app.config.update(WAITLIST_OPERATOR_SUBJECTS={subject})
    page = client.get(uri)
    assert page.headers["Cache-Control"] == "no-store"
    assert page.json["entries"][0]["state"] == "waiting"
    assert client.post(action + "?version=2").json["outcome"] == "admitted"
    assert client.post(action + "?version=2").json["outcome"] == "admitted_before"
    assert client.get(uri).json["entries"][0]["delivery"] == "pending"


def test_telegram_operator_only_and_duplicate_safe(app, client, monkeypatch):
    config = dict(
        WAITLIST_TELEGRAM_BOT_TOKEN="test",
        WAITLIST_TELEGRAM_OPERATOR_ID="42",
        WAITLIST_TELEGRAM_WEBHOOK_SECRET="secret",
    )
    app.config.update(config)
    notify, telegram = Mock(), Mock()
    monkeypatch.setattr(waitlist_telegram, "notify", notify)
    monkeypatch.setattr(waitlist_telegram, "_call", telegram)
    app.config["PUBLIC_ORIGIN"] = "https://example.test"
    for _ in range(2):
        assert client.post("/api/waitlist", json={"email": "listener@example.test"}).status_code == 202
    notify.assert_called_once()
    entry = notify.call_args.args[1]
    callback = {
        "id": "cb",
        "from": {"id": 42},
        "message": {"message_id": 12, "chat": {"type": "group", "id": 42}},
        "data": f"raccoon-admit:{entry}",
    }
    headers = {"X-Telegram-Bot-Api-Secret-Token": "secret"}
    uri = "/api/ops/telegram/waitlist"
    body = {"callback_query": callback}
    assert client.post(uri, json=body).status_code == 403
    assert client.post(uri, headers=headers, json=body).status_code == 403
    callback["message"]["chat"]["type"] = "private"
    callback["from"]["id"] = 43
    assert client.post(uri, headers=headers, json=body).status_code == 403
    callback["from"]["id"] = 42
    telegram.assert_not_called()
    for toast in ("Invitation queued.", "Already admitted.", "Already signed up."):
        telegram.reset_mock()
        if toast == "Already signed up.":
            with app.app_context():
                db.session.scalar(db.select(WaitlistInvitation)).consumed_at = invitations.now_utc()
                db.session.commit()
        assert client.post(uri, headers=headers, json=body).status_code == 200
        status = "Signed up" if toast == "Already signed up." else "Admitted"
        assert telegram.call_args_list == [
            call("test", "answerCallbackQuery", {"callback_query_id": "cb", "text": toast}),
            call("test", "editMessageReplyMarkup", {
                "chat_id": "42", "message_id": 12,
                "reply_markup": {"inline_keyboard": [[{
                    "text": f"✓ {status} · View waitlist", "url": "https://example.test/ops/waitlist",
                }]]},
            }),
        ]
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(InvitationEmailOutbox)) == 1


@pytest.mark.parametrize(
    "status,receipt,expected",
    [(200, {"id": "msg"}, "sent"), (200, {}, "uncertain"), (429, {}, "uncertain"), (307, {}, "uncertain")],
)
def test_resend_records_only_acknowledged_delivery(app, client, monkeypatch, status, receipt, expected):
    app.config.update(
        EMAIL_TRANSPORT_BACKEND="resend",
        EMAIL_FROM="invites@mail.example.test",
        RESEND_API_KEY="fake",
        PUBLIC_ORIGIN="https://example.test",
    )
    client.post("/api/waitlist", json={"email": "test@example.test"})
    send = Mock(return_value=SimpleNamespace(status_code=status, json=lambda: receipt))
    monkeypatch.setattr(email_delivery.requests, "post", send)
    with app.app_context():
        invite_id = invitations.issue(db.session.scalar(db.select(WaitlistEntry.id)))
        assert invitations.dispatch(1)[expected] == 1
        assert db.session.get(InvitationEmailOutbox, invite_id).status == expected
    opts = send.call_args.kwargs
    assert opts["headers"]["Idempotency-Key"] == f"raccoon-invite-{invite_id}"
    assert opts["json"]["to"] == ["test@example.test"]
    assert opts["allow_redirects"] is False


OPS = "/api/ops/waitlist"
ADD = f"{OPS}/admit"


def _set_up_operator(app, client):
    app.config.update(
        WAITLIST_OPERATOR_EMAIL="operator@example.test",
        PUBLIC_ORIGIN="http://localhost",
    )
    with app.app_context():
        workspace = saved_workspace()
        subject, identity = workspace.user.google_sub, session_values(workspace)
    with client.session_transaction() as sess:
        sess.update(identity)
    app.config["WAITLIST_OPERATOR_SUBJECTS"] = {subject}


def test_off_list_admission_lifecycle(app, client):
    _set_up_operator(app, client)
    body = {"email": " Listener@Example.test "}
    assert client.post(ADD, json=body).json["outcome"] == "admitted"
    assert client.post(ADD, json=body).json["outcome"] == "admitted_before"
    (row,) = client.get(OPS + "?version=2").json["entries"]
    assert (row["email"], row["joined_at"], row["state"], row["delivery"]) == (
        "listener@example.test",
        None,
        "admitted",
        "pending",
    )
    resend = f"{OPS}/{row['id']}/resend"
    with app.app_context():
        original = db.session.scalar(db.select(InvitationEmailOutbox))
        original_id = original.invitation_id
        original.status = "sent"
        db.session.commit()
        assert db.session.scalar(db.select(db.func.count()).select_from(WaitlistOperatorEmailOutbox)) == 0
    assert client.get(OPS + "?version=2").json["entries"][0]["state"] == "emailed"
    assert client.post(resend + "?version=2").json["outcome"] == "resent"
    with app.app_context():
        orig = db.session.get(WaitlistInvitation, original_id)
        current = db.session.scalar(db.select(WaitlistInvitation).where(WaitlistInvitation.revoked_at.is_(None)))
        assert orig.revoked_at is not None and current.id != orig.id
        current.consumed_at = invitations.now_utc()
        db.session.commit()
    assert client.post(resend + "?version=2").json["outcome"] == "signed_up"
    assert client.post(ADD, json=body).json["outcome"] == "signed_up"
    assert client.get(OPS + "?version=2").json["entries"][0]["state"] == "signed_up"
    assert client.post("/api/waitlist", json=body).status_code == 202
    (promoted,) = client.get(OPS + "?version=2").json["entries"]
    assert promoted["id"] == row["id"] and promoted["joined_at"] is not None
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(InvitationEmailOutbox)) == 2


def test_address_admission_respects_existing_account_and_public_entry(app, client):
    _set_up_operator(app, client)
    body = {"email": "listener@gmail.com"}
    with app.app_context():
        db.session.add(User(google_sub="existing", email="Listener@Gmail.COM", email_verified=True))
        db.session.commit()
    assert client.post(ADD, json=body).json["outcome"] == "signed_up"
    assert client.get(OPS + "?version=2").json["entries"] == []
    assert client.post("/api/waitlist", json=body).status_code == 202
    (row,) = client.get(OPS + "?version=2").json["entries"]
    assert row["state"] == "signed_up" and row["joined_at"] is not None
    assert client.post(f"{OPS}/{row['id']}/admit?version=2").json["outcome"] == "signed_up"
    with app.app_context():
        account = db.session.scalar(db.select(User).where(User.google_sub == "existing"))
        account.email_verified = False
        db.session.commit()
    assert client.post(ADD, json=body).json["outcome"] == "admitted"
    (admitted,) = client.get(OPS + "?version=2").json["entries"]
    assert (admitted["id"], admitted["joined_at"]) == (row["id"], row["joined_at"])


def test_verified_google_profile_with_external_email_can_receive_an_invitation(app, client):
    _set_up_operator(app, client)
    body = {"email": "listener@example.test"}
    with app.app_context():
        db.session.add(User(google_sub="existing", email="Listener@Example.test", email_verified=True))
        db.session.commit()
    assert client.post(ADD, json=body).json["outcome"] == "admitted"
    (row,) = client.get(OPS + "?version=2").json["entries"]
    assert row["state"] == "admitted" and row["joined_at"] is None


def test_address_admission_requires_operator_and_browser_csrf(app, client):
    body = {"email": "listener@example.test"}
    assert client.post(ADD, json=body).status_code == 401
    _set_up_operator(app, client)
    subjects = app.config["WAITLIST_OPERATOR_SUBJECTS"]
    app.config["WAITLIST_OPERATOR_SUBJECTS"] = set()
    assert client.post(ADD, json=body).status_code == 403
    app.config["WAITLIST_OPERATOR_SUBJECTS"] = subjects
    app.config["WTF_CSRF_ENABLED"] = True
    assert client.post(ADD, json=body).status_code == 400
    token = client.get("/api/session").json["csrf_token"]
    headers = {"X-CSRF-Token": token}
    assert client.post(ADD, json=body, headers={**headers, "Origin": "https://elsewhere.test"}).status_code == 403
    assert client.post(ADD, json={"email": True}, headers=headers).status_code == 400
    assert client.get(OPS + "?version=2").json["entries"] == []
    assert client.post(ADD, json=body, headers=headers).json["outcome"] == "admitted"


def test_operator_read_failure_is_not_an_empty_list(app, client, monkeypatch):
    _set_up_operator(app, client)
    # This predicate is evaluated only by the list/issue paths, after operator authorization.
    select = db.session.execute

    def fail_list(statement, *args, **kwargs):
        if any(column.get("entity") is WaitlistEntry for column in getattr(statement, "column_descriptions", [])):
            raise SQLAlchemyError("failed to read the waitlist")
        return select(statement, *args, **kwargs)

    monkeypatch.setattr(db.session, "execute", fail_list)
    response = client.get(OPS + "?version=2")
    assert response.status_code == 503
    assert "entries" not in response.json


def test_open_previous_operator_tab_reports_success_only_for_queued_email(app, client):
    _set_up_operator(app, client)
    body = {"email": "listener@example.test"}
    client.post("/api/waitlist", json=body)
    page = client.get(OPS).json
    (row,) = page["entries"]
    assert "version" not in page and row["state"] == "waiting"
    action = f"{OPS}/{row['id']}/admit"
    assert client.post(action).json == {"success": True}
    assert client.get(OPS).json["entries"][0]["state"] == "active"
    assert client.post(action).status_code == 409
    with app.app_context():
        invitation = db.session.scalar(db.select(WaitlistInvitation))
        invitation.consumed_at = invitations.now_utc()
        db.session.commit()
    assert client.get(OPS).json["entries"][0]["state"] == "redeemed"
    assert client.post(f"{OPS}/{row['id']}/resend").status_code == 409
    assert client.post(action).status_code == 409
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(InvitationEmailOutbox)) == 1


@pytest.mark.integration
def test_postgres_off_list_admission_is_idempotent_under_concurrency(postgres_app):
    client = postgres_app.test_client()
    _set_up_operator(postgres_app, client)
    barrier = Barrier(2)

    def admit():
        with postgres_app.app_context():
            barrier.wait(timeout=10)
            return invitations.issue_address("listener@example.test")

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(lambda _: admit(), range(2)))
    assert sum(result is not None for result in results) == 1
    (row,) = client.get(OPS + "?version=2").json["entries"]
    assert row["state"] == "admitted" and row["joined_at"] is None
    with postgres_app.app_context():
        assert db.session.scalar(db.select(db.func.count()).select_from(WaitlistEntry)) == 1
        assert db.session.scalar(db.select(db.func.count()).select_from(InvitationEmailOutbox)) == 1
