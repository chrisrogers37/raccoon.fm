"""Durable admission and grant controls for a workspace."""

from raccoon.models.db import UTCDateTime, db


class WorkspaceControl(db.Model):
    __tablename__ = "workspace_controls"

    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), primary_key=True)
    state = db.Column(db.String(20), nullable=False)
    generation = db.Column(db.Integer, nullable=False)
    changed_at = db.Column(UTCDateTime, nullable=False)
    cancel_queued_before = db.Column(UTCDateTime, nullable=True)

    __table_args__ = (
        db.CheckConstraint(
            "state IN ('active', 'paused', 'disconnected', 'withdrawn')",
            name="ck_workspace_controls_state",
        ),
    )
