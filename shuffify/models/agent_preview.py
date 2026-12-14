"""Short-lived confirmed changes, isolated by connection and permission revision."""

from shuffify.models.db import UTCDateTime, db


class AgentPreview(db.Model):
    __tablename__ = "agent_previews"

    digest = db.Column(db.String(64), primary_key=True)
    grant_id = db.Column(db.Integer, db.ForeignKey("agent_grants.id", ondelete="CASCADE"), nullable=False, index=True)
    generation = db.Column(db.Integer, nullable=False)
    write_version = db.Column(db.Integer, nullable=False)
    tool = db.Column(db.String(40), nullable=False)
    expires_at = db.Column(UTCDateTime, nullable=False, index=True)
    # Applying or cancelling replaces the private plan with a replayable, content-free receipt.
    plan = db.Column(db.LargeBinary)
    receipt = db.Column(db.JSON)
