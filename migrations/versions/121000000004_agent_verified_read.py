"""Add the time of an agent grant's first successful workspace read."""

import sqlalchemy as sa
from alembic import op

revision = "121000000004"
down_revision = "123000000013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("agent_grants", sa.Column("verified_read_at", sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column("agent_grants", "verified_read_at")
