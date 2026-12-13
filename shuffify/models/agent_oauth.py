"""Keyed digests for agent OAuth codes, refresh tokens and pending request decisions."""

from shuffify.models.db import UTCDateTime, db


class AgentOAuthArtifact(db.Model):
    """One authorization code, refresh token or decision marker.

    A decision marker lives until its browser request expires. A code gets its grant at exchange.
    A used refresh token stays until its grant is pruned, so presenting it again is recognised as reuse.
    """

    __tablename__ = "agent_oauth_artifacts"
    __table_args__ = (
        db.Index("ix_agent_oauth_artifacts_grant", "grant_id"),
        db.Index("ix_agent_oauth_artifacts_expires_at", "expires_at"),
        db.CheckConstraint("kind IN ('code', 'refresh', 'decision')", name="ck_agent_oauth_artifacts_kind"),
    )

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(8), nullable=False)
    digest = db.Column(db.String(64), nullable=False, unique=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    grant_id = db.Column(db.Integer, db.ForeignKey("agent_grants.id", ondelete="CASCADE"))
    client_id = db.Column(db.String(120), nullable=False)
    # Code only: what the exchange must match, and the grant the owner chose to replace.
    redirect_uri = db.Column(db.String(200))
    challenge = db.Column(db.String(64))
    replace_ref = db.Column(db.String(22))
    created_at = db.Column(UTCDateTime, nullable=False)
    expires_at = db.Column(UTCDateTime, nullable=False)
    used_at = db.Column(UTCDateTime)
