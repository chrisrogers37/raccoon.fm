"""Check saved draft revisions and retain idempotent write outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "c85ca8307c16"
down_revision = "ae35f178db91"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workshop_sessions", sa.Column("revision", sa.String(36), nullable=True))
    op.create_table(
        "workshop_draft_writes",
        sa.Column("workspace_id", sa.Integer(), primary_key=True),
        sa.Column("write_id", sa.String(36), primary_key=True),
        sa.Column("playlist_id", sa.String(255), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            ondelete="CASCADE", name="fk_workshop_draft_writes_workspace_id",
        ),
    )


def downgrade():
    op.drop_table("workshop_draft_writes")
    op.drop_column("workshop_sessions", "revision")
