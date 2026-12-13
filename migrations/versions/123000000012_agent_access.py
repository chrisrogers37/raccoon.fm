"""Add workspace agent access: the owner's switch, grants, credential digests and history."""

import sqlalchemy as sa
from alembic import op

revision = "123000000012"
down_revision = "121000000002"
branch_labels = None
depends_on = None


def upgrade():
    workspace = sa.ForeignKey("workspaces.id", ondelete="CASCADE")
    op.create_table(
        "agent_workspace_access",
        sa.Column("workspace_id", sa.Integer(), workspace, primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "agent_grants",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("ref", sa.String(22), nullable=False, unique=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("label", sa.String(40), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("token_class", sa.String(10), nullable=False),
        sa.Column("state", sa.String(10), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("end_reason", sa.String(20)),
        sa.CheckConstraint("state IN ('active', 'revoked')", name="ck_agent_grants_state"),
        sa.CheckConstraint("scope IN ('workspace:read')", name="ck_agent_grants_scope"),
        sa.CheckConstraint("token_class IN ('manual')", name="ck_agent_grants_token_class"),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_agent_grants_workspace", "agent_grants", ["workspace_id", "id"])
    op.create_index("ix_agent_grants_ended_at", "agent_grants", ["ended_at"])
    op.create_table(
        "agent_credentials",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("grant_id", sa.Integer(), sa.ForeignKey("agent_grants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("token_class", sa.String(10), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_agent_credentials_grant", "agent_credentials", ["grant_id"])
    op.create_table(
        "agent_history",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("workspace_id", sa.Integer(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("grant_ref", sa.String(22)),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("tool", sa.String(40)),
        sa.Column("result_class", sa.String(20)),
        sa.Column("duration_ms", sa.Integer()),
        sa.Column("run_ref", sa.String(32)),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_agent_history_workspace", "agent_history", ["workspace_id", "id"])
    op.create_index("ix_agent_history_occurred_at", "agent_history", ["occurred_at"])


def downgrade():
    op.drop_table("agent_history")
    op.drop_table("agent_credentials")
    op.drop_table("agent_grants")
    op.drop_table("agent_workspace_access")
