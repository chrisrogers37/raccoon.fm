"""Prospective consent and verified recipients for owner Activity email."""

from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256
from secrets import compare_digest, token_urlsafe

from flask import current_app
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from raccoon.models.activity_email import ActivityEmailPreference as Preference
from raccoon.models.activity_email import ActivityEmailRecipient as Recipient
from raccoon.models.db import User, Workspace, db
from raccoon.services import account_closure
from raccoon.services.activity_feed import EMAIL_CHOICES, PROBLEM_MAIL, type_options
from raccoon.services.activity_mail_fence import cancel_deliveries, mail_lock_busy, try_mail_submission
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.email_delivery import (
    EmailMessage,
    EmailTransportError,
    get_email_transport,
    log_unconfirmed_email,
)
from raccoon.services.waitlist import normalize_email

CHALLENGE_TTL = timedelta(minutes=30)
ISSUANCE_WINDOW = timedelta(hours=1)
MAX_ISSUANCE = 5


class ConsentError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class RecipientSnapshot:
    user_id: int
    address: str = field(repr=False)
    recipient_version: int
    preference_version: int
    since: datetime


def transport_for_owner(config):
    try:
        return get_email_transport(config)
    except EmailTransportError:
        return None


def verified_sign_in(user):
    if user.email_verified and user.activity_email_claim_current:
        return normalize_email(user.email)
    return None


def settings(storage, workspace, available):
    recipient = storage.get(Recipient, workspace.id)
    selected = set(storage.scalars(select(Preference.activity_type).where(
        Preference.workspace_id == workspace.id, Preference.enabled.is_(True))))
    alternate = recipient.alternate if recipient else None
    choices = [{"value": PROBLEM_MAIL, "label": EMAIL_CHOICES[PROBLEM_MAIL]}, *type_options()]
    return {
        "workspace_id": workspace.id,
        "available": available,
        "manual_routine_failures": "activity_only",
        "scheduled_routine_alerts": "per_type",
        "recipient": alternate or verified_sign_in(workspace.user),
        "alternate": bool(alternate),
        "pending": recipient.pending if recipient else None,
        "types": [{**option, "enabled": option["value"] in selected} for option in choices],
    }


def eligible_recipient(storage, workspace_id, activity_type, occurred_at):
    """Read current fences for a source event. Final dispatch checks them under the owner lock."""
    if activity_type not in EMAIL_CHOICES:
        return None
    row = storage.execute(select(User, Recipient, Preference)
        .select_from(Workspace).join(User, User.id == Workspace.user_id)
        .join(Recipient, Recipient.workspace_id == Workspace.id)
        .join(Preference, Preference.workspace_id == Workspace.id)
        .where(Workspace.id == workspace_id, User.is_active.is_(True), Preference.activity_type == activity_type,
               Preference.enabled.is_(True), Recipient.pending.is_(None),
               Recipient.effective_at < occurred_at, Preference.effective_at < occurred_at)
        .execution_options(populate_existing=True)).one_or_none()
    if row is None:
        return None
    user, recipient, preference = row
    address = recipient.alternate or verified_sign_in(user)
    if not address:
        return None
    since = max(recipient.effective_at, preference.effective_at)
    return RecipientSnapshot(user.id, address, recipient.version, preference.version, since)


def _recipient(storage, workspace_id, now):
    row = storage.get(Recipient, workspace_id)
    if row is None:
        row = Recipient(workspace_id=workspace_id, version=1, effective_at=now, issuance_count=0)
        storage.add(row)
    return row


def invalidate_recipient(storage, recipient, now):
    """Advance the fence after any change to the effective recipient."""
    cancel_deliveries(storage, recipient.workspace_id)
    recipient.version += 1
    recipient.effective_at = now


def invalidate_sign_in_recipient(storage, user_id, now):
    for row in storage.scalars(select(Recipient).join(Workspace).where(
            Workspace.user_id == user_id, Recipient.alternate.is_(None), Recipient.pending.is_(None))):
        invalidate_recipient(storage, row, now)


def set_preference(storage, workspace_id, activity_type, enabled, now):
    if not isinstance(activity_type, str) or activity_type not in EMAIL_CHOICES or type(enabled) is not bool:
        raise ConsentError("Choose an Activity type and email preference.")
    preference = storage.get(Preference, (workspace_id, activity_type))
    if preference is None:
        if enabled:
            _recipient(storage, workspace_id, now)
            storage.add(Preference(workspace_id=workspace_id, activity_type=activity_type,
                                   enabled=True, version=1, effective_at=now))
    elif preference.enabled != enabled:
        if not enabled:
            cancel_deliveries(storage, workspace_id, activity_type=activity_type)
        preference.enabled = enabled
        preference.version += 1
        preference.effective_at = now


def _clear_challenge(recipient):
    recipient.pending = recipient.expires_at = recipient.challenge_digest = None


def close_enrollment(storage, user_id, now):
    spaces = select(Workspace.id).where(Workspace.user_id == user_id)
    for row in storage.scalars(select(Recipient).where(Recipient.workspace_id.in_(spaces))):
        invalidate_recipient(storage, row, now)
        _clear_challenge(row)
        row.alternate = None
    storage.execute(update(Preference).where(Preference.workspace_id.in_(spaces), Preference.enabled.is_(True))
                    .values(version=Preference.version + 1, effective_at=now, enabled=False))


def request_replacement(storage, workspace_id, address, now):
    address = normalize_email(address)
    if not address:
        raise ConsentError("Enter a valid email address.")
    row = _recipient(storage, workspace_id, now)
    if row.issuance_started_at is None or now >= row.issuance_started_at + ISSUANCE_WINDOW:
        row.issuance_started_at = now
        row.issuance_count = 0
    if row.issuance_count >= MAX_ISSUANCE:
        raise ConsentError("Too many verification requests. Try again in an hour.", 429)
    row.issuance_count += 1
    row.pending = address
    row.challenge_digest = None
    row.expires_at = now + CHALLENGE_TTL
    invalidate_recipient(storage, row, now)


def _digest(token):
    return sha256(token.encode("ascii")).hexdigest()


def _verification_message(address, token):
    return EmailMessage(address, "Confirm your raccoon.fm email address",
                        "Open this link in a browser signed in to the raccoon.fm account that requested this change, "
                        "then choose Confirm address.\n\n"
                        f"https://raccoon.fm/settings#verify-activity-email={token}\n\n"
                        "You can also sign in, open Settings, and paste this code under Activity email. "
                        "The code expires 30 minutes after the request.\n\n"
                        f"Verification code: {token}\n\nIf you did not request this change, ignore this email.",
                        f"activity-verify-{token_urlsafe(22)}")


def _submit_verification(workspace_id, user_id, version):
    with ExitStack() as submission:
        with Session(db.engine) as storage, storage.begin():
            owner = account_closure.lock_account(storage, user_id)
            if not owner or not owner.is_active:
                return "canceled"
            recipient = storage.scalar(select(Recipient).join(Workspace).where(
                Recipient.workspace_id == workspace_id, Workspace.user_id == user_id, Recipient.version == version,
                Recipient.pending.is_not(None), Recipient.challenge_digest.is_(None),
                Recipient.expires_at > account_closure.utcnow()).with_for_update(of=Recipient))
            if recipient is None:
                return "canceled"
            transport = transport_for_owner(current_app.config)
            if transport is None or not submission.enter_context(try_mail_submission(user_id)):
                return None
            token = token_urlsafe(32)
            message = _verification_message(recipient.pending, token)
            # Persist the one-shot proof immediately before submission. A
            # pre-contact lock timeout leaves the request available next tick.
            recipient.challenge_digest = _digest(token)
        try:
            transport(message)
        except Exception as error:
            # Acceptance is unknown. Never resubmit a token for the same request.
            log_unconfirmed_email("Verification", error)
            return "unknown"
        return "sent"


def drain_verification_emails(limit=5):
    """Submit one challenge per current owner request, from the worker's mail transport."""
    counts = {"sent": 0, "unknown": 0, "canceled": 0}
    if limit <= 0 or transport_for_owner(current_app.config) is None:
        return counts
    with Session(db.engine) as storage:
        candidates = storage.execute(select(Recipient.workspace_id, Workspace.user_id, Recipient.version)
            .join(Workspace, Workspace.id == Recipient.workspace_id).join(User, User.id == Workspace.user_id)
            .where(Recipient.pending.is_not(None), Recipient.challenge_digest.is_(None),
                   Recipient.expires_at > account_closure.utcnow(), User.is_active.is_(True))
            .order_by(Recipient.expires_at, Recipient.workspace_id).limit(limit)).all()
    for workspace_id, user_id, version in candidates:
        try:
            outcome = _submit_verification(workspace_id, user_id, version)
        except OperationalError as error:
            if not mail_lock_busy(error):
                raise
            continue
        if outcome is not None:
            counts[outcome] += 1
    if counts["unknown"]:
        report_blocking_incident(BlockingIncident.EMAIL_UNAVAILABLE)
    return counts


def change_recipient(storage, workspace_id, action, token, now):
    row = storage.get(Recipient, workspace_id)
    if action == "confirm":
        if not (row and row.pending and row.challenge_digest and row.expires_at and now < row.expires_at
                and isinstance(token, str) and len(token) == 43 and token.isascii()
                and compare_digest(row.challenge_digest, _digest(token))):
            raise ConsentError("This verification code is invalid or has expired.")
        row.alternate = row.pending
    elif action == "use_sign_in":
        if not row or not (row.pending or row.alternate):
            return
        row.alternate = None
    elif action == "cancel":
        if not row or not row.pending:
            return
    else:
        raise ConsentError("Unknown Activity email action.")
    _clear_challenge(row)
    invalidate_recipient(storage, row, now)
