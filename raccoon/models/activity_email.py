"""The owner's workspace-scoped Activity email settings."""

from raccoon.models.db import UTCDateTime, db

UNSUBMITTED = ("pending", "retryable")


def activity_email_available(config):
    """The API and worker share a backend name; only the worker owns delivery credentials."""
    return config.get("EMAIL_TRANSPORT_BACKEND") in {"smtp", "resend"} or callable(config.get("EMAIL_TRANSPORT"))


class ActivityEmailRecipient(db.Model):
    __tablename__ = "activity_email_recipients"
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    version = db.Column(db.Integer, nullable=False)
    effective_at = db.Column(UTCDateTime, nullable=False)
    alternate = db.Column(db.String(254))
    pending = db.Column(db.String(254))
    # While pending, a missing digest queues the worker. A digest fences its one submission.
    challenge_digest = db.Column(db.String(64))
    expires_at = db.Column(UTCDateTime)
    issuance_started_at = db.Column(UTCDateTime)
    issuance_count = db.Column(db.Integer, nullable=False, default=0)


class ActivityEmailPreference(db.Model):
    __tablename__ = "activity_email_preferences"
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    activity_type = db.Column(db.String(50), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False)
    version = db.Column(db.Integer, nullable=False)
    effective_at = db.Column(UTCDateTime, nullable=False)


class ActivityEmailDelivery(db.Model):
    """One address-free delivery record per scoped feed event for the email channel."""

    __tablename__ = "activity_email_deliveries"
    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    event_id = db.Column(db.Integer, nullable=False)
    activity_type = db.Column(db.String(50), nullable=False)
    recipient_version = db.Column(db.Integer, nullable=False)
    preference_version = db.Column(db.Integer, nullable=False)
    delivery_key = db.Column(db.String(64), nullable=False)
    request_hash = db.Column(db.String(64), nullable=False)
    state = db.Column(db.String(12), nullable=False)
    attempts = db.Column(db.Integer, nullable=False)
    created_at = db.Column(UTCDateTime, nullable=False)
    available_at = db.Column(UTCDateTime, nullable=False)
    submitted_at = db.Column(UTCDateTime)
    accepted_at = db.Column(UTCDateTime)
    provider = db.Column(db.String(24))
    provider_receipt = db.Column(db.String(128))

    __table_args__ = (
        db.UniqueConstraint("delivery_key", name="uq_activity_email_delivery_key"),
        db.UniqueConstraint("workspace_id", "event_id", name="uq_activity_email_event"),
        db.ForeignKeyConstraint(["workspace_id", "event_id"], ["workspace_feed_events.workspace_id",
                                "workspace_feed_events.id"], name="fk_activity_email_own_event", ondelete="CASCADE"),
        db.CheckConstraint("state IN ('pending','retryable','unknown','accepted','canceled','refused')",
                           name="ck_activity_email_state"),
        db.Index("ix_activity_email_work", "state", "available_at", "id"),
    )
