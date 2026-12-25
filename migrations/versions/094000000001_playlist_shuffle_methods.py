"""Remember a shuffle method and its options for each playlist."""

import sqlalchemy as sa
from alembic import op

revision = "094000000001"
down_revision = "385000000002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "playlist_shuffle_methods",
        sa.Column("workspace_id", sa.Integer(), primary_key=True),
        sa.Column("spotify_playlist_id", sa.String(255), primary_key=True),
        sa.Column("algorithm", sa.String(64), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            ondelete="CASCADE", name="fk_playlist_shuffle_methods_workspace_id",
        ),
    )


def downgrade():
    op.drop_table("playlist_shuffle_methods")
