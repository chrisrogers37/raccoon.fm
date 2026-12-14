"""Approved routine dependency graphs: immutable receipts, runs and per-node outcomes."""

from shuffify.models.db import UTCDateTime, db


class RoutineGraph(db.Model):
    """One approved graph revision. Rows are never updated, so each row is a revision."""

    __tablename__ = "routine_graphs"
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    workspace_id = db.Column(
        db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE", name="fk_routine_graphs_workspace_id"),
        nullable=False,
    )
    request_key = db.Column(db.String(128), nullable=False)
    digest = db.Column(db.String(64), nullable=False)
    plan = db.Column(db.JSON, nullable=False)
    anchor_id = db.Column(db.Integer, nullable=False)
    accepted_at = db.Column(UTCDateTime, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("workspace_id", "request_key", name="uq_routine_graphs_request"),
    )


class RoutineGraphMember(db.Model):
    """A schedule admitted to a graph; one schedule belongs to at most one graph."""

    __tablename__ = "routine_graph_members"
    graph_id = db.Column(
        db.Integer, db.ForeignKey("routine_graphs.id", ondelete="CASCADE", name="fk_routine_graph_members_graph_id"),
        primary_key=True,
    )
    node_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    schedule_id = db.Column(
        db.Integer, db.ForeignKey("schedules.id", ondelete="CASCADE", name="fk_routine_graph_members_schedule_id"),
        nullable=False,
    )
    schedule_created_at = db.Column(UTCDateTime, nullable=False)
    revision = db.Column(db.String(64), nullable=False)

    __table_args__ = (
        db.UniqueConstraint("schedule_id", name="uq_routine_graph_members_schedule"),
    )


class RoutineGraphRun(db.Model):
    """One graph execution for a scheduled instant."""

    __tablename__ = "routine_graph_runs"
    id = db.Column(db.Integer, primary_key=True)
    graph_id = db.Column(
        db.Integer, db.ForeignKey("routine_graphs.id", ondelete="CASCADE", name="fk_routine_graph_runs_graph_id"),
        nullable=False,
    )
    scheduled_for = db.Column(UTCDateTime, nullable=False)
    state = db.Column(db.String(16), nullable=False)  # running, succeeded, blocked
    seq = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        db.UniqueConstraint("graph_id", "scheduled_for", name="uq_routine_graph_runs_slot"),
        db.Index(
            "ix_routine_graph_runs_active", "state", "id",
            postgresql_where=db.text("state = 'running'"), sqlite_where=db.text("state = 'running'"),
        ),
    )


class RoutineGraphNodeRun(db.Model):
    """A node's outcome in one run. operation_id deliberately has no FK so job retention cannot erase it."""

    __tablename__ = "routine_graph_node_runs"
    run_id = db.Column(
        db.Integer,
        db.ForeignKey("routine_graph_runs.id", ondelete="CASCADE", name="fk_routine_graph_node_runs_run_id"),
        primary_key=True,
    )
    node_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    operation_id = db.Column(db.Integer, nullable=True)
    admitted_seq = db.Column(db.Integer, nullable=True)
    verified_seq = db.Column(db.Integer, nullable=True)
    state = db.Column(db.String(24), nullable=False, default="waiting", server_default="waiting")
    reason = db.Column(db.String(64), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("operation_id", name="uq_routine_graph_node_runs_operation"),
    )
