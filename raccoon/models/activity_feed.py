"""Sparse owner Activity index. A root is a feed entry; children are its transitions."""

import logging

from flask import current_app, has_app_context
from sqlalchemy import and_, case, event, inspect, or_, select
from sqlalchemy.dialects import postgresql, sqlite

from raccoon.enums import ActivityType
from raccoon.models.activity_email import ActivityEmailDelivery, activity_email_available
from raccoon.models.db import ActivityLog, JobExecution, SpotifyGrantErasure, UTCDateTime, db
from raccoon.models.routine_slot_fact import RoutineSlotFact


class WorkspaceFeedEvent(db.Model):
    __tablename__ = "workspace_feed_events"
    id = db.Column(db.Integer, primary_key=True)
    workspace_id = db.Column(db.Integer, db.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False)
    source_kind = db.Column(db.String(24), nullable=False)
    source_id = db.Column(db.String(120), nullable=False)
    transition = db.Column(db.String(40), nullable=False)
    type = db.Column(db.String(50), nullable=False)
    occurred_at = db.Column(UTCDateTime, nullable=False)
    root_id = db.Column(db.Integer)
    state = db.Column(db.String(12))
    # Local entries contain only authored account/repair facts, even after withdrawal.
    local_only = db.Column(db.Boolean, nullable=False, default=False)
    historical = db.Column(db.Boolean, nullable=False, default=False)
    email_pending = db.Column(db.Boolean, nullable=False, server_default=db.false())
    activity_id = db.Column(db.Integer, db.ForeignKey("activity_log.id", ondelete="CASCADE"), index=True)
    summary_activity_id = db.Column(db.Integer, db.ForeignKey("activity_log.id", ondelete="SET NULL"), index=True)
    execution_id = db.Column(db.Integer, db.ForeignKey("job_executions.id", ondelete="CASCADE"), index=True)

    __table_args__ = (
        db.UniqueConstraint("workspace_id", "source_kind", "source_id", "transition", name="uq_feed_source_transition"),
        db.UniqueConstraint("workspace_id", "id", name="uq_feed_workspace_id"),
        db.ForeignKeyConstraint(["workspace_id", "root_id"], ["workspace_feed_events.workspace_id",
                                "workspace_feed_events.id"], name="fk_feed_own_root", ondelete="CASCADE"),
        db.CheckConstraint("state IS NULL OR state IN ('open','reviewed','resolved')", name="ck_feed_state"),
        db.Index("ix_workspace_feed_email_pending", "id", postgresql_where=email_pending.is_(True),
                 sqlite_where=email_pending.is_(True)),
        db.Index("ix_feed_timeline", "workspace_id", "root_id", "occurred_at", "id"),
        db.Index("ix_feed_local_timeline", "workspace_id", "root_id", "occurred_at", "id",
                 postgresql_where=local_only.is_(True), sqlite_where=local_only.is_(True)),
        db.Index("ix_feed_type_timeline", "workspace_id", "root_id", "type", "occurred_at", "id"),
        db.Index("ix_feed_state_timeline", "workspace_id", "root_id", "state", "occurred_at", "id"),
        {"sqlite_autoincrement": True},
    )


_OPENING_TYPES = frozenset({"routine_partial", "routine_unverified", "routine_busy",
                            "routine_unchanged_failure", "connection_paused"})
logger = logging.getLogger(__name__)
_SOURCE_KEY = ("workspace_id", "source_kind", "source_id", "transition")


def email_enabled():
    return has_app_context() and activity_email_available(current_app.config)


def insert_feed_event(connection, *, offer_email=True, **values):
    """Append once in the caller's transaction. Never dispatch a business operation."""
    table = WorkspaceFeedEvent.__table__
    insert = postgresql.insert if connection.dialect.name == "postgresql" else sqlite.insert
    action = values["transition"]
    values["email_pending"] = bool(
        offer_email and not values.get("historical") and email_enabled()
        and (action == "opened" or (action == "recorded" and not values.get("state") and not values.get("root_id")))
    )
    inserted = connection.execute(
        insert(table).values(**values).on_conflict_do_nothing(index_elements=_SOURCE_KEY)
    ).rowcount
    if action == "opened" and not inserted:
        label = values["type"] if values["type"] in _OPENING_TYPES else "other"
        logger.info("activity_duplicate_opening_attempt type=%s", label)
    return inserted


def is_routine_run(row):
    return row.kind == "schedule_run" or (
        row.kind is None and (row.schedule_id is not None or row.starter_outcome_version is not None)
    )


def manual_collect_failure(kind, origin):
    return kind == ActivityType.RAID_SOURCE_RESOLVE_FAILED and origin == "manual"


def manual_run_completed(run):
    """Only a final receipt from this manual run can offer completion mail."""
    if run.completed_at is None or run.state != "succeeded" or run.status != "success":
        return False
    result = run.journal.get("result") if isinstance(run.journal, dict) else None
    return (
        isinstance(result, dict) and result.get("triggered_by") == "manual"
        and type(result.get("execution_id")) is int and result["execution_id"] == run.id
        and result.get("success") is True and not result.get("error_code")
    )


# Each owner-visible command has one typed feed representation. Other commands
# remain private unless their producer explicitly joins this catalog.
OPERATION_TYPES = {
    "operation_restore": "operation_restore", "pending_dismiss": "raid_dismiss", "pair_create": "pair_create",
    "raid_link_create": "raid_link_create", "setup_playlist_create": "playlist_setup_create",
    "unarchive": "unarchive_tracks", "shuffle": "shuffle", "undo": "undo", "visibility": "playlist_visibility",
    "snapshot_restore": "snapshot_restore", "workshop_commit": "workshop_commit", "schedule_run": "schedule_run",
    "raid_now": "raid_sync_now", "drip_now": "raid_drip", "raid_and_drip": "raid_and_drip",
    "workshop_finalize_raids": "raid_promote", "workshop_archive_append": "archive_tracks",
    "workshop_finalize_restore": "unarchive_tracks",
}
_KNOWN_ACTIVITY_TYPES = frozenset(ActivityType) | frozenset(OPERATION_TYPES.values())
RUN_LOG_TYPES = {ActivityType.SCHEDULE_RUN, ActivityType.SCHEDULE_RUN_ROLLED_BACK}


_FROM_RUN = object()


def operation_activity_type(run, action=_FROM_RUN):
    if run.kind == "workshop_commit":
        if action is _FROM_RUN:
            action = run.owner_action
        if action == "playlist.shuffle":
            return "shuffle"
    return OPERATION_TYPES.get(run.kind)


def _execution_values(row, action=_FROM_RUN):
    kind = "schedule_run" if is_routine_run(row) else operation_activity_type(row, action)
    if kind is None:
        return None
    return dict(workspace_id=row.workspace_id, source_kind="execution", source_id=str(row.id), transition="recorded",
                execution_id=row.id, type=kind, occurred_at=row.started_at, local_only=False)


def linked_run_id(activity_type, metadata):
    """Read the run an Activity log names, or None when its retained link is absent or malformed."""
    metadata = metadata if isinstance(metadata, dict) else {}
    linked_id = metadata.get("execution_id" if activity_type in RUN_LOG_TYPES else "operation_id")
    return linked_id if type(linked_id) is int and 0 < linked_id <= 2_147_483_647 else None


def summarizes_run(activity_type, run):
    """Whether this kind of Activity log is an owner-visible summary of the linked run."""
    run_log = activity_type in RUN_LOG_TYPES and (
        is_routine_run(run) or run.kind in ("raid_now", "drip_now", "raid_and_drip"))
    return run_log or operation_activity_type(run) == activity_type


def _link_summary(connection, activity, kind, linked_id):
    run = connection.execute(select(
        JobExecution.id, JobExecution.kind, JobExecution.workspace_id, JobExecution.owner_action,
        JobExecution.schedule_id, JobExecution.started_at, JobExecution.starter_outcome_version,
    ).where(JobExecution.id == linked_id, JobExecution.workspace_id == activity.workspace_id)).one_or_none()
    values = _execution_values(run) if run is not None else None
    if values is None or not summarizes_run(kind, run):
        return None
    # If an old producer wrote the run before deployment, importing its Activity
    # summary first must create the same historical root a run-first import would.
    inserted = insert_feed_event(connection, **values, historical=True)
    table = WorkspaceFeedEvent.__table__
    run_root = and_(
        table.c.workspace_id == run.workspace_id, table.c.source_kind == "execution",
        table.c.source_id == str(run.id), table.c.transition == "recorded",
    )
    statement = table.update().where(
        run_root, or_(table.c.summary_activity_id.is_(None), table.c.summary_activity_id <= activity.id),
    )
    update = {"summary_activity_id": activity.id}
    if is_routine_run(run):
        # An incident projector can give this row a more specific type later.
        update["type"] = case((table.c.type.in_(RUN_LOG_TYPES), kind), else_=table.c.type)
    connection.execute(statement.values(**update))
    # A legacy log may have been indexed before the run's durable journal
    # receipt was reconciled. Keep its old link as an alias, not another opening.
    root = select(table.c.id).where(run_root).scalar_subquery()
    connection.execute(table.update().where(
        table.c.workspace_id == run.workspace_id, table.c.source_kind == "activity",
        table.c.source_id == str(activity.id), table.c.transition == "recorded", table.c.root_id.is_(None),
    ).values(root_id=root))
    return inserted


def _link_legacy_receipt(connection, run, activity_type):
    """Recognize sparse, typed finalizer receipts retained by older application versions."""
    if run.kind not in {"shuffle", "snapshot_restore", "workshop_commit"}:
        return
    steps = JobExecution.journal["runtime"]["local_steps"]
    receipt = steps["workshop.activity.v1"]["value"] if run.kind == "workshop_commit" else steps["direct.activity.v1"]
    receipt_id, stamp = connection.execute(select(receipt["id"], receipt["created_at"]).where(
        JobExecution.workspace_id == run.workspace_id, JobExecution.id == run.id,
    )).one()
    if type(receipt_id) is not int or not isinstance(stamp, str):
        return
    # SQLite versions predating this index could reuse ActivityLog IDs. Check
    # the timestamp saved by the producer as well as the exact owner, kind and ID.
    activity = connection.execute(select(ActivityLog.id, ActivityLog.workspace_id, ActivityLog.activity_type,
                                         ActivityLog.created_at).where(
        ActivityLog.id == receipt_id, ActivityLog.workspace_id == run.workspace_id,
        ActivityLog.activity_type == activity_type,
    )).one_or_none()
    if activity is not None and activity.created_at.isoformat() == stamp:
        _link_summary(connection, activity, activity.activity_type, run.id)


def project_source(connection, row, *, historical, owner_action=_FROM_RUN):
    """Project one authoritative source or its explicitly linked operation summary."""
    values = {"workspace_id": row.workspace_id, "historical": historical, "transition": "recorded"}
    if isinstance(row, ActivityLog):
        kind = row.activity_type if row.activity_type in _KNOWN_ACTIVITY_TYPES else "workspace_activity"
        linked_id = linked_run_id(kind, row.metadata_json)
        if linked_id is not None:
            linked = _link_summary(connection, row, kind, linked_id)
            if linked is not None:
                return linked
        if historical and connection.scalar(select(WorkspaceFeedEvent.id).where(
            WorkspaceFeedEvent.workspace_id == row.workspace_id, WorkspaceFeedEvent.summary_activity_id == row.id,
        ).limit(1)) is not None:
            return 0
        metadata = row.metadata_json if isinstance(row.metadata_json, dict) else {}
        values.update(source_kind="activity", source_id=str(row.id), activity_id=row.id, type=kind,
                      occurred_at=row.created_at, local_only=kind == ActivityType.SPOTIFY_APP_BROKEN,
                      offer_email=not manual_collect_failure(kind, metadata.get("triggered_by")))
    elif isinstance(row, JobExecution):
        values = _execution_values(row, owner_action)
        if values is None:
            return 0
        # The routine projector decides whether a scheduled result is an ordinary
        # completion, a grouped repeat, or a new incident with its own opening.
        scheduled = row.scheduled_for is not None or (row.schedule_id is not None and row.status == "skipped")
        # Run now appears in Activity at admission. Its outcome is still unknown then.
        offer = not historical and not scheduled and (not is_routine_run(row) or manual_run_completed(row))
        inserted = insert_feed_event(connection, **values, historical=historical, offer_email=offer)
        if row.schedule_id is not None:
            from raccoon.services.routine_slot_evidence import capture_slot

            capture_slot(connection, row, historical=historical)
        if historical:
            _link_legacy_receipt(connection, row, values["type"])
        return inserted
    elif isinstance(row, SpotifyGrantErasure):
        values.update(source_kind="withdrawal", source_id=str(row.generation), type="grant_withdrawal",
                      occurred_at=row.observed_at, local_only=True)
    else:
        raise TypeError("Unsupported owner activity source")
    return insert_feed_event(connection, **values)


@event.listens_for(ActivityLog, "after_update")
@event.listens_for(ActivityLog, "after_insert")
@event.listens_for(JobExecution, "after_insert")
@event.listens_for(SpotifyGrantErasure, "after_insert")
def _index_new_source(_mapper, connection, row):
    project_source(connection, row, historical=False)


@event.listens_for(JobExecution, "after_update")
def _capture_terminal(_mapper, connection, run):
    if run.kind == "operation_restore" and inspect(run).attrs.state.history.has_changes():
        from raccoon.services.routine_slot_evidence import capture_verified_restoration

        capture_verified_restoration(connection, run)
    if (run.kind == "schedule_run" and run.scheduled_for is None
            and inspect(run).attrs.completed_at.history.has_changes() and email_enabled()
            and manual_run_completed(run)):
        table = WorkspaceFeedEvent.__table__
        connection.execute(table.update().where(
            table.c.workspace_id == run.workspace_id, table.c.execution_id == run.id,
            table.c.source_kind == "execution", table.c.transition == "recorded",
            table.c.type == ActivityType.SCHEDULE_RUN, table.c.historical.is_(False),
        ).values(email_pending=True))
    if (run.kind == "schedule_run" and run.scheduled_for is not None and run.completed_at is not None
            and any(inspect(run).attrs[key].history.has_changes() for key in
                    ("state", "completed_at", "result_json", "journal"))):
        from raccoon.services.routine_slot_evidence import capture_slot

        capture_slot(connection, run, historical=False)


@event.listens_for(JobExecution, "before_delete")
@event.listens_for(ActivityLog, "before_delete")
def _expire_source(_mapper, connection, row):
    # Production foreign keys cascade on bulk deletes. Dev/test SQLite can have
    # FK enforcement disabled; drop the public reference before a source ID is reused.
    if connection.dialect.name != "sqlite":
        return
    table = WorkspaceFeedEvent.__table__
    if isinstance(row, JobExecution):
        slots = RoutineSlotFact.__table__
        connection.execute(slots.delete().where(slots.c.workspace_id == row.workspace_id, slots.c.id == row.id))
    if isinstance(row, ActivityLog):
        connection.execute(table.update().where(table.c.summary_activity_id == row.id).values(summary_activity_id=None))
    reference = table.c.execution_id if isinstance(row, JobExecution) else table.c.activity_id
    delete_feed_sources(connection, row.workspace_id, reference == row.id)


def delete_feed_sources(connection, workspace_id, source):
    """Expire one workspace's matching references on SQLite installations without FK enforcement."""
    table = WorkspaceFeedEvent.__table__
    owned = table.c.workspace_id == workspace_id
    source_ids = select(table.c.id).where(owned, source)
    children = table.c.root_id.in_(source_ids)
    deliveries = ActivityEmailDelivery.__table__
    connection.execute(deliveries.delete().where(deliveries.c.workspace_id == workspace_id,
                        deliveries.c.event_id.in_(select(table.c.id).where(owned, or_(source, children)))))
    connection.execute(table.delete().where(owned, children))
    connection.execute(table.delete().where(owned, source))
