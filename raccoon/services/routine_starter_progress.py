"""Select what a Routines card can say about its first scheduled shuffle."""

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import NoResultFound

from raccoon.models.db import DeferredScheduleFire
from raccoon.services.routine_starter_proof_queries import MAX_STARTER_CARDS, select_starter_executions
from raccoon.services.starter_policy import STARTER_POLICY_VERSION
from raccoon.services.starter_provenance import STARTER_OUTCOME_VERSION, starter_incarnation
from raccoon.services.workspace_control import lock_claim_control, require_current_grant
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked


def _from_execution(execution):
    if execution.starter_outcome_version == STARTER_OUTCOME_VERSION:
        if execution.starter_outcome in {"unchanged", "skipped", "failed", "uncertain"}:
            return execution.starter_outcome
        if execution.starter_outcome == "rolled_back":
            return "failed"
    return {
        "queued": "delayed",
        "running": "running",
        "compensating": "running",
        "needs_attention": "uncertain",
    }.get(execution.state, "uncertain")


def _progress(state, execution=None):
    return {
        "state": state,
        "execution_id": execution.id if execution is not None else None,
        "changed_positions": execution.starter_changed_positions if state == "verified" else None,
    }


def _can_read_progress(storage, workspace_id, grant):
    if grant is None:
        return False
    try:
        control = lock_claim_control(storage, workspace_id, nowait=True)
        if control is None or control.blocks_spotify:
            return False
        require_current_grant(*grant, storage=storage, workspace_id=workspace_id)
    except (NoResultFound, SpotifyDispatchBlocked):
        return False
    return True


def starter_card_progress(storage, workspace_id, schedules, registrations, *, grant, preferred_id=None):
    starters = [schedule for schedule in schedules if schedule.starter_policy_version == STARTER_POLICY_VERSION]
    if not starters:
        return {}
    if not _can_read_progress(storage, workspace_id, grant):
        return {schedule.id: _progress("unavailable") for schedule in starters}

    # Put a deep-linked card inside the bounded lookup without reordering the list itself.
    if preferred_id is not None:
        starters.sort(key=lambda schedule: schedule.id != preferred_id)
    cards = starters[:MAX_STARTER_CARDS]
    keys = {row.id: starter_incarnation(row.id, row.created_at) for row in cards}
    runs = select_starter_executions(storage, workspace_id, tuple(keys.values()))
    deferred = dict(storage.execute(select(
        DeferredScheduleFire.schedule_id, func.max(DeferredScheduleFire.scheduled_for),
    ).where(DeferredScheduleFire.schedule_id.in_(keys))
        .group_by(DeferredScheduleFire.schedule_id)).tuples().all())

    results = {}
    for row in cards:
        first, latest = runs.get(keys[row.id], (None, None))
        timing = registrations[row.id].get("starter_timing") or {}
        latest_slot = (latest.scheduled_for or latest.started_at) if latest else None
        due = [deferred.get(row.id)]
        if timing.get("state") == "due" and timing.get("scheduled_for"):
            # The scheduling facade only forwards timezone-aware registration instants.
            due.append(datetime.fromisoformat(timing["scheduled_for"]))
        if first is not None:
            results[row.id] = _progress("verified", first)
        elif any(slot is not None and (latest_slot is None or slot > latest_slot) for slot in due):
            results[row.id] = _progress("delayed", latest)
        elif latest is not None:
            results[row.id] = _progress(_from_execution(latest), latest)
        else:
            state = {"future": "waiting", "due": "delayed", "missed": "delayed"}.get(timing.get("state"), "pending")
            results[row.id] = _progress(state)
    return results
