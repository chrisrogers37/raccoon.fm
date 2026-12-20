"""Issue, deliver and atomically redeem signup invitations."""

import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from flask import current_app
from itsdangerous import BadData, URLSafeSerializer
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import InvitationEmailOutbox, WaitlistEntry, WaitlistInvitation, WaitlistOperatorEmailOutbox, db
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.email_delivery import EmailMessage, get_email_transport
from raccoon.services.waitlist import entry_insert, normalize_email, signed_up, verified_google_email

INVITATION_LIFETIME = timedelta(days=7)
ADMIT_BATCH_LIMIT = 10
RESEND_LIMIT = 3
RESEND_WINDOW = timedelta(days=1)
RESEND_COOLDOWN = timedelta(hours=1)
_INVITATION_ID = re.compile(r"[a-f0-9]{32}")


class InvitationRefused(Exception):
    """An invitation action could not proceed."""


class AlreadySignedUp(InvitationRefused):
    """The addressed account exists or its invitation has been consumed."""


def now_utc():
    return datetime.now(timezone.utc)


def _signer():
    return URLSafeSerializer(
        current_app.secret_key, salt="shuffify-waitlist-invitation-v1", signer_kwargs={"digest_method": hashlib.sha256}
    )


def _read_token(token):
    # A signed token is ASCII. The signer encodes strictly and would raise on a lone surrogate.
    if not isinstance(token, str) or not token.isascii() or not 1 <= len(token) <= 256:
        return None
    try:
        invitation_id = _signer().loads(token)
    except BadData:
        return None
    return invitation_id if isinstance(invitation_id, str) and _INVITATION_ID.fullmatch(invitation_id) else None


def invitation_state(invitation, now):
    if invitation.consumed_at is not None:
        return "redeemed"
    if invitation.revoked_at is not None:
        return "revoked"
    return "expired" if invitation.expires_at <= now else "active"


def _live(invitation, now):
    return invitation is not None and invitation_state(invitation, now) == "active"


def probe(token):
    """Check a link without redeeming it or returning its recipient."""
    invitation_id = _read_token(token)
    return invitation_id is not None and _live(db.session.get(WaitlistInvitation, invitation_id), now_utc())


def _lock_entry(entry_id):
    # Take a writer lock on both supported engines before making decisions.
    return db.session.execute(
        db.update(WaitlistEntry).where(WaitlistEntry.id == entry_id).values(id=WaitlistEntry.id)
    ).rowcount == 1


def _cancel_pending(invitation_id, now):
    db.session.execute(
        db.update(InvitationEmailOutbox)
        .where(
            InvitationEmailOutbox.invitation_id == invitation_id,
            InvitationEmailOutbox.status == "pending",
        )
        .values(status="cancelled", updated_at=now)
    )


def issue(entry_id, *, resend=False, idempotent=False):
    """Commit one invitation and its pending message together."""
    return _issue_batch((entry_id,), resend=resend, idempotent=idempotent)[0]


def issue_address(email):
    """Resolve or add an address and issue its first invitation in one transaction."""
    try:
        db.session.execute(
            entry_insert(email, now_utc(), created_by_operator=True).on_conflict_do_nothing(
                index_elements=[WaitlistEntry.email]
            )
        )
        entry_id = db.session.scalar(db.select(WaitlistEntry.id).where(WaitlistEntry.email == email))
        invitation_id = _issue_one(entry_id, resend=False, idempotent=True)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return invitation_id


def admit_batch(entry_ids):
    """Admit a bounded set of explicit waitlist IDs in one transaction."""
    return _issue_batch(entry_ids, resend=False)


def _issue_batch(entry_ids, *, resend, idempotent=False):
    if not 1 <= len(entry_ids) <= ADMIT_BATCH_LIMIT:
        raise InvitationRefused(f"Provide between 1 and {ADMIT_BATCH_LIMIT} waitlist entry IDs")
    if len(set(entry_ids)) != len(entry_ids):
        raise InvitationRefused("Waitlist entry IDs must be distinct")
    try:
        # Acquire overlapping batches in a consistent order.
        invitation_ids = [
            _issue_one(entry_id, resend=resend, idempotent=idempotent) for entry_id in sorted(entry_ids)
        ]
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return invitation_ids


def _issue_one(entry_id, *, resend, idempotent):
    if not _lock_entry(entry_id):
        raise InvitationRefused(f"Waitlist entry {entry_id} does not exist")
    now = now_utc()
    current = db.session.scalar(
        db.select(WaitlistInvitation)
        .where(WaitlistInvitation.entry_id == entry_id, WaitlistInvitation.revoked_at.is_(None))
        .limit(1)
    )
    email = db.session.scalar(db.select(WaitlistEntry.email).where(WaitlistEntry.id == entry_id))
    if (current is not None and current.consumed_at is not None) or db.session.scalar(db.select(signed_up(email))):
        raise AlreadySignedUp("An account already uses this address or its invitation was redeemed")
    if idempotent and not resend and current is not None:
        return None
    if resend != (current is not None):
        raise InvitationRefused("Use resend for an existing invitation and admit for a new one")
    if current is not None:
        recent = db.session.scalars(
            db.select(WaitlistInvitation.revoked_at)
            .where(
                WaitlistInvitation.entry_id == entry_id,
                WaitlistInvitation.revoked_at > now - RESEND_WINDOW,
            )
            .order_by(WaitlistInvitation.revoked_at.desc())
            .limit(RESEND_LIMIT)
        ).all()
        if len(recent) == RESEND_LIMIT:
            raise InvitationRefused("At most three resends are allowed in a rolling 24 hours")
        if recent and recent[0] > now - RESEND_COOLDOWN:
            raise InvitationRefused("Wait one hour between resends")
        _cancel_pending(current.id, now)
        current.revoked_at = now

    invitation_id = secrets.token_hex(16)
    db.session.add(WaitlistInvitation(id=invitation_id, entry_id=entry_id, expires_at=now + INVITATION_LIFETIME))
    db.session.flush()
    db.session.add(InvitationEmailOutbox(invitation_id=invitation_id, status="pending", updated_at=now))
    return invitation_id


def lock_for_signup(token, identity):
    """Verify mailbox authority and lock the live invitation before creating an account."""
    # A valid invitation token proves mailbox access for third-party consumer addresses.
    email = verified_google_email(identity, require_mailbox_authority=token is None)
    if email is None:
        raise InvitationRefused("Invitation required")
    invitation_id = _read_token(token)
    if token is not None and invitation_id is None:
        raise InvitationRefused("Invitation required")
    entry_id = db.select(WaitlistEntry.id).where(WaitlistEntry.email == email).scalar_subquery()
    if not _lock_entry(entry_id):
        raise InvitationRefused("Invitation required")
    query = db.select(WaitlistInvitation).where(
        WaitlistInvitation.entry_id == entry_id, WaitlistInvitation.revoked_at.is_(None)
    )
    if token is not None:
        query = query.where(WaitlistInvitation.id == invitation_id)
    invitation = db.session.scalar(query.execution_options(populate_existing=True))
    now = now_utc()
    if not _live(invitation, now):
        raise InvitationRefused("Invitation required")
    return invitation


def consume_for_signup(invitation, person):
    """Attach the locked invitation to its new owner in the same transaction."""
    db.session.flush()
    now = now_utc()
    invitation.consumed_at = now
    invitation.consumed_user_id = person.id
    _cancel_pending(invitation.id, now)


def erase_waitlist_data(storage, user_id, verified_email):
    """Erase waitlist PII in the caller's closure transaction before user deletion.

    Pass the current email only if verified. Redeemed entries follow their
    consuming user ID even when Google reassigns the email.
    """
    redeemed = db.select(WaitlistInvitation.entry_id).where(WaitlistInvitation.consumed_user_id == user_id)
    email = normalize_email(verified_email)
    criteria = WaitlistEntry.id.in_(redeemed)
    if email is not None:
        criteria = or_(criteria, WaitlistEntry.email == email)
    # Also works on SQLite connections where foreign keys are disabled.
    entry_ids = storage.scalars(
        db.update(WaitlistEntry).where(criteria).values(id=WaitlistEntry.id).returning(WaitlistEntry.id)
    ).all()
    # A redemption may have committed while the email match waited on its
    # entry lock. Recheck ownership with a fresh statement under that lock.
    claimed_by_other = db.select(WaitlistInvitation.id).where(
        WaitlistInvitation.entry_id == WaitlistEntry.id,
        WaitlistInvitation.consumed_user_id != user_id,
    ).exists()
    entry_ids = storage.scalars(
        db.select(WaitlistEntry.id).where(WaitlistEntry.id.in_(entry_ids), ~claimed_by_other)
    ).all()
    if not entry_ids:
        return
    entries = WaitlistInvitation.entry_id.in_(entry_ids)
    invitation_ids = db.select(WaitlistInvitation.id).where(entries)
    storage.execute(
        db.delete(InvitationEmailOutbox).where(InvitationEmailOutbox.invitation_id.in_(invitation_ids))
    )
    storage.execute(db.delete(WaitlistInvitation).where(entries))
    storage.execute(db.delete(WaitlistOperatorEmailOutbox).where(WaitlistOperatorEmailOutbox.entry_id.in_(entry_ids)))
    storage.execute(db.delete(WaitlistEntry).where(WaitlistEntry.id.in_(entry_ids)))


def dispatch(limit):
    """Attempt pending mail once. A lost receipt remains available for review."""
    transport = get_email_transport()
    if transport is None:
        raise InvitationRefused("Email transport is disabled")

    counts = {"sent": 0, "uncertain": 0, "cancelled": 0}
    origin = current_app.config["PUBLIC_ORIGIN"].rstrip("/")
    _dispatch_operator_digests(limit, transport, counts)
    _dispatch_invitations(limit, origin, transport, counts)
    if counts["uncertain"]:
        report_blocking_incident(BlockingIncident.WAITLIST_UNAVAILABLE)
    return counts


def _dispatch_operator_digests(limit, transport, counts):
    """Send each operator one notice covering up to ``limit`` new entries, in entry order."""
    outbox = WaitlistOperatorEmailOutbox
    pending = (
        db.select(outbox.id)
        .where(outbox.status == "pending")
        .order_by(outbox.updated_at, outbox.entry_id)
        .limit(limit)
    )
    claimed = db.session.execute(
        db.update(outbox)
        .where(outbox.id.in_(pending), outbox.status == "pending")
        .values(status="sending", updated_at=now_utc())
        .returning(outbox.recipient, outbox.entry_id, outbox.id)
    ).all()
    if not claimed:
        return
    db.session.commit()
    digests = {}
    for recipient, entry_id, row_id in sorted(tuple(row) for row in claimed):
        digests.setdefault(recipient, []).append((entry_id, row_id))
    for recipient, notices in digests.items():
        first_entry, first_row = notices[0]
        message = EmailMessage(
            recipient=recipient,
            subject="New raccoon.fm waitlist entries",
            body=(
                f"New waitlist entries ready for review: {len(notices)}. "
                f"Run flask waitlist review --after {first_entry - 1} to see them."
            ),
            delivery_id=f"raccoon-waitlist-{first_row}",
        )
        status = _send(transport, message)
        counts[_record_outcome(outbox, outbox.id, [row_id for _, row_id in notices], status)] += 1


def _dispatch_invitations(limit, origin, transport, counts):
    outbox = InvitationEmailOutbox
    pending = db.session.scalars(
        db.select(outbox.invitation_id)
        .where(outbox.status == "pending")
        .order_by(outbox.updated_at, outbox.invitation_id)
        .limit(limit)
    ).all()
    if pending and not origin:
        raise InvitationRefused("PUBLIC_ORIGIN is required to dispatch invitations")
    for invitation_id in pending:
        claimed = db.session.execute(
            db.update(outbox)
            .where(outbox.invitation_id == invitation_id, outbox.status == "pending")
            .values(status="sending", updated_at=now_utc())
        ).rowcount
        db.session.commit()
        if claimed:
            counts[_deliver(invitation_id, origin, transport)] += 1


def _deliver(invitation_id, origin, transport):
    # Recheck after the durable dispatch marker. Holding the entry lock
    # through transport keeps resend and erasure ordered with this attempt.
    entry_id = db.select(WaitlistInvitation.entry_id).where(WaitlistInvitation.id == invitation_id).scalar_subquery()
    if not _lock_entry(entry_id):
        db.session.rollback()
        return "cancelled"

    message = _invitation_email(invitation_id, origin)
    status = "cancelled" if message is None else _send(transport, message)
    return _record_outcome(InvitationEmailOutbox, InvitationEmailOutbox.invitation_id, [invitation_id], status)


def _send(transport, message):
    try:
        transport(message)
    except Exception:
        current_app.logger.warning("Waitlist email delivery outcome is uncertain")
        return "uncertain"
    return "sent"


def _record_outcome(model, key, row_ids, status):
    """Write a delivery outcome to the rows the dispatch claimed; a send whose receipt is lost is uncertain."""
    try:
        db.session.execute(
            db.update(model)
            .where(key.in_(row_ids), model.status == "sending")
            .values(status=status, updated_at=now_utc())
        )
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        if status == "cancelled":
            raise
        # The committed "sending" claim survives a failed receipt write and
        # stays out of future dispatches while the operator reconciles it.
        current_app.logger.warning("Waitlist email receipt could not be recorded")
        return "uncertain"
    return status


def _invitation_email(invitation_id, origin):
    invitation = db.session.get(WaitlistInvitation, invitation_id)
    if not _live(invitation, now_utc()):
        return None
    entry = db.session.get(WaitlistEntry, invitation.entry_id)
    url = f"{origin}/invite#token={_signer().dumps(invitation_id)}"
    return EmailMessage(
        recipient=entry.email,
        subject="You’re in! Set up your raccoon.fm workspace",
        body=(
            f"Your spot on raccoon.fm is ready. Open this one-time link and sign in with Google as {entry.email}."
            f"\n\n{url}\n\n"
            f"If this address is a Gmail or Google Workspace mailbox, you can also sign in directly at {origin}/signin."
            "\n\nIf you weren’t expecting this invitation, you can ignore it. Your workspace starts at sign-in.\n"
        ),
        delivery_id=f"raccoon-invite-{invitation_id}",
    )
