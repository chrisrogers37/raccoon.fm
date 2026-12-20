"""Workspace-scoped Activity operations: a read-only source audit, backlog cancellation and owner export."""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import aliased, load_only

from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import OPERATION_TYPES, linked_run_id, summarizes_run
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import ActivityLog, JobExecution, SpotifyGrantErasure
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.activity_email import settings
from raccoon.services.activity_feed import FEED_TYPES, TRANSITIONS, _entry, _event_rows, backfill_watermarks
from raccoon.services.activity_mail_fence import cancel_deliveries
from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS
from raccoon.services.routine_incidents import THRESHOLDS, TYPES
from raccoon.services.routine_slot_evidence import _cadence, classify

SAMPLE_LIMIT = 10


def _activity_coverage(storage, owner, page):
    ids = [row.id for row in page]
    rows = storage.execute(select(Event.activity_id, Event.summary_activity_id).where(
        Event.workspace_id == owner, or_(Event.activity_id.in_(ids), Event.summary_activity_id.in_(ids)),
    ))
    covered = {key for row in rows for key in row if key is not None}
    # Earlier summaries can share a single execution root. The live index keeps
    # its most recent receipt; match older logs using their original producer link.
    links = {activity.id: linked for activity in page if activity.id not in covered
             and (linked := linked_run_id(activity.activity_type, activity.metadata_json)) is not None}
    if links:
        commands = {row.id: row for row in storage.execute(select(
            JobExecution.id, JobExecution.kind, JobExecution.schedule_id, JobExecution.starter_outcome_version,
            JobExecution.owner_action,
        ).join(Event, Event.execution_id == JobExecution.id).where(
            JobExecution.workspace_id == owner, JobExecution.id.in_(links.values()), Event.workspace_id == owner,
            Event.source_kind == "execution", Event.transition == "recorded", Event.root_id.is_(None),
            Event.summary_activity_id.is_not(None),
        ))}
        for activity in page:
            command = commands.get(links.get(activity.id))
            if command is not None and summarizes_run(activity.activity_type, command):
                covered.add(activity.id)
    return covered


def _inspect_sources(storage, owner, kind, watermark, page_size):
    if kind == "execution":
        model, key = JobExecution, JobExecution.id
        source = select(key).where(or_(
            JobExecution.kind.in_(OPERATION_TYPES),
            JobExecution.kind.is_(None) & or_(JobExecution.schedule_id.is_not(None),
                                              JobExecution.starter_outcome_version.is_not(None)),
        ))
    elif kind == "withdrawal":
        model, key = SpotifyGrantErasure, SpotifyGrantErasure.generation
        source = select(key)
    else:
        model, key = ActivityLog, ActivityLog.id
        source = select(key, ActivityLog.metadata_json, ActivityLog.activity_type)
    source = source.where(model.workspace_id == owner, key <= watermark).order_by(key)
    result = {"watermark": watermark, "expected": 0, "represented": 0, "missing": 0, "missing_sample": []}
    after = 0
    while after < watermark:
        page = storage.execute(source.where(key > after).limit(page_size)).all()
        if not page:
            break
        ids = [row[0] for row in page]
        if kind == "activity":
            covered = _activity_coverage(storage, owner, page)
        elif kind == "execution":
            covered = {execution for execution, source_id in storage.execute(select(
                Event.execution_id, Event.source_id,
            ).where(Event.workspace_id == owner, Event.source_kind == kind, Event.transition == "recorded",
                    Event.root_id.is_(None), Event.execution_id.in_(ids))) if str(execution) == source_id}
        else:
            covered = {int(value) for value in storage.scalars(select(Event.source_id).where(
                Event.workspace_id == owner, Event.source_kind == kind, Event.transition == "recorded",
                Event.source_id.in_(list(map(str, ids))),
            ))}
        missing = [key for key in ids if key not in covered]
        result["expected"] += len(page)
        result["missing"] += len(missing)
        result["represented"] += len(page) - len(missing)
        result["missing_sample"].extend(missing[:SAMPLE_LIMIT - len(result["missing_sample"])])
        after = ids[-1]
    return result


@dataclass(frozen=True)
class _Observation:
    id: int
    schedule_id: int
    due: datetime
    accepted: bool
    outcome: str
    reason: str | None
    blocker: int | None
    cadence: str | None
    next_due: datetime | None


def _observe(storage, run, slot):
    accepted = run.kind == "schedule_run" and run.scheduled_for is not None
    due = run.scheduled_for if accepted else run.started_at
    blocker = None
    if accepted:
        outcome, reason = classify(run)
    else:
        evidence = run.result_json if isinstance(run.result_json, dict) else {}
        code = evidence.get("schedule_skip_code")
        if not isinstance(code, str) or code not in SCHEDULE_SKIP_REASONS:
            return None
        outcome, reason = {"busy": "busy", "needs_attention": "held"}.get(code, "other"), None
        candidate = evidence.get("blocking_operation_id")
        if outcome == "held" and type(candidate) is int and 0 < candidate <= 2_147_483_647:
            blocker = candidate
    cadence, next_due = None, None
    if outcome in THRESHOLDS:
        cadence, next_due = _cadence(storage.connection(), run, due)
        # Editing a schedule can erase the old cadence definition. Its retained
        # contemporaneous interval still establishes adjacency for these observations.
        if cadence is None and slot and slot.schedule_id == run.schedule_id and slot.due == due:
            cadence, next_due = slot.cadence, slot.next_due
    return _Observation(run.id, run.schedule_id, due, accepted, outcome, reason, blocker, cadence, next_due)


def _note(report, name, source_id):
    report[name] += 1
    sample = report[name + "_sample"]
    if len(sample) < SAMPLE_LIMIT:
        sample.append(source_id)


def _check_membership(storage, owner, observation, report):
    root, opening, correction = aliased(Event), aliased(Event), aliased(Event)
    # A regular schedule-run reference or an orphaned repeat is insufficient.
    # Link the membership to its retained opening and the same routine/owner.
    kind = TYPES[observation.outcome]
    transitions = ("opened",)
    if observation.outcome == "unverified":
        transitions = ("opened", "repeat")
    elif observation.outcome in THRESHOLDS:
        transitions = ("opened", "repeat", "support")
    membership = select(Event.id).join(root, root.id == Event.root_id).join(
        opening, opening.root_id == root.id,
    ).join(JobExecution, JobExecution.id == root.execution_id).where(
        Event.workspace_id == owner, Event.source_kind == "routine_incident", Event.type == kind,
        Event.execution_id == observation.id, Event.transition.in_(transitions),
        root.workspace_id == owner, root.root_id.is_(None), root.type == kind, root.state.is_not(None),
        JobExecution.workspace_id == owner, JobExecution.schedule_id == observation.schedule_id,
        opening.workspace_id == owner, opening.type == kind, opening.source_kind == "routine_incident",
        opening.transition == "opened", opening.execution_id == root.execution_id,
        ~select(correction.id).where(correction.workspace_id == owner, correction.root_id == root.id,
                                    correction.transition == "corrected").exists(),
    )
    report["expected_memberships"] += 1
    if storage.scalar(membership.limit(1)) is None:
        _note(report, "missing_memberships", observation.id)


def _inspect_scheduled(storage, owner, watermark, page_size):
    report = {"watermark": watermark, "expected_slots": 0, "expected_memberships": 0}
    for category in ("missing_slots", "mismatched_slots", "missing_memberships", "cadence_unavailable"):
        report[category], report[category + "_sample"] = 0, []
    Run = JobExecution
    admitted = (Run.kind == "schedule_run") & Run.scheduled_for.is_not(None)
    due = case((admitted, Run.scheduled_for), else_=Run.started_at)
    skip_code = Run.result_json["schedule_skip_code"].as_string()
    priority = case((admitted, 0), (skip_code == "needs_attention", 1), (skip_code == "busy", 2), else_=3)
    # Load every column the classifier reads. A deferred one costs a query per run.
    source = select(Run, Slot).outerjoin(Slot, (Slot.id == Run.id) & (Slot.workspace_id == owner)).where(
        Run.workspace_id == owner, Run.schedule_id.is_not(None), Run.id <= watermark,
        or_(admitted, Run.kind.is_(None) & (Run.status == "skipped")),
    ).options(load_only(Run.id, Run.kind, Run.workspace_id, Run.schedule_id, Run.scheduled_for, Run.started_at,
                        Run.completed_at, Run.state, Run.status, Run.result_json, Run.journal,
                        Run.starter_outcome_version, Run.starter_incarnation, Run.starter_outcome,
                        Run.starter_changed_positions)).order_by(Run.schedule_id, due, priority, Run.id)
    previous = None
    previous_counted = False
    # Stream one ordered source scan. Keep just one bounded batch and the
    # preceding canonical observation, including across fetch boundaries.
    for run, slot in storage.execute(source.execution_options(yield_per=page_size)):
        observed = _observe(storage, run, slot)
        if observed is None:
            continue
        report["expected_slots"] += 1
        if slot is None:
            _note(report, "missing_slots", observed.id)
        elif ((slot.schedule_id, slot.due, slot.accepted, slot.outcome, slot.reason, slot.blocker) !=
              (observed.schedule_id, observed.due, observed.accepted, observed.outcome,
               observed.reason, observed.blocker) or (observed.cadence is not None and
               (slot.cadence, slot.next_due) != (observed.cadence, observed.next_due))):
            _note(report, "mismatched_slots", observed.id)
        # Accepted commands and then final held dispositions take precedence
        # over retryable skips. Check every individual source fact above.
        if previous and (previous.schedule_id, previous.due) == (observed.schedule_id, observed.due):
            continue
        if observed.outcome in THRESHOLDS and observed.cadence is None:
            _note(report, "cadence_unavailable", observed.id)
        pair = (observed.outcome in THRESHOLDS and observed.cadence is not None and previous is not None and
                previous.schedule_id == observed.schedule_id and previous.next_due == observed.due and
                (previous.cadence, previous.outcome, previous.reason) ==
                (observed.cadence, observed.outcome, observed.reason))
        if pair and not previous_counted:
            _check_membership(storage, owner, previous, report)
        previous_counted = pair or observed.outcome in ("partial", "unverified")
        if previous_counted:
            _check_membership(storage, owner, observed, report)
        previous = observed
    return report


def activity_audit(storage, owner, *, page_size=100):
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Invalid Activity audit page size")
    bounds = backfill_watermarks(storage, owner)
    sources = {kind: _inspect_sources(storage, owner, kind, end, page_size) for kind, end in bounds.items()}
    roots = func.coalesce(Event.root_id, Event.id)
    duplicate_roots = select(roots).where(Event.workspace_id == owner, Event.transition == "opened").group_by(
        roots).having(func.count() > 1).subquery()
    queue = []
    now = datetime.now(timezone.utc)
    type_label = case((Delivery.activity_type.in_(FEED_TYPES), Delivery.activity_type), else_="other")
    for activity_type, state, count, oldest in storage.execute(select(
        type_label.label("type_label"), Delivery.state, func.count(), func.min(Delivery.created_at),
    ).where(Delivery.workspace_id == owner).group_by("type_label", Delivery.state)
        .order_by("type_label", Delivery.state)):
        row = {"type": activity_type, "state": state, "count": count}
        if state in ("pending", "retryable", "unknown"):
            row["oldest_age_seconds"] = max(0, int((now - oldest).total_seconds()))
        queue.append(row)
    return {
        "workspace_id": owner, "dry_run": True, "sources": sources,
        "scheduled": _inspect_scheduled(storage, owner, bounds["execution"], page_size),
        "unknown_delivery_sample": list(storage.scalars(select(Delivery.id).where(
            Delivery.workspace_id == owner, Delivery.state == "unknown",
        ).order_by(Delivery.id).limit(SAMPLE_LIMIT))),
        "pending_slot_projections": storage.scalar(select(func.count()).select_from(Slot).where(
            Slot.workspace_id == owner, Slot.pending.is_(True))),
        "duplicate_openings": storage.scalar(select(func.count()).select_from(duplicate_roots)),
        "pending_email_checks": storage.scalar(select(func.count()).select_from(Event).where(
            Event.workspace_id == owner, Event.email_pending.is_(True))),
        "deliveries": queue,
    }


def cancel_activity_backlog(storage, owner):
    """Cancel pre-pause work before enabling the owner channel again."""
    canceled = cancel_deliveries(storage, owner)
    markers = storage.execute(update(Event).where(
        Event.workspace_id == owner, Event.email_pending.is_(True)).values(email_pending=False)).rowcount
    slots = storage.execute(update(Slot).where(
        Slot.workspace_id == owner, Slot.email_enabled.is_(True)).values(email_enabled=False)).rowcount
    return {"canceled": canceled, "cleared_feed_markers": markers, "cleared_slot_markers": slots}


def export_activity(storage, workspace, *, page_size=100):
    """Stream this feature's owner-visible records for a verified data access request."""
    if not workspace.user.is_active:
        return
    choices = settings(storage, workspace, available=False)
    yield {"record": "email_settings", "recipient": choices["recipient"], "pending": choices["pending"],
           "enabled_types": [item["value"] for item in choices["types"] if item["enabled"]]}
    # Use Activity's live owner/grant-scoped canonical joins for roots *and*
    # transitions, including records outside the first 100 shown on a deep link.
    base = _event_rows(workspace.id, True)
    visible_roots = base.with_only_columns(Event.id).where(Event.root_id.is_(None)).correlate(None)
    base = base.where(or_(Event.root_id.is_(None), Event.root_id.in_(visible_roots)))
    watermark = storage.scalar(select(func.max(Event.id)).where(Event.workspace_id == workspace.id)) or 0
    after = 0
    while after < watermark:
        page = storage.execute(base.where(Event.id > after, Event.id <= watermark)
                               .order_by(Event.id).limit(page_size)).all()
        if not page:
            break
        receipts = {d.event_id: d for d in storage.scalars(select(Delivery).where(
            Delivery.workspace_id == workspace.id, Delivery.event_id.in_([r.WorkspaceFeedEvent.id for r in page]),
        ))}
        for row in page:
            event = row.WorkspaceFeedEvent
            after = event.id
            if event.root_id is None:
                yield {"record": "activity", "entry": _entry(row, True)}
            elif event.transition in TRANSITIONS:
                yield {"record": "history", "entry_id": event.root_id,
                       "description": TRANSITIONS[event.transition], "occurred_at": event.occurred_at.isoformat()}
            if event.id in receipts:
                receipt = receipts[event.id]
                yield {"record": "email", "entry_id": event.root_id or event.id, "type": receipt.activity_type,
                       "state": receipt.state, "attempts": receipt.attempts,
                       "accepted_at": receipt.accepted_at.isoformat() if receipt.accepted_at else None}
