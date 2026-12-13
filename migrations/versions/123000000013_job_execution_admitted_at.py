"""Record when the queue accepted each operation, so recent-activity order survives the worker's claim."""

import sqlalchemy as sa
from alembic import op

revision = "123000000013"
down_revision = "123000000012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("job_executions", sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=True))
    # A queued row's started_at is still its admission time. Older rows keep NULL and read as started_at.
    op.execute("UPDATE job_executions SET admitted_at = started_at WHERE kind IS NOT NULL AND state = 'queued'")


def downgrade():
    op.drop_column("job_executions", "admitted_at")
