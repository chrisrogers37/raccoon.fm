"""Project committed routine facts into owner Activity. No playlist execution dependencies."""

from datetime import datetime, timezone

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import aliased

from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.activity_feed import email_enabled, insert_feed_event
from raccoon.models.db import JobExecution, db
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.activity_feed import _event_rows
from raccoon.services.activity_mail_fence import cancel_deliveries

TYPES = {
    "partial": "routine_partial", "unverified": "routine_unverified",
    "busy": "routine_busy", "unchanged": "routine_unchanged_failure",
}
THRESHOLDS = ("busy", "unchanged")
MEMBERSHIP = ("opened", "support", "repeat")


def _root(storage, workspace_id, execution_id):
    return storage.scalar(select(Event).where(
        Event.workspace_id == workspace_id, Event.source_kind == "execution",
        Event.source_id == str(execution_id), Event.transition == "recorded", Event.root_id.is_(None),
    ))


def _transition(storage, root, source, action, *, recovered=None):
    """Record a change proven by this slot, or by the recovery run that settled it."""
    execution_id, at = (source.id, source.observed_at) if recovered is None else (recovered.id, recovered.completed_at)
    if action == "corrected":
        # Serialize correction with enrollment and final message preparation.
        # A definitive refusal also rechecks this root before becoming retryable.
        storage.execute(select(Event.id).where(Event.workspace_id == root.workspace_id, Event.id == root.id)
                        .with_for_update(key_share=True))
        openings = select(Event.id).where(Event.workspace_id == root.workspace_id,
                                          Event.root_id == root.id, Event.transition == "opened")
        cancel_deliveries(storage, root.workspace_id, event_ids=openings)
    return insert_feed_event(storage.connection(), workspace_id=root.workspace_id,
                             source_kind="routine_incident", source_id=f"{root.id}.{execution_id}",
                             transition=action, type=root.type, occurred_at=at, root_id=root.id,
                             execution_id=execution_id, historical=source.historical or root.historical,
                             offer_email=source.email_enabled)


def _open(storage, source):
    root = _root(storage, source.workspace_id, source.id)
    if root is None:
        return None
    if root.state is not None:
        existing = _episode(storage, source)
        if existing:
            return existing
        # A late correction can invalidate the opening on this run. Keep
        # its permanent link and open a distinct episode on newly proven evidence.
        last = storage.scalar(select(func.max(Event.id)).where(
            Event.workspace_id == source.workspace_id, Event.execution_id == source.id,
            Event.transition == "opened",
        ))
        key = f"{source.id}.{source.outcome}.{last or 0}"
        insert_feed_event(storage.connection(), workspace_id=source.workspace_id, source_kind="routine_episode",
                          source_id=key, transition="recorded", type=TYPES[source.outcome], execution_id=source.id,
                          occurred_at=source.observed_at, state="open", historical=source.historical)
        root = storage.scalar(select(Event).where(Event.workspace_id == source.workspace_id,
                                                  Event.source_kind == "routine_episode", Event.source_id == key))
    else:
        root.type, root.state, root.historical = TYPES[source.outcome], "open", source.historical
        storage.flush()
    _transition(storage, root, source, "opened")
    return root


def _scope(source):
    return (Slot.workspace_id == source.workspace_id, Slot.schedule_id == source.schedule_id)


def _slot_order(row):
    # Final holds and busy expiries outrank provisional capacity history.
    return row.accepted.desc(), (row.outcome == "held").desc(), (row.outcome == "busy").desc(), row.id


def _canonical_slot_id():
    candidate = aliased(Slot)
    return select(candidate.id).where(
        candidate.workspace_id == Slot.workspace_id, candidate.schedule_id == Slot.schedule_id,
        candidate.due == Slot.due,
    ).order_by(*_slot_order(candidate)).limit(1).correlate(Slot).scalar_subquery()


def _slot(storage, source, due):
    if due is None:
        return None
    return storage.scalar(select(Slot).where(*_scope(source), Slot.due == due)
                          .order_by(*_slot_order(Slot)).limit(1))


def _previous(storage, source):
    if not source.cadence:
        return None
    due = storage.scalar(select(Slot.due).where(*_scope(source), Slot.cadence == source.cadence,
                                                Slot.next_due == source.due).order_by(Slot.due.desc()).limit(1))
    return _slot(storage, source, due)


def _connected(storage, opening, member):
    """Immutable history is membership evidence only within the current canonical streak."""
    if opening.id == member.id:
        return True
    if not _same_streak(member, opening):
        return False
    lower, upper = sorted((opening.due, member.due))
    boundary = select(Slot.id).where(
        *_scope(member), Slot.due.between(lower, upper),
        or_(Slot.outcome != member.outcome, Slot.cadence.is_distinct_from(member.cadence),
            Slot.reason.is_distinct_from(member.reason)),
        Slot.id == _canonical_slot_id(),
    ).limit(1)
    return storage.scalar(boundary) is None


def _episode(storage, source):
    """Keep historic links but attach new facts only across an uninterrupted streak."""
    children = select(Event.root_id).where(
        Event.workspace_id == source.workspace_id, Event.execution_id == source.id,
        Event.source_kind == "routine_incident", Event.transition.in_(MEMBERSHIP),
    )
    child = aliased(Event)
    corrected = select(child.id).where(
        child.workspace_id == Event.workspace_id, child.root_id == Event.id,
        child.source_kind == "routine_incident", child.transition == "corrected",
    ).exists()
    settled_opening = select(child.id).where(
        child.workspace_id == Event.workspace_id, child.root_id == Event.id, child.type == TYPES["unverified"],
        child.transition == "resolved", child.execution_id == Event.execution_id,
    ).exists()
    candidates = select(Event, Slot).join(Slot, Slot.id == Event.execution_id).where(
        Event.id.in_(children), Event.workspace_id == source.workspace_id, *_scope(source),
        Event.type == TYPES[source.outcome], ~corrected, ~settled_opening,
    ).order_by(Event.id.desc())
    return next((root for root, opening in storage.execute(candidates) if _connected(storage, opening, source)), None)


def _add_member(storage, root, source):
    present = storage.scalar(select(Event.id).where(
        Event.workspace_id == root.workspace_id, Event.root_id == root.id, Event.execution_id == source.id,
        Event.transition.in_(MEMBERSHIP),
    ).limit(1))
    if present is None:
        _transition(storage, root, source, "repeat")


def _join_episodes(storage, roots, cause):
    """Keep the first published opening when late evidence connects two episodes."""
    by_id = {root.id: root for root in roots}
    if len(by_id) < 2:
        return next(iter(by_id.values()), None)
    # A recorded run can predate a different run whose opening was already
    # published. Prefer the original opening's identity, including in mail.
    first = storage.scalar(select(Event.root_id).where(Event.workspace_id == cause.workspace_id,
                                                       Event.root_id.in_(by_id), Event.transition == "opened")
                           .order_by(Event.id).limit(1))
    survivor = by_id.pop(first)
    for other in by_id.values():
        history = storage.execute(select(Event, Slot).join(Slot, Slot.id == Event.execution_id).where(
            Event.workspace_id == cause.workspace_id, Slot.workspace_id == cause.workspace_id,
            Event.root_id == other.id, Event.transition.in_((*MEMBERSHIP, "held", "resolved")),
        ).order_by(Event.id))
        for event, member in history:
            if event.transition in ("held", "resolved"):
                _transition(storage, survivor, member, event.transition)
                if event.transition == "resolved":
                    survivor.state = "resolved"
            else:
                _add_member(storage, survivor, member)
        _transition(storage, other, cause, "corrected")
        other.state = "resolved"
    return survivor


def _same_streak(source, neighbor):
    return (neighbor is not None and source.cadence is not None and
            (neighbor.cadence, neighbor.outcome, neighbor.reason) == (source.cadence, source.outcome, source.reason))


def _pair(storage, current, cause):
    if current.outcome not in THRESHOLDS:
        return
    previous = _previous(storage, current)
    if not _same_streak(current, previous):
        return
    roots = [root for slot in (previous, current) if (root := _episode(storage, slot)) is not None]
    root = _join_episodes(storage, roots, cause)
    if root is None:
        root = _open(storage, current)
        if root is None:
            return
        _transition(storage, root, previous, "support")
        # A delayed fact can establish a pair that recovered before this worker saw it.
        success = storage.scalar(select(Slot).where(*_scope(current), Slot.due > current.due,
                                                     Slot.outcome == "success").order_by(Slot.due).limit(1))
        if success is not None:
            root.state = "resolved"
            _transition(storage, root, success, "resolved")
    else:
        _add_member(storage, root, previous)
        _add_member(storage, root, current)


def _reconcile_openings(storage, source):
    originals = select(Slot.id).where(*_scope(source), Slot.due == source.due)
    affected = select(Event.root_id).where(
        Event.workspace_id == source.workspace_id, Event.source_kind == "routine_incident",
        Event.execution_id.in_(originals), Event.transition.in_(MEMBERSHIP),
    )
    for root in storage.scalars(select(Event).where(
        Event.workspace_id == source.workspace_id, Event.id.in_(affected),
    )):
        corrected = storage.scalar(select(Event.id).where(Event.workspace_id == source.workspace_id,
                                                         Event.root_id == root.id, Event.transition == "corrected"))
        if corrected or (root.type == TYPES["unverified"] and root.state == "resolved"):
            continue
        original = storage.get(Slot, root.execution_id)
        if original is None:
            continue
        current = _slot(storage, original, original.due)
        valid = current and TYPES.get(current.outcome) == root.type and original.id == current.id
        if valid and current.outcome in THRESHOLDS:
            valid = _same_streak(current, _previous(storage, current))
        members = select(Event.execution_id).where(
            Event.workspace_id == root.workspace_id, Event.root_id == root.id,
            Event.transition.in_(MEMBERSHIP),
        )
        if valid:
            # A replaced repeat can divide an otherwise legitimate episode.
            # Reconsider the opposite side of the break without invalidating
            # the original opening or its delivery receipt.
            if _same_streak(current, source) or source.due == current.due:
                continue
            if not _transition(storage, root, source, "member_corrected"):
                # The same source can rejoin, then divide the streak again. Its
                # old history entry remains valid; rebuild only unassigned facts.
                neighbor = (_slot(storage, source, source.next_due) if current.due < source.due
                            else _previous(storage, source))
                if not _same_streak(current, neighbor) or _episode(storage, neighbor) is not None:
                    continue
            displaced = Slot.due > source.due if current.due < source.due else Slot.due < source.due
            replay = select(Slot.id).where(*_scope(source), Slot.id.in_(members), displaced)
        else:
            action = "resolved" if root.type == TYPES["unverified"] and source.outcome in (
                "success", "restored", "partial", "unchanged",
            ) else "corrected"
            if not _transition(storage, root, source, action):
                continue
            root.state = "resolved"
            replay = select(Slot.id).where(*_scope(source), Slot.id.in_(members), Slot.id != source.id)
        if root.type in (TYPES["busy"], TYPES["unchanged"], TYPES["unverified"]):
            storage.execute(update(Slot).where(Slot.id.in_(replay)).values(pending=True))


def _held(storage, source):
    # A shared target can be held by another workspace. Only a local opening
    # may gain a history entry or reveal a link to its underlying operation.
    blocker = storage.scalar(select(Slot).where(Slot.workspace_id == source.workspace_id, Slot.id == source.blocker))
    root = _episode(storage, blocker) if blocker and blocker.outcome in ("partial", "unverified") else None
    if root is not None:
        _transition(storage, root, source, "held")


def _resolve_restored(storage, root, source):
    members = select(Event.execution_id).where(Event.workspace_id == source.workspace_id, Event.root_id == root.id,
                                               Event.transition.in_(("opened", "repeat")))
    outstanding = select(Slot.id).where(Slot.workspace_id == source.workspace_id, Slot.id.in_(members),
                                        Slot.outcome == "unverified", Slot.recovery_execution_id.is_(None))
    if storage.scalar(outstanding.limit(1)) is not None:
        return
    recovered = storage.scalar(select(JobExecution).where(JobExecution.workspace_id == source.workspace_id,
                                                          JobExecution.id == source.recovery_execution_id))
    if recovered is not None:
        root.state = "resolved"
        _transition(storage, root, source, "resolved", recovered=recovered)


def _project(storage, source):
    canonical = _slot(storage, source, source.due)
    if canonical is None or canonical.id != source.id:
        return
    _reconcile_openings(storage, source)
    successor = _slot(storage, source, source.next_due)
    if source.outcome in ("partial", "unverified"):
        root = _episode(storage, source)
        if source.outcome == "unverified" and (root is None or root.state == "open"):
            roots = [root] if root is not None else []
            for slot in (_previous(storage, source), successor):
                if _same_streak(source, slot):
                    related = _episode(storage, slot)
                    if related is not None and related.state == "open":
                        roots.append(related)
            root = _join_episodes(storage, roots, source)
        if root is None:
            root = _open(storage, source)
        else:
            _add_member(storage, root, source)
        if root:
            if source.outcome == "unverified" and source.recovery_execution_id is not None:
                _resolve_restored(storage, root, source)
            # A held skip in a different routine can be captured and drained first.
            held_slots = storage.scalars(select(Slot).where(
                Slot.workspace_id == source.workspace_id, Slot.blocker == source.id,
                Slot.outcome == "held", Slot.id == _canonical_slot_id(),
            )).all()
            episode = _episode(storage, source) if held_slots else None
            if episode is not None:
                for held in held_slots:
                    _transition(storage, episode, held, "held")
    elif source.outcome == "held" and source.blocker is not None:
        _held(storage, source)
    elif source.outcome == "success":
        for root in storage.scalars(select(Event).join(Slot, Slot.id == Event.execution_id).where(
            *_scope(source), Event.workspace_id == source.workspace_id, Event.root_id.is_(None),
            Event.type.in_((TYPES["busy"], TYPES["unchanged"])), Event.state == "open", Slot.due < source.due,
        )):
            root.state = "resolved"
            _transition(storage, root, source, "resolved")
    # The opening of an incident queues itself. A run that repeats an unverified one needs a look of its own.
    if source.outcome not in ("admitted", "partial") and source.email_enabled:
        root = _root(storage, source.workspace_id, source.id)
        if root and not root.historical and root.state is None and email_enabled():
            # Read one column: the row also carries the run's playlist journal.
            status = storage.scalar(select(JobExecution.status).where(JobExecution.id == source.id))
            # A closed Drip gate is the owner's own choice. A run that never started can be a problem to tell of.
            if status is not None and (status != "skipped" or not source.accepted):
                root.email_pending = True
    _pair(storage, source, source)
    if successor is not None:
        _pair(storage, successor, source)


def drain_routine_incidents(storage=None, *, limit=100):
    """Project a bounded batch; the pending source survives a crash before commit."""
    storage = db.session if storage is None else storage
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Invalid routine incident page size")
    # Claim one workspace per transaction. This serializes changes to a streak
    # and links across routines, without locking the scheduler's admission scope.
    owners = storage.scalars(select(Slot.workspace_id).where(Slot.pending.is_(True))
                             .group_by(Slot.workspace_id).order_by(func.min(Slot.id)).limit(limit)).all()
    for owner in owners:
        if storage.get_bind().dialect.name == "postgresql" and not storage.scalar(
            select(func.pg_try_advisory_xact_lock(0x302001, owner))
        ):
            continue
        sources = storage.scalars(select(Slot).where(Slot.workspace_id == owner, Slot.pending.is_(True))
                                  .order_by(Slot.due, Slot.id).limit(limit).with_for_update()).all()
        for source in sources:
            _project(storage, source)
            source.pending = False
        storage.commit()
        return len(sources)
    storage.commit()
    return 0


def review_partial(storage, workspace_id, entry_id, *, now=None):
    query = _event_rows(workspace_id, True).where(
        Event.id == entry_id, Event.root_id.is_(None), Event.type == "routine_partial",
        Event.state.in_(("open", "reviewed")),
    ).with_for_update(of=Event)
    row = storage.execute(query).one_or_none()
    if row is None:
        return False
    root = row.WorkspaceFeedEvent
    if root.state != "reviewed":
        root.state = "reviewed"
        insert_feed_event(storage.connection(), workspace_id=workspace_id, source_kind="owner_review",
                          source_id=str(root.id), transition="reviewed", type=root.type,
                          occurred_at=now or datetime.now(timezone.utc), root_id=root.id, historical=root.historical)
    return True
