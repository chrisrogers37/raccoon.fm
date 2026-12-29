"""Workspace Activity presentation and bounded historical reconciliation."""

from datetime import datetime
from urllib.parse import quote

from sqlalchemy import Integer, String, and_, case, cast, func, or_, select, tuple_
from sqlalchemy.orm import load_only

from raccoon.enums import ActivityType, BrokenReason, ConnectionStatus, JobType
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.activity_feed import is_routine_run, project_source
from raccoon.models.db import (
    ActivityLog,
    JobExecution,
    Schedule,
    SpotifyConnection,
    SpotifyGrantErasure,
    User,
    Workspace,
)
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.connection_incidents import opening_reason
from raccoon.services.execution_result_service import (
    operation_available,
    run_outcome,
    scheduled_skip,
    serialize_execution_detail,
)
from raccoon.services.page_context_service import add_starter_context

FEED_TYPES = {
    **{kind.value: kind.value.replace("_", " ").capitalize() for kind in ActivityType},
    "schedule_run": "Routine run",
    "schedule_run_rolled_back": "Routine rollback recorded",
    "undo": "Undo playlist changes",
    "operation_restore": "Restore a playlist operation",
    "playlist_visibility": "Playlist visibility",
    "raid_and_drip": "Collect and add tracks",
    "spotify_app_broken": "Spotify connection needs repair",
    "grant_withdrawal": "Spotify access ended",
    "workspace_activity": "Workspace activity",
    "routine_partial": "Routine partly completed",
    "routine_unverified": "Routine changes unverified",
    "routine_unchanged_failure": "Repeated routine failure",
    "routine_busy": "Repeated busy playlist",
    "connection_paused": "Routine connection paused",
}
# Nothing records these, so they are not offered. An entry from an earlier version keeps its name, and a filter
# or an email choice that still names one is accepted.
UNRECORDED_TYPES = {
    ActivityType.UPSTREAM_SOURCE_ADD, ActivityType.UPSTREAM_SOURCE_DELETE, ActivityType.SNAPSHOT_CREATE,
    ActivityType.SNAPSHOT_DELETE, ActivityType.SETTINGS_CHANGE,
}
OFFERED_TYPES = {kind: label for kind, label in FEED_TYPES.items() if kind not in UNRECORDED_TYPES}
# A choice for email only: no event has this type, so Activity does not filter by it.
PROBLEM_MAIL = "routine_problem"
EMAIL_CHOICES = {PROBLEM_MAIL: "Only when something goes wrong", **FEED_TYPES}
MAX_PAGE = 100
OPERATION_LABELS = {
    "raid": "Collect for review", "shuffle": "Reorder existing tracks", "raid_and_shuffle": "Collect then reorder",
    "raid_and_drip": "Collect then add to playlist", "drip": "Add collected tracks", "rotate": "Rotate with archive",
}
RUN_STATUS = {
    "queued": "The run is queued.",
    "running": "The run is in progress.",
    "success": "The run completed.",
    "failed": "The run failed.",
    "failed_rolled_back": "The run recorded a rollback. Review its details for the verified outcome.",
    "skipped": "The run was skipped.",
}
LOCAL_REPAIR = {
    BrokenReason.APP_REJECTED: ("Spotify did not accept the workspace’s app.", "/setup/3"),
    BrokenReason.USER_NOT_ALLOWED: ("Add your Spotify account to the app’s user list, then reconnect.", "/setup/3"),
    BrokenReason.ACCESS_REVOKED: ("Spotify access was removed. Reconnect Spotify.", "/setup/4"),
}
TRANSITIONS = {
    "opened": "Opened for review.",
    "grant_ended": "Spotify access ended and routines were disabled.",
    **{f"reason_{reason}": message for reason, (message, _) in LOCAL_REPAIR.items()},
    "reviewed": "Marked reviewed.",
    "resolved": "The issue was resolved.",
    "held": "A scheduled run was skipped because its playlist still needs review.",
    "member_corrected": "Later evidence changed a repeat in this incident.",
    "corrected": "Later evidence corrected the scheduled outcome.",
    "repeat": "The issue was recorded again.",
    "support": "The previous scheduled slot recorded the same issue.",
}


def access_snapshot(storage, workspace_id):
    # Read scalar columns so a previously loaded connection cannot supply the grant.
    return storage.execute(
        select(Workspace.id, Workspace.user_id, SpotifyConnection.id.label("connection_id"),
               SpotifyConnection.status, SpotifyConnection.credential_generation, SpotifyConnection.control_generation,
               WorkspaceControl.state, WorkspaceControl.generation,
               history_visible().label("history_visible"))
        .select_from(Workspace).join(User, Workspace.user_id == User.id)
        .outerjoin(SpotifyConnection, SpotifyConnection.workspace_id == Workspace.id)
        .outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == Workspace.id)
        .where(Workspace.id == workspace_id, User.is_active.is_(True))
    ).one_or_none()


def type_options():
    return [{"value": kind, "label": label} for kind, label in sorted(OFFERED_TYPES.items(), key=lambda item: item[1])]


ORIGINS = ("manual", "scheduler")


def _recorded_origin():
    """Resolve the same source-backed origin for both filtering and presentation."""
    summary = ActivityLog.metadata_json["triggered_by"].as_string()
    legacy = JobExecution.result_json["metadata"]["triggered_by"].as_string()
    receipt = JobExecution.journal["result"]
    # Check the execution identity without casting potentially malformed legacy JSON to an integer.
    own_receipt = cast(receipt["execution_id"], String) == cast(JobExecution.id, String)
    manual_result = and_(
        JobExecution.kind.in_(("schedule_run", "raid_now", "raid_and_drip", "drip_now")),
        own_receipt, receipt["triggered_by"].as_string() == "manual",
    )
    command = JobExecution.payload["command"]
    manual_schedule = and_(
        JobExecution.kind == "schedule_run", cast(JobExecution.payload["version"], String) == "1",
        cast(command["definition"]["schedule_id"], String) == cast(JobExecution.schedule_id, String),
        command["triggered_by"].as_string() == "manual",
    )
    return case(
        (Event.local_only.is_(True), None),
        (JobExecution.scheduled_for.is_not(None), "scheduler"),
        (or_(manual_result, manual_schedule), "manual"),
        (summary.in_(ORIGINS), summary),
        (legacy.in_(ORIGINS), legacy),
    )


def history_visible():
    """Whether the outer-joined grant allows Spotify history. No connection gives NULL, which hides it."""
    return and_(
        SpotifyConnection.status == ConnectionStatus.OK,
        or_(WorkspaceControl.state.is_(None), WorkspaceControl.state.not_in(("withdrawn", "disconnected"))),
    )


def _event_rows(workspace_id, show_spotify):
    # Other commands can hold whole playlists; only routine runs carry this fact.
    starter_attribution = case((
        or_(JobExecution.kind.is_(None), JobExecution.kind == "schedule_run"),
        JobExecution.payload["command"]["starter_attribution"],
    ))
    # Restrict both the index and every canonical join. A pruned or mismatched source
    # cannot supply display fields or leave a visible entry, even without FK enforcement.
    child = Event.__table__.alias("connection_transition")
    grant_ended = and_(Event.type == "connection_paused", select(child.c.id).where(
        child.c.workspace_id == Event.workspace_id, child.c.root_id == Event.id, child.c.transition == "grant_ended",
    ).exists())
    statement = select(Event, ActivityLog, JobExecution, Schedule.id.label("schedule_id"),
                       SpotifyConnection.broken_reason, grant_ended.label("grant_ended"),
                       Schedule.target_playlist_name, Schedule.job_type, SpotifyGrantErasure.outcome_unknown,
                       starter_attribution.label("starter_attribution"),
                       JobExecution.payload["command"]["cleanup"][0]["kind"].as_string().label("source_task"),
                       JobExecution.journal["result"]["rollback_scope"].as_string().label("rollback_scope"),
                       history_visible().label("history_visible"), _recorded_origin().label("origin")).join(
        Workspace, Workspace.id == Event.workspace_id,
    ).join(User, User.id == Workspace.user_id).outerjoin(
        SpotifyConnection, SpotifyConnection.workspace_id == Event.workspace_id,
    ).outerjoin(WorkspaceControl, WorkspaceControl.workspace_id == Event.workspace_id).outerjoin(
        ActivityLog, and_(ActivityLog.id == func.coalesce(Event.activity_id, Event.summary_activity_id),
                          ActivityLog.workspace_id == Event.workspace_id),
    ).outerjoin(
        JobExecution, and_(JobExecution.id == Event.execution_id, JobExecution.workspace_id == Event.workspace_id),
    ).outerjoin(
        Schedule, and_(Schedule.id == JobExecution.schedule_id, Schedule.workspace_id == Event.workspace_id),
    ).outerjoin(
        SpotifyGrantErasure, and_(
            SpotifyGrantErasure.workspace_id == Event.workspace_id,
            SpotifyGrantErasure.generation == case((Event.source_kind == "withdrawal", cast(Event.source_id, Integer))),
        ),
    ).where(
        Event.workspace_id == workspace_id, User.is_active.is_(True),
        or_(Event.activity_id.is_(None), ActivityLog.id.is_not(None)),
        or_(Event.execution_id.is_(None), JobExecution.id.is_not(None)),
        or_(Event.source_kind != "withdrawal", SpotifyGrantErasure.workspace_id.is_not(None)),
    ).options(load_only(JobExecution.id, JobExecution.result_json, JobExecution.scheduled_for,
                         JobExecution.started_at, JobExecution.completed_at, JobExecution.status,
                         JobExecution.kind, JobExecution.schedule_id, JobExecution.state,
                         JobExecution.tracks_added, JobExecution.tracks_total,
                         JobExecution.starter_incarnation, JobExecution.starter_outcome_version,
                         JobExecution.starter_outcome, JobExecution.starter_changed_positions))
    # Recheck the current grant alongside the source. It can have changed since
    # the request read its session. A paused (readable) account differs from withdrawal.
    visible = Event.local_only.is_(True)
    return statement.where(or_(visible, history_visible()) if show_spotify else visible)


def _run_dto(row):
    run = row.JobExecution
    evidence = run.result_json if isinstance(run.result_json, dict) else {}
    detail = serialize_execution_detail(evidence)
    if detail.get("execution_id", run.id) != run.id:
        detail = serialize_execution_detail(None)
    # The journal, payload, raw error text and cross-workspace blocker ID are private.
    value = {
        "id": run.id, "started_at": run.started_at.isoformat(), "completed_at": (
            run.completed_at.isoformat() if run.completed_at else None
        ), "status": run.status, "tracks_added": run.tracks_added, "tracks_total": run.tracks_total,
        "outcome": run_outcome(run.state, run.status),
        "error_message": None, "result_detail": detail, "schedule_id": row.schedule_id,
        "schedule_name": row.target_playlist_name, "job_type": row.job_type if row.job_type in JobType else "unknown",
        "triggered_by": row.origin, "operation_available": operation_available(run),
    }
    if skip := scheduled_skip(run.status, evidence.get("schedule_skip_code"), value["started_at"]):
        value["scheduled_skip"] = skip
    return add_starter_context(value, run, row.starter_attribution)


def _entry(row, show_spotify, *, queue_refs=False):
    event, activity = row.WorkspaceFeedEvent, row.ActivityLog
    show_spotify = show_spotify and row.history_visible
    title = FEED_TYPES.get(event.type, FEED_TYPES["workspace_activity"])
    value = {"id": event.id, "type": event.type, "title": title, "occurred_at": event.occurred_at.isoformat(),
             "state": event.state, "description": title, "href": None, "run": None, "activity": None, "history": []}
    if row.origin is not None:
        value["triggered_by"] = row.origin
    if event.type == "spotify_app_broken" and activity is not None:
        metadata = activity.metadata_json if isinstance(activity.metadata_json, dict) else {}
        reason = metadata.get("reason")
        value["description"], value["href"] = LOCAL_REPAIR.get(
            reason if isinstance(reason, str) else None,
            ("Check the workspace’s Spotify connection.", "/setup/problem"),
        )
    elif event.type == "connection_paused":
        if event.state == "resolved":
            value["description"] = "Spotify reconnected."
            if row.grant_ended:
                value["description"] += " Choose targets and enable the routines you want to resume."
            value["href"] = "/routines"
        else:
            reason = "access_revoked" if row.grant_ended else row.broken_reason or opening_reason(event)
            value["description"], value["href"] = LOCAL_REPAIR.get(reason, (
                "Check the workspace’s Spotify connection.", "/setup/problem",
            ))
            if row.grant_ended:
                value["description"] += " After reconnecting, choose targets and enable your routines."
    elif event.type == "grant_withdrawal":
        value["description"] = ("Spotify access ended before the last changes could be verified."
                                if row.outcome_unknown else "Spotify access ended for this workspace.")
        value["href"] = "/settings"
    elif show_spotify and row.JobExecution is not None and is_routine_run(row.JobExecution):
        run = _run_dto(row)
        value["run"] = run
        value["description"] = run.get("scheduled_skip", {}).get("reason") or RUN_STATUS.get(
            run["status"], "Run status unavailable.",
        )
        if run["outcome"] == "needs_attention":
            value["description"] = "This operation needs review."
        value["description"] = {
            "routine_partial": "Some changes were verified before this run stopped. Review its recorded results.",
            "routine_unverified": "Some dispatched playlist changes could not be verified. Review this operation.",
            "routine_unchanged_failure": "Consecutive scheduled runs failed for the same reason without changes.",
            "routine_busy": "Consecutive scheduled runs missed their retry window while the playlist was busy.",
        }.get(event.type, value["description"])
        if row.rollback_scope == "track_order_only" and row.JobExecution.state == "rolled_back":
            value["rollback_scope"] = "track_order_only"
            value["description"] = "Rollback covers the track order only. Spotify may have reset Date Added."
        if run["schedule_id"] is not None:
            value["href"] = f"/routines?routine_id={run['schedule_id']}&view=history"
    elif show_spotify and row.JobExecution is not None:
        # Preserve the execution's history link even when no queue receipt is available.
        value["operation_id"] = row.JobExecution.id
        value["operation_available"] = operation_available(row.JobExecution)
        if (row.JobExecution.kind == "workshop_commit" and row.JobExecution.state == "succeeded"
                and row.source_task in ("promote", "append", "return")):
            value["source_tasks"] = True
        value["description"] = {
            "queued": "Queued.", "running": "In progress.", "compensating": "Restoration in progress.",
            "succeeded": "Completed.", "failed": "The operation failed.", "rolled_back": "A rollback was recorded.",
            "needs_attention": "This operation needs review.",
        }.get(row.JobExecution.state, "Operation status unavailable.")
    if show_spotify and activity is not None and value["run"] is None and event.type != "spotify_app_broken":
        # Read the existing owner-visible description, never arbitrary producer metadata or raw errors.
        description = activity.description if event.type != "workspace_activity" else title
        origin = row.origin
        if origin == "manual" and description.startswith("Manual "):
            operation, separator, detail = description[7:].partition(":")
            if separator and operation in OPERATION_LABELS:
                description = f"Manual {OPERATION_LABELS[operation]}:{detail}"
        value["description"] = (
            f"{description} · {value['description']}" if row.JobExecution is not None else description
        )
        value["activity"] = {
            "id": activity.id, "activity_type": event.type, "description": description,
            "playlist_id": activity.playlist_id, "playlist_name": activity.playlist_name,
            "created_at": activity.created_at.isoformat(), "metadata": None,
            "triggered_by": origin,
        }
        if activity.playlist_id:
            value["href"] = "/workshop/" + quote(activity.playlist_id, safe="")
    if queue_refs:
        # The browser can open legacy history by execution ID. Only a queued
        # operation has a receipt that can be used for an owner get_run call.
        operation = row.JobExecution
        if value["run"] is not None:
            value["run_state"] = operation.state
        if show_spotify and operation is not None and operation_available(operation) and (
            value["run"] or "operation_id" in value
        ):
            value["operation_id"] = operation.id
        else:
            value.pop("operation_id", None)
    return value


def _cursor(value):
    if not isinstance(value, str) or len(value) > 80:
        raise ValueError("Invalid feed cursor")
    date, marker, suffix = value.partition("|")
    moment = datetime.fromisoformat(date)
    if marker != "|" or not suffix.isascii() or not suffix.isdecimal() or moment.tzinfo is None:
        raise ValueError("Invalid feed cursor")
    row_id = int(suffix)
    if not 0 < row_id <= 2_147_483_647:
        raise ValueError("Invalid feed cursor")
    return moment, row_id


def list_entries(storage, workspace_id, *, show_spotify, activity_type=None, state=None, origin=None,
                 cursor=None, limit=25, queue_refs=False):
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE:
        raise ValueError("Invalid page size")
    query = _event_rows(workspace_id, show_spotify).where(Event.root_id.is_(None))
    if activity_type not in (None, "all"):
        if activity_type not in FEED_TYPES:
            raise ValueError("Invalid activity type")
        query = query.where(Event.type == activity_type)
    if state not in (None, "all"):
        if state not in ("open", "reviewed", "resolved"):
            raise ValueError("Invalid attention state")
        query = query.where(Event.state == state)
    if origin not in (None, "all"):
        if origin not in (*ORIGINS, "unknown"):
            raise ValueError("Invalid activity origin")
        recorded = _recorded_origin()
        query = query.where(recorded.is_(None) if origin == "unknown" else recorded == origin)
    if cursor is not None:
        query = query.where(tuple_(Event.occurred_at, Event.id) < _cursor(cursor))
    # Choose the entries of the page first, then open only their sources: a run's journal can hold megabytes.
    newest = (Event.occurred_at.desc(), Event.id.desc())
    chosen = query.with_only_columns(Event.id).order_by(*newest).limit(limit + 1).correlate(None)
    rows = storage.execute(
        _event_rows(workspace_id, show_spotify).where(Event.id.in_(chosen)).order_by(*newest)
    ).all()
    entries = [_entry(row, show_spotify, queue_refs=queue_refs) for row in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = entries[-1]
        next_cursor = f"{last['occurred_at']}|{last['id']}"
    return {"entries": entries, "next_cursor": next_cursor, "types": type_options()}


def lookup_entry(storage, workspace_id, *, show_spotify, entry_id=None, run_id=None, queue_refs=False):
    if (entry_id is None) == (run_id is None):
        raise ValueError("Choose exactly one feed target")
    base = _event_rows(workspace_id, show_spotify)
    query = base
    if run_id is not None:
        query = query.where(Event.root_id.is_(None), Event.execution_id == run_id, Event.source_kind == "execution")
    else:
        query = query.where(Event.id == entry_id)
    row = storage.execute(query).one_or_none()
    if row is None:
        return None
    if row.WorkspaceFeedEvent.root_id is not None:
        # Only an old, coalesced app-event bookmark is an alias. Ordinary incident
        # transition IDs are never an alternate entry point to a root.
        if row.WorkspaceFeedEvent.source_kind != "activity" or row.WorkspaceFeedEvent.transition != "recorded":
            return None
        row = storage.execute(base.where(
            Event.id == row.WorkspaceFeedEvent.root_id, Event.root_id.is_(None),
        )).one_or_none()
        if row is None:
            return None
    entry = _entry(row, show_spotify, queue_refs=queue_refs)
    if entry["state"] is not None:
        rows = storage.execute(base.with_only_columns(Event.occurred_at, Event.transition).where(
            Event.root_id == entry["id"], Event.transition.in_(TRANSITIONS),
        ).order_by(
            Event.occurred_at.desc(), Event.id.desc(),
        ).limit(MAX_PAGE))
        entry["history"] = [
            {"occurred_at": moment.isoformat(), "description": TRANSITIONS[transition]} for moment, transition in rows
        ]
    if entry_id is not None:
        entry["id"] = entry_id
    return entry


_SOURCES = {
    "activity": (ActivityLog, ActivityLog.id,
                 (ActivityLog.activity_type, ActivityLog.created_at, ActivityLog.metadata_json)),
    "execution": (JobExecution, JobExecution.id,
                  # Slot capture reads these too. Only accepted fires need the larger journal, so it stays lazy.
                  (JobExecution.kind, JobExecution.schedule_id, JobExecution.started_at,
                   JobExecution.scheduled_for, JobExecution.completed_at, JobExecution.state, JobExecution.status,
                   JobExecution.result_json, JobExecution.starter_outcome_version, JobExecution.starter_incarnation,
                   JobExecution.starter_outcome, JobExecution.starter_changed_positions)),
    "withdrawal": (SpotifyGrantErasure, SpotifyGrantErasure.generation, (SpotifyGrantErasure.observed_at,)),
}


def backfill_watermarks(storage, workspace_id):
    """Capture a fixed upper bound for each source. New ORM inserts index themselves transactionally."""
    return {kind: storage.scalar(select(func.max(key)).where(model.workspace_id == workspace_id)) or 0
            for kind, (model, key, _) in _SOURCES.items()}


def backfill_page(storage, workspace_id, source_kind, *, after=0, watermark, limit=100):
    """Import one owner-scoped page as history only, sharing the durable producer identity."""
    if source_kind not in _SOURCES or after < 0 or watermark < 0 or not 1 <= limit <= MAX_PAGE:
        raise ValueError("Invalid historical page")
    # Match grant erasure's workspace-before-source lock order. Concurrent
    # backfills can share this lock until the page's inserts commit.
    storage.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(read=True, key_share=True))
    model, key, fields = _SOURCES[source_kind]
    query = select(model).where(
        model.workspace_id == workspace_id, key > after, key <= watermark,
    ).options(load_only(model.workspace_id, key, *fields)).order_by(key).limit(limit).with_for_update(read=True)
    connection = storage.connection()
    if model is JobExecution:
        # A deferred payload would fetch one complete playlist command per Workshop row.
        entries = storage.execute(query.add_columns(JobExecution.owner_action)).all()
        rows = [row for row, _ in entries]
        added = sum(project_source(connection, row, historical=True, owner_action=action) for row, action in entries)
    else:
        rows = storage.scalars(query).all()
        added = sum(project_source(connection, row, historical=True) for row in rows)
    return {"examined": len(rows), "inserted": added,
            "next_after": getattr(rows[-1], key.key) if len(rows) == limit else None}
