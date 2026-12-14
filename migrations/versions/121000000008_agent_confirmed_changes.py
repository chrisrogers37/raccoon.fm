"""Add owner-controlled permission for an agent connection to make confirmed changes."""

import sqlalchemy as sa
from alembic import op

revision = "121000000008"
down_revision = "121000000003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_grants", sa.Column("write_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("agent_grants", sa.Column("write_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    op.drop_column("agent_grants", "write_version")
    op.drop_column("agent_grants", "write_enabled")
