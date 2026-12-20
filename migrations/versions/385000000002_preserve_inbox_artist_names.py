"""Preserve structured Inbox artist names alongside existing display labels."""

import sqlalchemy as sa
from alembic import op

revision = "385000000002"
down_revision = "385000000001"
branch_labels = None
depends_on = None


def upgrade():
    # Existing labels cannot distinguish artist boundaries from commas in names.
    op.add_column("pending_raid_tracks", sa.Column("track_artist_names", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("pending_raid_tracks", "track_artist_names")
