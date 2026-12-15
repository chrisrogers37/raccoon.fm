"""Keep versioned song references beside each saved Workshop order."""

import sqlalchemy as sa
from alembic import op

revision = "ae35f178db91"
down_revision = "121000000009"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workshop_sessions", sa.Column("draft_write_id", sa.String(36), nullable=True))
    op.add_column("workshop_sessions", sa.Column("occurrence_map", sa.JSON(none_as_null=True), nullable=True))


def downgrade():
    op.drop_column("workshop_sessions", "draft_write_id")
    op.drop_column("workshop_sessions", "occurrence_map")
