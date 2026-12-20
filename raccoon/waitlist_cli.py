"""Operator access to waitlist records."""

import click
from sqlalchemy.exc import SQLAlchemyError

from raccoon.models.db import InvitationEmailOutbox, WaitlistEntry, WaitlistInvitation, WaitlistOperatorEmailOutbox, db
from raccoon.services import invitations
from raccoon.services.email_delivery import EmailTransportError

REVIEW_ATTEMPT_LIMIT = 5


def _attempt_fields(entry_id, delivery_status, attempt_offset):
    query = (
        db.select(WaitlistInvitation, InvitationEmailOutbox.status, InvitationEmailOutbox.updated_at)
        .join(InvitationEmailOutbox)
        .where(WaitlistInvitation.entry_id == entry_id)
        .order_by(WaitlistInvitation.expires_at.desc(), WaitlistInvitation.id)
        .offset(attempt_offset)
        .limit(REVIEW_ATTEMPT_LIMIT + 1)
    )
    if delivery_status:
        query = query.where(InvitationEmailOutbox.status == delivery_status)
    rows = db.session.execute(query).all()
    now = invitations.now_utc()
    fields = []
    for invitation, delivery, updated_at in rows[:REVIEW_ATTEMPT_LIMIT]:
        status = invitations.invitation_state(invitation, now)
        fields.append(f"{status}/{delivery} {invitation.id} {updated_at.isoformat()}")
    if len(rows) > REVIEW_ATTEMPT_LIMIT:
        fields.append(f"more attempts: --entry {entry_id} --attempt-offset {attempt_offset + REVIEW_ATTEMPT_LIMIT}")
    return fields


def register_waitlist_cli(app):
    @app.cli.group("waitlist")
    def waitlist_group():
        """Review and admit waitlist entries, and dispatch invitation mail."""

    @waitlist_group.command("review")
    @click.option("--after", type=click.IntRange(min=0), default=0)
    @click.option("--limit", type=click.IntRange(1, 500), default=50)
    @click.option("--entry", type=click.IntRange(min=1), help="Inspect one waitlist entry.")
    @click.option("--delivery", type=click.Choice(("pending", "sending", "sent", "uncertain", "cancelled")))
    @click.option("--attempt-offset", type=click.IntRange(min=0), default=0, help="Skip matching attempts.")
    def review(after, limit, entry, delivery, attempt_offset):
        """List entries and up to five invitation attempts per entry."""
        if entry is None and (delivery is not None or attempt_offset):
            raise click.UsageError("--delivery and --attempt-offset require --entry")
        query = db.select(WaitlistEntry, WaitlistOperatorEmailOutbox.status).outerjoin(
            WaitlistOperatorEmailOutbox, WaitlistOperatorEmailOutbox.entry_id == WaitlistEntry.id
        )
        if entry is not None:
            query = query.where(WaitlistEntry.id == entry)
        else:
            query = query.where(WaitlistEntry.id > after).order_by(WaitlistEntry.id).limit(limit)
        for row, notice in db.session.execute(query).all():
            fields = [str(row.id), row.created_at.isoformat(), row.email]
            if notice:
                fields.append(f"operator/{notice}")
            fields.extend(_attempt_fields(row.id, delivery, attempt_offset))
            click.echo("\t".join(fields))

    def queue(issue):
        try:
            issued = issue()
        except invitations.InvitationRefused as error:
            raise click.ClickException(str(error)) from None
        except SQLAlchemyError:
            raise click.ClickException("Invitation write failed") from None
        click.echo(f"Invitations queued: {len(issued)}.")

    @waitlist_group.command("admit")
    @click.argument("entry_ids", nargs=-1, required=True, type=click.IntRange(min=1))
    def admit(entry_ids):
        """Queue first invitations for up to 10 explicit entry IDs atomically."""
        queue(lambda: invitations.admit_batch(entry_ids))

    @waitlist_group.command("resend")
    @click.argument("entry_id", type=click.IntRange(min=1))
    def resend(entry_id):
        """Revoke the old link and queue a replacement invitation."""
        queue(lambda: [invitations.issue(entry_id, resend=True)])

    @waitlist_group.command("dispatch")
    @click.option("--limit", type=click.IntRange(1, 100), default=10)
    def dispatch(limit):
        """Deliver up to LIMIT invitations and one notice per operator covering up to LIMIT new entries."""
        try:
            counts = invitations.dispatch(limit)
        except (invitations.InvitationRefused, EmailTransportError) as error:
            raise click.ClickException(str(error)) from None
        except SQLAlchemyError:
            db.session.rollback()
            raise click.ClickException("Invitation dispatch database operation failed") from None
        click.echo(" ".join(f"{status}={count}" for status, count in counts.items()))
        if counts["uncertain"]:
            raise click.ClickException("Review uncertain deliveries before taking further action.")
