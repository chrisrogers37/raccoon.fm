"""Keep the reviewed intent and its one result on the connection."""

import sqlalchemy as sa
from alembic import op

revision = "121000000009"
down_revision = "121000000008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "agent_previews",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("grant_id", sa.Integer(), sa.ForeignKey("agent_grants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("write_version", sa.Integer(), nullable=False),
        sa.Column("tool", sa.String(40), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("plan", sa.LargeBinary()),
        sa.Column("receipt", sa.JSON()),
    )
    for field in ("grant_id", "expires_at"):
        op.create_index(f"ix_agent_previews_{field}", "agent_previews", [field])


def downgrade():
    op.drop_table("agent_previews")
