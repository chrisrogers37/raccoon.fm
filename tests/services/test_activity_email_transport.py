"""Owner Activity requires an explicit provider receipt and uses protected first-party links."""

import smtplib
import socket
from datetime import UTC
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from raccoon.services import email_delivery
from raccoon.services.activity_email_message import render_activity_message
from raccoon.services.email_delivery import (
    EmailAcceptance,
    EmailTransportError,
    PermanentEmailRefusal,
    TransientEmailRefusal,
)
from tests.loopback_mail import loopback_mail


def message(*, zone=UTC, **overrides):
    entry = {"type": "routine_partial", "id": 31, "title": "never trust a supplied title",
             "description": "Some changes were verified before this run stopped. Review its recorded results.",
             "occurred_at": "2030-01-07T09:00:00+00:00", "run": {"schedule_name": "Morning mix"},
             **overrides}
    return render_activity_message(entry, "owner@example.test", "activity-31", zone=zone)


def test_only_owner_presentation_and_first_party_destinations_go_into_mail():
    mail = message()
    assert mail.subject == "Routine partly completed"
    assert "Morning mix" in mail.body and "Some changes were verified" in mail.body
    assert "2030-01-07 09:00 UTC" in mail.body
    assert "https://raccoon.fm/activity#entry-31" in mail.body
    assert "https://raccoon.fm/settings" in mail.body
    for name in ["\nSpoofed header", "example.invalid", "https://other.test", "site\u202etest", "<a href='x'>"]:
        assert name not in message(run={"schedule_name": name}).body
    private = message(type="shuffle", activity={"playlist_name": "Late set"}, description="private raw error details")
    assert "Late set" in private.body and "private raw error" not in private.body
    for status, subject in (("failed", "Routine run failed"), ("failed_rolled_back", "Routine run failed"),
                            ("skipped", "Routine run skipped"), ("success", "Routine run")):
        assert message(type="schedule_run", run={"schedule_name": "Morning mix", "status": status}).subject == subject


def test_a_run_names_its_routine_and_playlist_in_the_routines_own_time():
    run = {"schedule_id": 12, "job_type": "raid_and_shuffle", "schedule_name": "Morning mix"}
    body = message(run=run, zone=ZoneInfo("America/New_York")).body
    assert "\n2030-01-07 04:00 EST\n" in body
    assert "\nRoutine #12 · Collect and shuffle\nPlaylist: Morning mix\n" in body
    assert "\nRoutine #12\n" in message(run={**run, "job_type": "unknown"}).body
    deleted = message(run={"schedule_id": None, "job_type": "unknown", "schedule_name": None}).body
    assert "Routine #" not in deleted and "Playlist:" not in deleted


@pytest.mark.parametrize(("mode", "accepted", "error"), [
    ("accept", 1, None), ("refuse", 0, TransientEmailRefusal),
    ("refuse_data_permanently", 0, PermanentEmailRefusal), ("refuse_recipient_permanently", 0, PermanentEmailRefusal),
    ("disconnect_before_acceptance", 0, smtplib.SMTPServerDisconnected),
    ("disconnect_after_acceptance", 1, smtplib.SMTPServerDisconnected),
])
def test_smtp_reply_and_actual_loopback_acceptance(tmp_path, monkeypatch, mode, accepted, error):
    with loopback_mail(tmp_path, monkeypatch) as sink:
        monkeypatch.setattr(socket, "getfqdn", lambda: pytest.fail("Loopback SMTP looked up the machine name"))
        sink.behavior = mode
        deliver = email_delivery.get_email_transport(sink.config)
        if error:
            with pytest.raises(error) as raised:
                deliver(message())
            if issubclass(error, EmailTransportError):
                assert raised.value.status == (451 if mode == "refuse" else 550)
        else:
            assert deliver(message()) == EmailAcceptance("smtp")
        assert sink.submissions == int(mode != "refuse_recipient_permanently")
        assert len(sink.messages) == accepted
        if accepted:
            recipient, mail = sink.messages[0]
            assert recipient == mail["To"] == "owner@example.test"
            assert str(mail["Subject"]) == message().subject
            assert mail.get_content().splitlines() == message().body.splitlines()


@pytest.mark.parametrize(("status", "receipt", "outcome"), [
    (200, {"id": "ack-1"}, "accepted"), (200, {"id": ""}, "unknown"), (200, {"id": " "}, "unknown"),
    (200, {"id": []}, "unknown"), (429, {"name": "rate_limit_exceeded"}, "refused"),
    (429, {}, "unknown"), (429, {"name": "monthly_quota_exceeded"}, "unknown"), (503, {}, "unknown"),
])
def test_only_a_documented_resend_refusal_is_retryable(monkeypatch, status, receipt, outcome):
    sender = email_delivery.get_email_transport(dict(EMAIL_TRANSPORT_BACKEND="resend",
                                                   EMAIL_FROM="activity@example.test", RESEND_API_KEY="fake"))
    monkeypatch.setattr(email_delivery.requests, "post", lambda *_, **__: SimpleNamespace(
        status_code=status, json=lambda: receipt))
    if outcome == "accepted":
        assert sender(message()) == EmailAcceptance("resend", "ack-1")
    elif outcome == "refused":
        with pytest.raises(TransientEmailRefusal) as refused:
            sender(message())
        assert refused.value.status == 429
    else:
        with pytest.raises(EmailTransportError) as failed:
            sender(message())
        assert not isinstance(failed.value, TransientEmailRefusal)
        assert failed.value.status == (None if status == 200 else status)
