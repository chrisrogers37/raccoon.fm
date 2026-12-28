"""The opt-in email transport shared by services that own their own outboxes."""

import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage as SMTPMessage

import requests
from flask import current_app

from raccoon.loopback import is_loopback_host
from raccoon.services.waitlist import normalize_email


@dataclass(frozen=True)
class EmailMessage:
    recipient: str = field(repr=False)
    subject: str
    body: str = field(repr=False)
    delivery_id: str


class EmailTransportError(Exception):
    """Email transport configuration is unusable. ``status`` is the provider's answer, if there was one."""

    def __init__(self, *args, status=None):
        super().__init__(*args)
        self.status = status


class TransientEmailRefusal(EmailTransportError):
    """The provider explicitly rejected this submission with a temporary error."""


class PermanentEmailRefusal(EmailTransportError):
    """The SMTP server explicitly rejected this submission with a permanent error."""


@dataclass(frozen=True)
class EmailAcceptance:
    """Provider acceptance is distinct from delivery to a mailbox."""

    provider: str
    receipt_id: str | None = field(default=None, repr=False)


def _resend_transport(config, sender):
    key = (config.get("RESEND_API_KEY") or "").strip()
    if not key:
        raise EmailTransportError("RESEND_API_KEY must be set")

    def deliver(message: EmailMessage):
        response = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {key}", "Idempotency-Key": message.delivery_id},
            json={"from": f'"raccoon.fm" <{sender}>', "to": [message.recipient], "subject": message.subject,
                  "text": message.body},
            timeout=10, allow_redirects=False,
        )
        if response.status_code == 429:
            refusal = response.json()
            if isinstance(refusal, dict) and refusal.get("name") == "rate_limit_exceeded":
                raise TransientEmailRefusal("Resend rate limit rejected this submission", status=429)
        if response.status_code != 200:
            raise EmailTransportError(f"Resend returned HTTP {response.status_code}", status=response.status_code)
        receipt = response.json()
        receipt_id = receipt.get("id") if isinstance(receipt, dict) else None
        if not isinstance(receipt_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", receipt_id):
            raise EmailTransportError("Resend returned no delivery receipt")
        return EmailAcceptance("resend", receipt_id)

    return deliver


def log_unconfirmed_email(kind, error):
    """Warn that an email may not have gone out. The error's text can carry an address, so only its type is named."""
    status = getattr(error, "status", None) or getattr(error, "smtp_code", None)
    current_app.logger.warning(
        "%s email was not confirmed as sent (%s, provider status %s)",
        kind, type(error).__name__, status if isinstance(status, int) else "unknown",
    )


def _raise_smtp_refusal(code):
    if 400 <= code < 500:
        raise TransientEmailRefusal("SMTP temporarily refused the submission", status=code) from None
    if 500 <= code < 600:
        raise PermanentEmailRefusal("SMTP permanently refused the submission", status=code) from None


def get_email_transport(config=None):
    """Validate settings and return a delivery callable without contacting the provider."""
    if config is None:
        config = current_app.config
    injected = config.get("EMAIL_TRANSPORT")
    if callable(injected):
        return injected
    backend = config.get("EMAIL_TRANSPORT_BACKEND", "disabled")
    if backend is None or backend == "disabled":
        return None
    if backend not in {"resend", "smtp"}:
        raise EmailTransportError("EMAIL_TRANSPORT_BACKEND must be resend or smtp")
    sender = normalize_email(config.get("EMAIL_FROM"))
    if not sender:
        raise EmailTransportError("EMAIL_FROM must be a valid address")
    if backend == "resend":
        return _resend_transport(config, sender)

    host = (config.get("EMAIL_SMTP_HOST") or "").strip()
    if not host:
        raise EmailTransportError("EMAIL_SMTP_HOST must be set")
    try:
        port = int(config.get("EMAIL_SMTP_PORT", "465"))
    except (TypeError, ValueError):
        port = 0
    if not 1 <= port <= 65535:
        raise EmailTransportError("EMAIL_SMTP_PORT must be a valid port")
    username = config.get("EMAIL_SMTP_USERNAME", "")
    password = config.get("EMAIL_SMTP_PASSWORD", "")
    if bool(username) != bool(password):
        raise EmailTransportError("EMAIL_SMTP_USERNAME and EMAIL_SMTP_PASSWORD must be supplied together")

    # smtplib looks up the machine name after connecting. A loopback relay
    # can greet localhost directly, even when the host resolver is unavailable.
    local_hostname = "localhost" if is_loopback_host(host) else None

    def deliver(message: EmailMessage):
        mail = SMTPMessage()
        mail["From"] = sender
        mail["To"] = message.recipient
        mail["Subject"] = message.subject
        mail["Message-ID"] = f"<{message.delivery_id}@{sender.rsplit('@', 1)[1]}>"
        mail.set_content(message.body)
        accepted = False
        try:
            with smtplib.SMTP_SSL(
                host, port, local_hostname=local_hostname, timeout=10, context=ssl.create_default_context(),
            ) as smtp:
                if username:
                    smtp.login(username, password)
                try:
                    refused = smtp.send_message(mail, from_addr=sender, to_addrs=[message.recipient])
                except smtplib.SMTPRecipientsRefused as exc:
                    if set(exc.recipients) == {message.recipient}:
                        _raise_smtp_refusal(exc.recipients[message.recipient][0])
                    raise
                except (smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
                    _raise_smtp_refusal(exc.smtp_code)
                    raise
                if refused != {}:
                    raise EmailTransportError("SMTP returned no acceptance for the recipient")
                accepted = True
        except OSError:
            # send_message has already obtained the SMTP acceptance reply
            # for our sole recipient. A subsequent QUIT failure can't undo it.
            if not accepted:
                raise
        return EmailAcceptance("smtp")

    return deliver
