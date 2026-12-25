"""Keep what the raccoon's conversations cost in each month."""

import sqlalchemy as sa
from alembic import op

revision = "c4a700000001"
down_revision = "094000000001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_spend",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("workspace_id", sa.Integer()),
        sa.Column("micros", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], ondelete="SET NULL", name="fk_chat_spend_workspace_id",
        ),
        sa.UniqueConstraint("month", "workspace_id", name="uq_chat_spend_month_workspace"),
        sa.CheckConstraint("micros >= 0", name="ck_chat_spend_micros"),
    )


def downgrade():
    op.drop_table("chat_spend")
