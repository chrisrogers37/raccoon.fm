"""Project live feed events and deliver the selected owner mail independently of playlist work."""

from contextlib import ExitStack
from datetime import timedelta, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flask import current_app
from sqlalchemy import and_, case, null, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from raccoon.enums import ActivityType
from raccoon.models.activity_email import UNSUBMITTED
from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import RUN_LOG_TYPES, manual_collect_failure, manual_run_completed
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import JobExecution, Schedule, Workspace, db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.account_closure import lock_account, utcnow
from raccoon.services.activity_email import eligible_recipient, transport_for_owner
from raccoon.services.activity_email_message import render_activity_message
from raccoon.services.activity_feed import PROBLEM_MAIL, lookup_entry
from raccoon.services.activity_mail_fence import mail_lock_busy, try_mail_submission
from raccoon.services.base import begin_sqlite_write
from raccoon.services.blocking_incidents import BlockingIncident, report_blocking_incident
from raccoon.services.email_delivery import (
    EmailAcceptance,
    EmailTransportError,
    PermanentEmailRefusal,
    TransientEmailRefusal,
    log_unconfirmed_email,
)
from raccoon.services.execution_result_service import GRAPH_SKIP_REASONS
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.routine_graph_runtime import stops_others
from raccoon.services.scheduler_service import EXECUTION_TIME
from raccoon.services.workspace_control import lock_control

MAX_ATTEMPTS = 3
RESERVATION = timedelta(seconds=30)
# These open once per episode, so each is news. The other types need a look at the routine's runs before.
_PROBLEM_EPISODES = frozenset({"routine_unverified", "connection_paused"})
_PROBLEM_TYPES = RUN_LOG_TYPES | {"routine_partial", "routine_unchanged_failure", "routine_busy"} | _PROBLEM_EPISODES
# Why a scheduled run never started: what waits for somebody, and what usually passes by itself. A broken connection
# has its own mail, and pausing or changing a routine records no skip, unless it stops others that are linked to it.
_WAITING_SKIPS = ("invalid_schedule", "needs_attention")
_PASSING_SKIPS = ("busy", "misfire", "fire_conflict", "outstanding_operation_limit")
# How a queued run ends when its routine was paused or changed before the worker took it.
_OWNER_STOPS = ("schedule_disabled", "configuration_changed", "review_changed")
_NEVER_STARTED = and_(JobExecution.kind.is_(None), JobExecution.status == "skipped")


def _owner_lock(storage, workspace_id):
    # All consent, account lifecycle, and grant writers take these locks in this order.
    if storage.get_bind().dialect.name == "sqlite":
        begin_sqlite_write(storage)
    user_id = storage.scalar(select(Workspace.user_id).where(Workspace.id == workspace_id))
    if user_id is None:
        return False
    user = lock_account(storage, user_id)
    if user is None or not user.is_active:
        return False
    lock_control(storage, workspace_id, shared=True)
    return True


def _lock_opening_root(storage, event):
    if event.root_id is not None:
        storage.execute(select(Event.id).where(Event.workspace_id == event.workspace_id, Event.id == event.root_id)
                        .with_for_update(read=True))


def _routine_mail_allowed(storage, event, entry):
    """Recheck pre-upgrade markers and unsubmitted mail against the worker's final proof."""
    if manual_collect_failure(event.type, entry.get("triggered_by")):
        return False
    if event.type not in RUN_LOG_TYPES:
        return True
    # lookup_entry resolves origin from the scheduled slot, receipt, command or legacy summary.
    if entry.get("triggered_by") == "scheduler":
        return True
    if (event.type != ActivityType.SCHEDULE_RUN or entry.get("triggered_by") != "manual"
            or not entry["run"] or entry["run"]["status"] != "success"):
        return False
    run = storage.execute(select(
        JobExecution.id, JobExecution.completed_at, JobExecution.status, JobExecution.state, JobExecution.journal,
    ).where(
        JobExecution.workspace_id == event.workspace_id, JobExecution.id == event.execution_id,
        JobExecution.kind == "schedule_run", JobExecution.scheduled_for.is_(None),
    )).one_or_none()
    if run is None or not manual_run_completed(run):
        return False
    from raccoon.services.owner.routines import routine_evidence

    try:
        effect, _, _ = routine_evidence(run.id, run.state, run.journal)
    except (TypeError, ValueError, AttributeError, KeyError):
        # A malformed old receipt must neither produce an email nor stall the rest of the queue.
        return False
    return effect in ("target_verified", "unchanged_verified", "inbox_verified")


def _is_news(storage, event, since):
    """Whether this scheduled run tells the owner of a problem that no email has told them of yet.

    A run that needs review always does. A run that fails, or cannot start until somebody acts, does unless an email
    has gone out for one of these. A run missed for a reason that passes by itself does the second time in a row,
    unless an email has gone out for one of either kind. A good run, also by hand, and a change to the routine start
    anew. A run that waits for the review of an operation does not, once an email has said that the operation needs
    it, or that another run on the same playlist waits for it.
    A graph of linked routines that cannot start at all is told of by its first routine, unless an email has gone out
    for that. A routine that did not start because of another one never is news: the other one is.
    Nothing from before ``since``, when the choice took effect, counts.
    """
    code = JobExecution.result_json["schedule_skip_code"].as_string()
    kind = case(
        (and_(_NEVER_STARTED, code.in_(_PASSING_SKIPS)), "passing"),
        (and_(_NEVER_STARTED, code.in_(_WAITING_SKIPS)), "lasting"),
        (and_(_NEVER_STARTED, code.in_(tuple(GRAPH_SKIP_REASONS)), select(RoutineGraph.id).where(
            RoutineGraph.workspace_id == JobExecution.workspace_id, RoutineGraph.anchor_id == JobExecution.schedule_id,
        ).exists()), "stopped"),
        # A closed Drip gate, a run canceled while queued, and one whose routine was paused or changed while queued.
        (or_(JobExecution.status == "skipped", Slot.outcome == "admitted",
             and_(Slot.reason.in_(_OWNER_STOPS), Schedule.definition_changed_at > EXECUTION_TIME)), null()),
        (or_(Slot.outcome == "partial", JobExecution.status.in_(("failed", "failed_rolled_back"))), "lasting"),
        (JobExecution.status == "success", "good"),
    )
    runs = select(
        JobExecution.schedule_id, JobExecution.state, EXECUTION_TIME.label("at"),
        Schedule.definition_changed_at.label("changed"), kind.label("kind"), Slot.blocker,
        Schedule.target_playlist_id.label("playlist"),
    ).select_from(JobExecution).outerjoin(Slot, Slot.id == JobExecution.id).outerjoin(
        Schedule, Schedule.id == JobExecution.schedule_id,
    ).where(JobExecution.workspace_id == event.workspace_id, or_(JobExecution.kind == "schedule_run", _NEVER_STARTED))
    run = storage.execute(runs.where(JobExecution.id == event.execution_id)).one_or_none()
    if run is None or run.kind not in ("lasting", "passing", "stopped"):
        return False
    if run.schedule_id is None or run.state == "needs_attention":
        # A deleted routine leaves no run before this one. One that needs review waits until somebody looks.
        return True
    # An unconfirmed email may have arrived. One too many is better than none.
    sent = and_(Delivery.created_at > since, Delivery.state.not_in(("canceled", "refused", "unknown")))
    # The email of a scheduled run says how it ended, and its entry lists all its playlists. Any other operation is
    # mailed when it is accepted, if at all, and has no slot. The first run on each playlist that waits tells of it.
    review = select(Delivery.id).join(Event, and_(
        Event.workspace_id == Delivery.workspace_id, Event.id == Delivery.event_id,
    )).join(Slot, Slot.id == Event.execution_id).outerjoin(Schedule, Schedule.id == Slot.schedule_id).where(
        Delivery.workspace_id == event.workspace_id, Event.id != event.id,
        or_(Slot.id == run.blocker, and_(Slot.blocker == run.blocker, Schedule.target_playlist_id == run.playlist)),
        sent,
    )
    if run.blocker is not None and storage.scalar(review.limit(1)) is not None:
        return False
    runs = runs.where(JobExecution.schedule_id == run.schedule_id)
    good = storage.scalar(runs.with_only_columns(EXECUTION_TIME).where(kind == "good", EXECUTION_TIME < run.at)
                          .order_by(EXECUTION_TIME.desc()).limit(1))
    changed = run.changed if run.changed and run.changed <= run.at else None
    anew = max((at for at in (good, changed) if at), default=None)
    # A run started by hand has no slot and counts only when it was good.
    problems = runs.where(Slot.id.is_not(None), *([EXECUTION_TIME > anew] if anew else []))
    told = problems.join(Event, and_(Event.workspace_id == JobExecution.workspace_id,
                                     Event.execution_id == JobExecution.id)).join(
        Delivery, and_(Delivery.workspace_id == Event.workspace_id, Delivery.event_id == Event.id),
    ).where(Event.id != event.id, sent)
    # One missed time can have several records. An email for one of them is enough.
    before = or_(EXECUTION_TIME == run.at, and_(
        EXECUTION_TIME < run.at, kind.in_(("lasting", "passing") if run.kind == "passing" else (run.kind,)),
    ))
    if storage.execute(told.where(before).limit(1)).first() is not None:
        return False
    return run.kind != "passing" or storage.execute(problems.where(
        EXECUTION_TIME < run.at, EXECUTION_TIME > since, kind.in_(("lasting", "passing")),
    ).limit(1)).first() is not None


def _time_zone(storage, workspace_id, run):
    """The zone in which the routine of this run keeps its times, else UTC."""
    if not run or run["schedule_id"] is None:
        return timezone.utc
    name = storage.scalar(select(Schedule.timezone).where(
        Schedule.id == run["schedule_id"], Schedule.workspace_id == workspace_id))
    try:
        return ZoneInfo(name or current_app.config.get("SCHEDULER_TIMEZONE", "UTC"))
    except (ValueError, ZoneInfoNotFoundError):
        return timezone.utc


def _message(storage, event, key):
    if event.historical:
        return None
    aside = False
    if event.transition == "opened":
        root_id = event.root_id or event.id
        corrected = select(Event.id).where(Event.workspace_id == event.workspace_id,
                                          Event.root_id == root_id, Event.transition == "corrected")
        if storage.scalar(corrected.limit(1)) is not None:
            return None
    elif event.transition == "recorded" and event.root_id is None and event.state is None:
        root_id = event.id
        # The choice for every run leaves these out: an incident has its own mail, and a run that never started was no
        # run. An incident knows scheduled runs only, so a good run by hand does not end it.
        aside = event.execution_id is not None and storage.scalar(select(or_(
            select(Event.id).where(
                Event.workspace_id == event.workspace_id, Event.execution_id == event.execution_id,
                Event.source_kind == "routine_incident", Event.transition.in_(("repeat", "held", "opened")),
            ).exists(),
            select(JobExecution.id).where(JobExecution.id == event.execution_id, _NEVER_STARTED).exists(),
        )))
    else:
        return None
    recipient = None if aside else eligible_recipient(
        storage, event.workspace_id, event.type, event.occurred_at,
    )
    if recipient is None and event.type in _PROBLEM_TYPES:
        recipient = eligible_recipient(storage, event.workspace_id, PROBLEM_MAIL, event.occurred_at)
        if recipient is not None and event.type not in _PROBLEM_EPISODES and not _is_news(
            storage, event, recipient.since,
        ):
            return None
    if recipient is None:
        return None
    entry = lookup_entry(storage, event.workspace_id, entry_id=root_id, show_spotify=True)
    if entry is None or entry["type"] != event.type or not _routine_mail_allowed(storage, event, entry):
        return None
    run = entry.get("run")
    msg = render_activity_message(
        entry, recipient.address, key, stops_others=bool(run) and stops_others(storage, event.workspace_id, run["id"]),
        zone=_time_zone(storage, event.workspace_id, run),
    )
    config = current_app.config
    backend = config.get("EMAIL_TRANSPORT_BACKEND", "disabled")
    sender = (config.get("EMAIL_FROM") or "").strip().lower()
    smtp_endpoint = [config.get("EMAIL_SMTP_HOST"), str(config.get("EMAIL_SMTP_PORT")),
                     config.get("EMAIL_SMTP_USERNAME")] if backend == "smtp" else []
    payload = [key, backend, sender, smtp_endpoint, msg.recipient, msg.subject, msg.body]
    return recipient, msg, fingerprint(payload)


def _discard_paused_deliveries(limit):
    """Cancel one page of unsubmitted intents during an independent mail rollback."""
    with Session(db.engine) as storage, storage.begin():
        if db.engine.dialect.name == "sqlite":
            begin_sqlite_write(storage)
        page = select(Delivery.id).where(Delivery.state.in_(UNSUBMITTED)).order_by(Delivery.id).limit(limit)
        page = page.with_for_update(skip_locked=True)
        storage.execute(update(Delivery).where(Delivery.id.in_(page), Delivery.state.in_(UNSUBMITTED))
                        .values(state="canceled").execution_options(synchronize_session=False))


def reconcile_activity_email(*, limit=100):
    """Consume bounded per-event markers. Late commits never fall behind a watermark."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid Activity email reconciliation limit")
    if transport_for_owner(current_app.config) is None:
        _discard_paused_deliveries(limit)
        with Session(db.engine) as storage, storage.begin():
            page = select(Event.id).where(Event.email_pending.is_(True)).order_by(Event.id).limit(limit)
            storage.execute(update(Event).where(Event.id.in_(page.with_for_update(skip_locked=True)))
                            .values(email_pending=False).execution_options(synchronize_session=False))
        return 0
    with Session(db.engine) as storage:
        events = storage.execute(select(Event.workspace_id, Event.id).where(Event.email_pending.is_(True))
                                 .order_by(Event.id).limit(limit)).all()
    enrolled = 0
    for owner_id, event_id in events:
        with Session(db.engine) as storage, storage.begin():
            active = _owner_lock(storage, owner_id)
            event = storage.scalar(select(Event).where(Event.workspace_id == owner_id, Event.id == event_id,
                                                       Event.email_pending.is_(True)).with_for_update(skip_locked=True))
            if event is None:
                continue
            event.email_pending = False
            if not active:
                continue
            _lock_opening_root(storage, event)
            key = "activity-" + uuid4().hex
            result = _message(storage, event, key)
            if result is None:
                continue
            recipient, _, digest = result
            now = utcnow()
            insert = postgresql.insert if storage.get_bind().dialect.name == "postgresql" else sqlite.insert
            enrolled += storage.execute(insert(Delivery.__table__).values(
                workspace_id=owner_id, event_id=event_id, activity_type=event.type, delivery_key=key,
                request_hash=digest, recipient_version=recipient.recipient_version,
                preference_version=recipient.preference_version, state="pending", attempts=0,
                created_at=now, available_at=now,
            ).on_conflict_do_nothing(index_elements=["workspace_id", "event_id"])).rowcount
    return enrolled


def _claim():
    with Session(db.engine) as storage, storage.begin():
        if db.engine.dialect.name == "sqlite":
            begin_sqlite_write(storage)
        now = utcnow()
        row = storage.scalar(select(Delivery).where(Delivery.state.in_(UNSUBMITTED), Delivery.available_at <= now)
                             .order_by(Delivery.available_at, Delivery.id).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        # A crashed or contended preparation can be reclaimed. available_at is
        # also the reservation's compare-and-swap token.
        row.available_at = now + RESERVATION
        return row.workspace_id, row.event_id, row.delivery_key, row.available_at


def _checked_message(storage, owner_id, event_id, key, reservation=None):
    active = _owner_lock(storage, owner_id)
    event = storage.scalar(select(Event).where(Event.workspace_id == owner_id, Event.id == event_id)
                           .with_for_update(read=True))
    if event is not None:
        _lock_opening_root(storage, event)
    query = select(Delivery).where(Delivery.workspace_id == owner_id, Delivery.event_id == event_id,
                                   Delivery.delivery_key == key)
    if reservation is not None:
        query = query.where(Delivery.state.in_(UNSUBMITTED), Delivery.available_at == reservation)
    row = storage.scalar(query.with_for_update())
    if row is None:
        return None, None
    result = _message(storage, event, key) if active and event else None
    if result is not None:
        recipient, message, digest = result
        if (row.activity_type == event.type and row.request_hash == digest
                and row.preference_version == recipient.preference_version
                and row.recipient_version == recipient.recipient_version):
            return row, (recipient.user_id, message)
    return row, None


def _deliver(claim):
    owner_id, event_id, key, reservation = claim
    with ExitStack() as submission:
        with Session(db.engine) as storage, storage.begin():
            row, prepared = _checked_message(storage, owner_id, event_id, key, reservation)
            if row is None:
                return "canceled"
            transport = transport_for_owner(current_app.config)
            if prepared is None or transport is None:
                row.state = "canceled"
                return row.state
            user_id, msg = prepared
            if not submission.enter_context(try_mail_submission(user_id)):
                return None
            row.state = "unknown"
            row.attempts += 1
            row.submitted_at = utcnow()
            attempt = row.attempts
        # The committed attempt may now finish even if Spotify reports a failure.
        # Only the independent mail fence spans provider I/O.
        try:
            receipt = transport(msg)
            if not isinstance(receipt, EmailAcceptance):
                raise EmailTransportError("The transport returned no receipt")
        except Exception as error:
            if isinstance(error, TransientEmailRefusal) and attempt < MAX_ATTEMPTS:
                state = "retryable"
            else:
                log_unconfirmed_email("Activity", error)
                if not isinstance(error, (TransientEmailRefusal, PermanentEmailRefusal)):
                    return "unknown"
                state = "refused"
        else:
            state = "accepted"

    # A change or erasure can win the race after the provider responds. Never
    # resurrect an erased row or make an ineligible refusal retryable.
    try:
        with Session(db.engine) as storage, storage.begin():
            if state == "retryable":
                row, prepared = _checked_message(storage, owner_id, event_id, key)
                if prepared is None or transport_for_owner(current_app.config) is None:
                    state = "canceled"
            else:
                row = storage.scalar(select(Delivery).where(Delivery.workspace_id == owner_id,
                                                            Delivery.delivery_key == key).with_for_update())
            if row is None or row.state != "unknown" or row.attempts != attempt:
                return "canceled"
            row.state = state
            if state == "retryable":
                row.available_at = utcnow() + timedelta(minutes=2 ** (attempt - 1))
            elif state == "accepted":
                row.accepted_at = utcnow()
                row.provider, row.provider_receipt = receipt.provider, receipt.receipt_id
        return state
    except Exception as error:
        # Failed receipt commit after provider contact. Keep the durable fence.
        log_unconfirmed_email("Activity", error)
        return "unknown"


def drain_activity_deliveries(*, limit=5):
    """Try up to limit eligible submissions. Unknown acceptance always awaits reconciliation."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid Activity email dispatch limit")
    counts = dict.fromkeys(("accepted", "unknown", "retryable", "canceled", "refused"), 0)
    if transport_for_owner(current_app.config) is None:
        return counts
    for _ in range(limit):
        claim = None
        try:
            claim = _claim()
            if claim is None:
                break
            result = _deliver(claim)
        except OperationalError as error:
            if not mail_lock_busy(error):
                raise
            if claim is None:
                break  # The queue itself is busy. Try again next tick.
            continue  # This preparation's reservation expires without an attempt.
        if result is not None:
            counts[result] += 1
    if counts["unknown"] or counts["refused"]:
        report_blocking_incident(BlockingIncident.EMAIL_UNAVAILABLE)
    return counts
