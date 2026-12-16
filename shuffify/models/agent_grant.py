"""Workspace agent access: the owner's switch, grants, their credential digests and history."""

from shuffify.models.db import UTCDateTime, db


class AgentWorkspaceAccess(db.Model):
    """Whether the workspace owner allows agent grants. No row means off."""

    __tablename__ = "agent_workspace_access"

    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    enabled = db.Column(db.Boolean, nullable=False)
    changed_at = db.Column(UTCDateTime, nullable=False)


class AgentGrant(db.Model):
    """One grant for one workspace. ``ref`` is the only identifier an owner or client sees."""

    __tablename__ = "agent_grants"
    __table_args__ = (
        db.Index("ix_agent_grants_workspace", "workspace_id", "id"),
        db.Index("ix_agent_grants_ended_at", "ended_at"),
        db.CheckConstraint("state IN ('active', 'revoked')", name="ck_agent_grants_state"),
        db.CheckConstraint("scope IN ('workspace:read')", name="ck_agent_grants_scope"),
        db.CheckConstraint("token_class IN ('manual', 'oauth')", name="ck_agent_grants_token_class"),
        {"sqlite_autoincrement": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    ref = db.Column(db.String(22), nullable=False, unique=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    label = db.Column(db.String(40), nullable=False)
    scope = db.Column(db.String(20), nullable=False)
    token_class = db.Column(db.String(10), nullable=False)
    # Existing grants, including manual tokens, are only valid for MCP.
    audience = db.Column(db.String(8), nullable=False, default="mcp", server_default="mcp")
    state = db.Column(db.String(10), nullable=False)
    # A credential is current only while its generation is the grant's.
    generation = db.Column(db.Integer, nullable=False)
    # Owner permission is independent of OAuth scope and credential issuance.
    write_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    write_version = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    created_at = db.Column(UTCDateTime, nullable=False)
    expires_at = db.Column(UTCDateTime, nullable=False)
    last_used_at = db.Column(UTCDateTime)
    # First successful workspace read under the current credential generation. Protocol calls do not set it.
    verified_read_at = db.Column(UTCDateTime)
    ended_at = db.Column(UTCDateTime)
    end_reason = db.Column(db.String(20))


class AgentCredential(db.Model):
    """The keyed digest of one bearer token. The token itself is never stored."""

    __tablename__ = "agent_credentials"
    __table_args__ = (db.Index("ix_agent_credentials_grant", "grant_id"),)

    id = db.Column(db.Integer, primary_key=True)
    grant_id = db.Column(db.Integer, db.ForeignKey("agent_grants.id", ondelete="CASCADE"), nullable=False)
    generation = db.Column(db.Integer, nullable=False)
    token_class = db.Column(db.String(10), nullable=False)
    digest = db.Column(db.String(64), nullable=False, unique=True)
    created_at = db.Column(UTCDateTime, nullable=False)
    expires_at = db.Column(UTCDateTime, nullable=False)


class AgentHistory(db.Model):
    """Owner-only lifecycle events and sanitized calls. Never a credential, token or request content."""

    __tablename__ = "agent_history"
    __table_args__ = (
        db.Index("ix_agent_history_workspace", "workspace_id", "id"),
        db.Index("ix_agent_history_occurred_at", "occurred_at"),
        {"sqlite_autoincrement": True},
    )

    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    # Kept as a plain reference so history outlives the grant row.
    grant_ref = db.Column(db.String(22))
    audience = db.Column(db.String(8), nullable=False, default="mcp", server_default="mcp")
    occurred_at = db.Column(UTCDateTime, nullable=False)
    kind = db.Column(db.String(20), nullable=False)
    tool = db.Column(db.String(40))
    result_class = db.Column(db.String(20))
    duration_ms = db.Column(db.Integer)
    run_ref = db.Column(db.String(32))
