"""Normalized, duplicate-safe waitlist intake."""

import re
import secrets
from datetime import datetime, timezone

from flask import current_app
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from raccoon.models.db import User, WaitlistEntry, WaitlistOperatorEmailOutbox, db

_LOCAL = re.compile(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def normalize_email(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    email = value.strip().lower()
    local, _, domain = email.partition("@")
    labels = domain.split(".")
    if (
        len(email) <= 254
        and len(local) <= 64
        and _LOCAL.fullmatch(local)
        and len(labels) >= 2
        and all(_LABEL.fullmatch(label) for label in labels)
    ):
        return email
    return None


def verified_google_email(identity, *, require_mailbox_authority=True):
    """Return the verified address when Google, or a separate mailbox proof, attests ownership."""
    email = normalize_email(identity.email) if identity.email_verified is True else None
    if not email or not require_mailbox_authority:
        return email
    if email.endswith("@gmail.com") or (identity.hosted_domain or "").strip():
        return email
    return None


def entry_insert(email, now, *, created_by_operator=False):
    insert = postgres_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    return insert(WaitlistEntry).values(email=email, created_at=now, created_by_operator=created_by_operator)


def signed_up(email):
    """A verified Gmail profile identifies a Google-owned mailbox."""
    normalized = db.func.lower(db.func.trim(User.email))
    return (
        db.select(User.id)
        .where(
            User.is_active.is_(True),
            User.email_verified.is_(True),
            normalized.like("%@gmail.com"),
            normalized == email,
        )
        .exists()
    )


def join(email):
    now = datetime.now(timezone.utc)
    configured = current_app.config["WAITLIST_OPERATOR_EMAIL"]
    recipient = normalize_email(configured)
    if configured and not recipient:
        current_app.logger.warning("Waitlist operator email configuration is invalid")
    statement = entry_insert(email, now).on_conflict_do_nothing(index_elements=[WaitlistEntry.email])
    entry_id = db.session.scalar(statement.returning(WaitlistEntry.id))
    if recipient and entry_id is not None:
        db.session.add(
            WaitlistOperatorEmailOutbox(
                id=secrets.token_hex(16), entry_id=entry_id, recipient=recipient, status="pending", updated_at=now
            )
        )
    if entry_id is None:
        # A recipient can still join publicly after an operator has admitted them.
        # Record the request on the same row without sending a new operator notice.
        db.session.execute(
            db.update(WaitlistEntry)
            .where(
                WaitlistEntry.email == email,
                WaitlistEntry.created_by_operator.is_(True),
                WaitlistEntry.joined_at.is_(None),
            )
            .values(joined_at=now)
        )
    db.session.commit()
    return entry_id
