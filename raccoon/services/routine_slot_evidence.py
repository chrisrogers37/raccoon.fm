"""Capture final scheduled observations without performing any notification or playlist work."""

import re
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from zoneinfo import ZoneInfoNotFoundError

from flask import current_app, has_app_context
from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from raccoon.models.activity_feed import email_enabled
from raccoon.models.db import JobExecution, Schedule
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.execution_result_service import (
    SCHEDULE_SKIP_REASONS,
    serialize_execution_detail,
    serialize_starter_outcome,
)
from raccoon.services.scheduled_admission import build_cadence


def _records(items):
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _object(value):
    return value if isinstance(value, dict) else {}


def classify(run):
    """Use final resource observations ahead of status labels and interim summaries."""
    journal = _object(run.journal)
    final = _object(journal.get("result"))
    if run.completed_at is None or run.state not in {"succeeded", "failed", "rolled_back", "needs_attention"}:
        return "admitted", None
    starter = serialize_starter_outcome(run).get("starter_outcome")
    # Starter terminal proof survives journal compaction. Its verified restoration
    # supersedes forward batches that recorded changes before compensation.
    if starter == "rolled_back" and run.state == "rolled_back":
        return "restored", None
    if starter in ("verified", "unchanged") and run.state == "succeeded":
        return "success", None
    operation = _object(final.get("operation"))
    detail = serialize_execution_detail(final.get("result_detail") if final else run.result_json)
    steps = detail["steps"] if detail.get("execution_id") == run.id and detail.get("run_state") != "running" else []
    resources = _records(operation.get("resources")) + [fact for step in steps for fact in step["resources"]]
    books = _records(operation.get("bookkeeping")) + [fact for step in steps for fact in step["bookkeeping"]]
    batches = [b for key in ("plans", "compensation") for plan in _records(journal.get(key))
               for b in _records(plan.get("batches"))]
    if (any(f.get("dispatched") is True and f.get("status") == "unknown" for f in resources)
            or any(b.get("state") == "dispatched" for b in batches)):
        return "unverified", None
    if (starter == "uncertain" and run.state == "succeeded"
            and (any(b.get("state") == "acknowledged" for b in batches)
                 or any(fact.get("dispatched") is True for fact in resources))):
        # An inferred acknowledgement can settle the worker without proving its write.
        return "unverified", None
    if any(b.get("state") == "acknowledged" for b in batches) and not resources:
        return "unverified", None
    affected = any(
        fact.get("status") in ("complete", "failed") and type(fact.get("affected_count")) is int
        and fact["affected_count"] > 0
        for fact in [*resources, *(b for b in books if b.get("kind") in ("pending_stage", "pending_promotion"))]
    )
    if run.state == "succeeded" and steps and detail["outcome"] == "complete" and final.get("success") is not False:
        return "success", None
    if affected:
        return "partial", None
    if any(f.get("status") == "restored" for f in resources):
        return "restored", None
    # A closed Drip step can follow a committed Collect in a composite run.
    # Only a gate with no preceding effects is an ordinary skip.
    if run.status == "skipped" or final.get("skipped_reason") == "drip_disabled":
        return "other", None
    code = final.get("error_code") or operation.get("error_code")
    # A stable producer reason plus settled zero-effect evidence. A failed
    # resource can retain verified progress; its unabridged fact carries the count.
    confirmed_zero = all(
        f.get("dispatched") is False or f.get("affected_count") == 0 or
        (f.get("status") == "failed" and any(
            raw.get("resource") == f.get("resource") and raw.get("affected_count") == 0
            for raw in _records(operation.get("resources"))
        )) for f in resources
    )
    preflight = final.get("execution_state") == "not_started" and not batches
    if (run.state == "failed" and isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code)
            and confirmed_zero and (preflight or bool(steps and resources))
            and not any(f.get("status") == "unknown" for f in [*resources, *books])):
        return "unchanged", code
    return "other", None


def _cadence(connection, run, due):
    row = connection.execute(select(Schedule.__table__).where(
        Schedule.id == run.schedule_id, Schedule.workspace_id == run.workspace_id,
    )).mappings().one_or_none()
    if row is None or due < row["created_at"] or (row["definition_changed_at"] and due < row["definition_changed_at"]):
        return None, None
    zone = current_app.config.get("SCHEDULER_TIMEZONE", "UTC") if has_app_context() else "UTC"
    try:
        cadence = build_cadence(SimpleNamespace(**row), zone)
        if cadence.trigger.get_next_fire_time(None, due) != due:
            return None, None
        next_due = cadence.trigger.get_next_fire_time(due, due + timedelta(microseconds=1))
    except (ValueError, TypeError, ZoneInfoNotFoundError, OverflowError):
        # Historical or invalid definitions cannot establish consecutive slots.
        return None, None
    identity = f"{cadence.fingerprint}|{row['definition_changed_at']}"
    return sha256(identity.encode()).hexdigest(), next_due


def capture_slot(connection, run, *, historical):
    if run.schedule_id is None:
        return
    evidence = _object(run.result_json)
    accepted = run.kind == "schedule_run" and run.scheduled_for is not None
    skip = evidence.get("schedule_skip_code")
    if accepted:
        outcome, reason = classify(run)
    elif run.kind is None and run.status == "skipped" and isinstance(skip, str) and skip in SCHEDULE_SKIP_REASONS:
        outcome, reason = {"busy": "busy", "needs_attention": "held"}.get(skip, "other"), None
    else:
        return
    table = Slot.__table__
    current = connection.execute(select(table.c.outcome, table.c.reason, table.c.historical).where(
        table.c.workspace_id == run.workspace_id, table.c.id == run.id,
    )).one_or_none()
    observed = run.completed_at or run.started_at
    if current is not None:
        if (current.outcome, current.reason) != (outcome, reason):
            connection.execute(table.update().where(table.c.id == run.id, table.c.workspace_id == run.workspace_id)
                               .values(outcome=outcome, reason=reason, pending=True, observed_at=observed,
                                       email_enabled=not historical and email_enabled(),
                                       historical=historical if current.outcome == "admitted" else current.historical))
        return
    due = run.scheduled_for if accepted else run.started_at
    cadence, successor = _cadence(connection, run, due)
    blocker = evidence.get("blocking_operation_id") if outcome == "held" else None
    insert = postgresql.insert if connection.dialect.name == "postgresql" else sqlite.insert
    connection.execute(insert(table).values(
        id=run.id, workspace_id=run.workspace_id, schedule_id=run.schedule_id, due=due, next_due=successor,
        cadence=cadence, accepted=accepted, outcome=outcome, reason=reason,
        blocker=blocker if type(blocker) is int and 0 < blocker <= 2_147_483_647 else None,
        observed_at=observed, historical=historical, pending=True, email_enabled=not historical and email_enabled(),
    ).on_conflict_do_nothing(index_elements=["id"]))


def capture_verified_restoration(connection, run):
    """Only the original owner and the matching parent/child receipts prove recovery."""
    final = _object(_object(run.journal).get("result"))
    parent_id = final.get("parent_operation_id")
    if not (run.kind == "operation_restore" and run.state == "succeeded" and run.completed_at is not None
            and final.get("parent_resolution") == "complete" and final.get("success") is True
            and type(parent_id) is int):
        return
    receipt = JobExecution.journal["runtime"]["restoration"]["operation_id"].as_integer()
    parent = select(JobExecution.id).where(JobExecution.workspace_id == run.workspace_id,
                                           JobExecution.id == parent_id, receipt == run.id)
    table = Slot.__table__
    connection.execute(table.update().where(table.c.workspace_id == run.workspace_id, table.c.id.in_(parent),
                                            table.c.recovery_execution_id.is_(None)).values(
        recovery_execution_id=run.id, pending=True,
    ))
