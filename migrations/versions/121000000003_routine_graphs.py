"""Persist approved routine dependency graphs, their runs and per-node outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "121000000003"
down_revision = "121000000005"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "routine_graphs",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("workspace_id", sa.Integer, nullable=False),
        sa.Column("request_key", sa.String(128), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("plan", sa.JSON, nullable=False),
        sa.Column("anchor_id", sa.Integer, nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"],
            name="fk_routine_graphs_workspace_id", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("workspace_id", "request_key", name="uq_routine_graphs_request"),
    )
    op.create_table(
        "routine_graph_members",
        sa.Column("graph_id", sa.Integer, nullable=False),
        sa.Column("node_id", sa.Integer, nullable=False, autoincrement=False),
        sa.Column("schedule_id", sa.Integer, nullable=False),
        sa.Column("schedule_created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revision", sa.String(64), nullable=False),
        sa.PrimaryKeyConstraint("graph_id", "node_id"),
        sa.ForeignKeyConstraint(
            ["graph_id"], ["routine_graphs.id"],
            name="fk_routine_graph_members_graph_id", ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["schedule_id"], ["schedules.id"],
            name="fk_routine_graph_members_schedule_id", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("schedule_id", name="uq_routine_graph_members_schedule"),
    )
    op.create_table(
        "routine_graph_runs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("graph_id", sa.Integer, nullable=False),
        sa.Column("scheduled_for", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False, server_default="0"),
        sa.ForeignKeyConstraint(
            ["graph_id"], ["routine_graphs.id"],
            name="fk_routine_graph_runs_graph_id", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("graph_id", "scheduled_for", name="uq_routine_graph_runs_slot"),
    )
    op.create_index(
        "ix_routine_graph_runs_active", "routine_graph_runs", ["state", "id"],
        postgresql_where=sa.text("state = 'running'"), sqlite_where=sa.text("state = 'running'"),
    )
    op.create_table(
        "routine_graph_node_runs",
        sa.Column("run_id", sa.Integer, nullable=False),
        sa.Column("node_id", sa.Integer, nullable=False, autoincrement=False),
        sa.Column("operation_id", sa.Integer, nullable=True),
        sa.Column("admitted_seq", sa.Integer, nullable=True),
        sa.Column("verified_seq", sa.Integer, nullable=True),
        sa.Column("state", sa.String(24), nullable=False, server_default="waiting"),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.PrimaryKeyConstraint("run_id", "node_id"),
        sa.ForeignKeyConstraint(
            ["run_id"], ["routine_graph_runs.id"],
            name="fk_routine_graph_node_runs_run_id", ondelete="CASCADE",
        ),
        sa.UniqueConstraint("operation_id", name="uq_routine_graph_node_runs_operation"),
    )


def downgrade():
    # Fail closed before any DDL: dropping these tables would discard approved timer
    # replacements, run history and receipt identity, and independent timers could restart.
    bind = op.get_bind()
    # Serialize writers before the check so an approval cannot commit between it and the
    # drops: PostgreSQL blocks them on the table lock until this transaction ends; SQLite
    # takes its write lock with a DML that matches no rows.
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("LOCK TABLE routine_graphs IN ACCESS EXCLUSIVE MODE"))
    else:
        bind.execute(sa.text("DELETE FROM routine_graphs WHERE 0"))
    if bind.execute(sa.text("SELECT 1 FROM routine_graphs LIMIT 1")).first():
        raise RuntimeError(
            "Refusing to downgrade: routine_graphs holds approved graph(s) whose "
            "timer replacements, run history and receipts would be lost. Keep this schema in place."
        )
    op.drop_table("routine_graph_node_runs")
    op.drop_index("ix_routine_graph_runs_active", table_name="routine_graph_runs")
    op.drop_table("routine_graph_runs")
    op.drop_table("routine_graph_members")
    op.drop_table("routine_graphs")
