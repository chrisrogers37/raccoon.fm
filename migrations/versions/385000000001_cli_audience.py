"""Separate owner device grants and history from agent connections."""

import sqlalchemy as sa
from alembic import op

revision = "385000000001"
down_revision = "c85ca8307c16"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("agent_grants", "agent_history"):
        op.add_column(table, sa.Column("audience", sa.String(8), nullable=False, server_default="mcp"))


def downgrade():
    # Older readers cannot distinguish the audiences. End CLI access, including
    # unexchanged codes, without relying on SQLite foreign key enforcement.
    cli = "SELECT id FROM agent_grants WHERE audience = 'cli'"
    op.execute(f"DELETE FROM agent_previews WHERE grant_id IN ({cli})")
    op.execute(f"DELETE FROM agent_credentials WHERE grant_id IN ({cli})")
    op.execute("DELETE FROM agent_oauth_artifacts WHERE client_id = 'raccoon-cli'")
    op.execute("DELETE FROM agent_grants WHERE audience = 'cli'")
    op.execute("DELETE FROM agent_history WHERE audience = 'cli'")
    for table in ("agent_grants", "agent_history"):
        op.drop_column(table, "audience")
