"""One sparse projector input per authoritative scheduled execution or final skip."""

from raccoon.models.db import UTCDateTime, db


class RoutineSlotFact(db.Model):
    __tablename__ = "routine_slot_facts"
    id = db.Column(db.Integer, db.ForeignKey("job_executions.id", ondelete="CASCADE"), primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    schedule_id = db.Column(db.Integer, nullable=False)
    due = db.Column(UTCDateTime, nullable=False)
    next_due = db.Column(UTCDateTime)
    cadence = db.Column(db.String(64))
    accepted = db.Column(db.Boolean, nullable=False)
    outcome = db.Column(db.String(24), nullable=False)
    reason = db.Column(db.String(64))
    blocker = db.Column(db.Integer)
    recovery_execution_id = db.Column(db.Integer)
    observed_at = db.Column(UTCDateTime, nullable=False)
    historical = db.Column(db.Boolean, nullable=False)
    email_enabled = db.Column(db.Boolean, nullable=False, server_default=db.false())
    pending = db.Column(db.Boolean, nullable=False)

    __table_args__ = (
        db.Index("ix_routine_slot_due", "workspace_id", "schedule_id", "due"),
        db.Index("ix_routine_slot_next", "workspace_id", "schedule_id", "next_due"),
        db.Index("ix_routine_slot_pending", "id", postgresql_where=pending.is_(True),
                 sqlite_where=pending.is_(True)),
    )
