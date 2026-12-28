"""Bounded, model-independent durable summaries of routine executions.

Only observed facts enter this module.  The live operation's track arrays and
exception text must never reach ``JobExecution.result_json``.
"""

import logging
from collections import Counter
from copy import deepcopy

from raccoon.enums import JOB_STEPS, JobType
from raccoon.services.starter_provenance import STARTER_OUTCOME_VERSION

logger = logging.getLogger(__name__)

STATES = (
    "queued", "running", "compensating", "succeeded", "failed", "rolled_back", "needs_attention", "skipped", "unknown",
)
_STATE_OF_LEGACY = {"running": "running", "queued": "queued", "success": "succeeded", "succeeded": "succeeded",
                    "failed": "failed", "failed_rolled_back": "rolled_back", "skipped": "skipped"}


def _legacy_state(status):
    return _STATE_OF_LEGACY.get(status, "unknown")


def public_run_state(state, status):
    """Expose only recognized execution states, including history without a queue row."""
    if not state:
        return _legacy_state(status)
    return state if state in STATES else "unknown"


def run_outcome(state, status):
    """A disabled Drip is a recorded skip even though its queue receipt closed as failed."""
    if state == "failed" and status == "skipped":
        return "skipped"
    return public_run_state(state, status)


# Why a graph of linked routines cannot start at all. The Routines page shows the same sentences.
GRAPH_SKIP_REASONS = {
    "member_removed": "A routine in this graph was deleted.",
    "member_replaced": "A routine in this graph was replaced.",
    "member_modified": "A routine in this graph was edited after approval.",
    "member_ineligible": "A routine in this graph is paused or no longer eligible.",
    **dict.fromkeys((
        "invalid_graph", "schedule_mismatch", "anchor_timing_mismatch", "schedule_unusable", "sources_required",
        "collection_required", "unsupported_node",
    ), "This graph's saved dependencies are no longer valid."),
}
SCHEDULE_SKIP_REASONS = {
    **GRAPH_SKIP_REASONS,
    "app_broken": "The Spotify connection could not run this routine.",
    "busy": "Another operation was using this playlist until the retry window ended.",
    "misfire": "The scheduler missed the time window for this run.",
    "fire_conflict": "A different operation already occupied this scheduled time.",
    "invalid_schedule": "The routine could not be run with its saved settings.",
    "needs_attention": "An earlier operation on this playlist needs review.",
    "outstanding_operation_limit": "You already had the maximum number of unfinished operations.",
    "upstream_failed": "A routine it is linked to did not succeed, so this one did not start.",
}

VERSION = 1
MAX_STEPS = 4
MAX_FACTS = 12
MAX_ID = 128
MAX_REASON = 256
OPERATIONS = frozenset(JobType)
STEPS = frozenset({"raid", "shuffle", "rotate", "drip"})
STATUSES = frozenset({"complete", "partial", "unknown", "failed", "restored", "not_started", "pending"})
FACT_STATUSES = frozenset({"complete", "failed", "unknown", "restored", "not_required"})
COUNTS = frozenset({
    "tracks_collected", "tracks_moved_to_target", "tracks_removed_from_collection",
    "tracks_reordered", "tracks_archived", "tracks_returned", "archive_overlaps_removed",
    "tracks_removed_from_target", "tracks_removed_from_archive",
})
# Kept as ``unread_sources`` on the step. An open page rejects a bookkeeping kind that it does not know.
SOURCE_RESOLUTION = "source_resolution"
RESOURCE_KINDS = frozenset({"target", "collection", "archive"})
BOOKKEEPING = frozenset({"pending_stage", "pending_promotion", "pending_restore", "execution_record"})


def operation_available(row):
    """History-only executions have an ID but no operation the owner can reopen."""
    return bool(row.kind and row.state)


def scheduled_skip(status, code, started_at):
    """Only publish known scheduler reasons. History-only rows start at the due instant."""
    if status == "skipped" and isinstance(code, str) and code in SCHEDULE_SKIP_REASONS and started_at:
        return {"scheduled_for": started_at, "reason": SCHEDULE_SKIP_REASONS[code]}
    return None


def _choice(value, choices):
    return isinstance(value, str) and value in choices


def _ident(value):
    return value if isinstance(value, str) and 0 < len(value) <= MAX_ID else None


def _names(values):
    return [value[:MAX_ID] for value in values if isinstance(value, str) and value][:MAX_FACTS]


def _count(value):
    return value if type(value) is int and 0 <= value <= 1_000_000 else None


def serialize_starter_outcome(execution):
    """Expose a supported retained outcome without substituting legacy result counts."""
    if execution.starter_outcome_version != STARTER_OUTCOME_VERSION or execution.starter_incarnation is None:
        return {}
    state = execution.starter_outcome
    if state not in ("verified", "unchanged", "skipped", "failed", "uncertain", "rolled_back"):
        return {}
    positions = _count(execution.starter_changed_positions) if state == "verified" else None
    if state == "verified" and (
        not positions or execution.status != "success" or execution.scheduled_for is None
        or execution.completed_at is None
    ):
        return {}
    return {
        "starter_outcome_version": STARTER_OUTCOME_VERSION,
        "starter_outcome": state,
        "starter_changed_positions": positions,
    }


def _resource(item):
    if not isinstance(item, dict) or not _choice(item.get("status"), FACT_STATUSES):
        return None
    resource_id = _ident(item.get("resource"))
    if resource_id is None:
        return None
    fact = {"resource": resource_id, "status": item["status"]}
    if _choice(item.get("step"), STEPS | {"archive_purge"}):
        fact["phase"] = item["step"]
    if _choice(item.get("kind"), RESOURCE_KINDS):
        fact["kind"] = item["kind"]
    if _choice(item.get("mutation_type"), ("track_order", "track_membership")):
        fact["mutation_type"] = item["mutation_type"]
    count = _count(item.get("affected_count"))
    if count is not None and item["status"] in ("complete", "not_required"):
        fact["affected_count"] = count
    fact["dispatched"] = item.get("dispatched") is True
    return fact


def _bookkeeping(item):
    if not isinstance(item, dict) or not _choice(item.get("kind"), BOOKKEEPING):
        return None
    if not _choice(item.get("status"), FACT_STATUSES):
        return None
    fact = {"kind": item["kind"], "status": item["status"]}
    resource_id = _ident(item.get("resource"))
    if resource_id:
        fact["resource"] = resource_id
    count = _count(item.get("affected_count"))
    if count is not None and item["status"] in ("complete", "not_required"):
        fact["affected_count"] = count
    return fact


def _step(item):
    if (not isinstance(item, dict) or not _choice(item.get("step"), STEPS)
            or not _choice(item.get("status"), STATUSES)):
        return None
    result = {"step": item["step"], "status": item["status"]}
    counts = item.get("counts", {})
    if not isinstance(counts, dict):
        return None
    cleaned = {key: value for key, value in counts.items()
               if _choice(key, COUNTS) and _count(value) is not None}
    if cleaned:
        result["counts"] = cleaned
    if isinstance(item.get("unread_sources"), list):
        result["unread_sources"] = _names(item["unread_sources"])
    if isinstance(item.get("missing_snapshot"), str):
        result["missing_snapshot"] = item["missing_snapshot"][:MAX_REASON]
    raw_resources = item.get("resources", [])
    raw_bookkeeping = item.get("bookkeeping", [])
    if not isinstance(raw_resources, list) or not isinstance(raw_bookkeeping, list):
        return None
    for fact in raw_resources[:MAX_FACTS]:
        if (not isinstance(fact, dict) or not isinstance(fact.get("status"), str)
                or any(key in fact and fact[key] is not None and not isinstance(fact[key], str)
                       for key in ("step", "kind", "mutation_type"))):
            return None
    for fact in raw_bookkeeping[:MAX_FACTS]:
        if (not isinstance(fact, dict) or not isinstance(fact.get("status"), str)
                or not isinstance(fact.get("kind"), str)):
            return None
    resources = [_resource(r) for r in raw_resources[:MAX_FACTS]]
    bookkeeping = [_bookkeeping(b) for b in raw_bookkeeping[:MAX_FACTS]]
    result["resources"] = [r for r in resources if r is not None]
    result["bookkeeping"] = [b for b in bookkeeping if b is not None]
    return result


def serialize_execution_detail(result_json):
    """Return the stable public DTO, treating invalid/legacy JSON as unavailable."""
    unavailable = {"detail_status": "unavailable", "version": None, "steps": None}
    if (not isinstance(result_json, dict) or type(result_json.get("version")) is not int
            or result_json["version"] != VERSION):
        return unavailable
    if (not _choice(result_json.get("operation"), OPERATIONS)
            or not _choice(result_json.get("outcome"), ("complete", "partial", "unknown"))):
        return unavailable
    execution_id = result_json.get("execution_id")
    if type(execution_id) is not int or execution_id <= 0:
        return unavailable
    raw_steps = result_json.get("steps")
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_STEPS:
        return unavailable
    steps = [_step(step) for step in raw_steps]
    if any(step is None for step in steps):
        return unavailable
    result = {
        "detail_status": "available", "version": VERSION,
        "operation": result_json["operation"], "execution_id": execution_id,
        "outcome": result_json["outcome"], "steps": steps,
    }
    if "run_state" in result_json and not _choice(result_json["run_state"], ("running", "finished")):
        return unavailable
    if "execution_record" in result_json and not _choice(result_json["execution_record"], ("complete", "unknown")):
        return unavailable
    if _choice(result_json.get("run_state"), ("running", "finished")):
        result["run_state"] = result_json["run_state"]
    ids = result_json.get("resource_ids")
    if "resource_ids" in result_json and not isinstance(ids, dict):
        return unavailable
    if isinstance(ids, dict):
        result["resource_ids"] = {key: value for key, value in ids.items()
                                  if _choice(key, RESOURCE_KINDS) and _ident(value)}
    if _choice(result_json.get("execution_record"), ("complete", "unknown")):
        result["execution_record"] = result_json["execution_record"]
    return result


def terminal_schedule_detail(execution_id, result, journal):
    """Apply final uncertainty to the bounded public detail, including worker downgrades."""
    detail = serialize_execution_detail(result.get("result_detail"))
    if detail.get("execution_id") != execution_id or detail.get("run_state") == "running":
        return serialize_execution_detail(None)
    operation = result.get("operation")
    resources = operation.get("resources") if isinstance(operation, dict) else None
    unknown = {r["resource"] for r in resources or [] if isinstance(r, dict) and isinstance(r.get("resource"), str)
               and r.get("dispatched") is True and r.get("status") == "unknown"}
    for key in ("plans", "compensation"):
        for plan in journal.get(key) or []:
            if (isinstance(plan, dict) and isinstance(plan.get("resource"), str)
                    and any(isinstance(b, dict) and b.get("state") == "dispatched" for b in plan.get("batches", []))):
                unknown.add(plan["resource"])
    if unknown:
        detail["outcome"] = "unknown"
        matched = set()
        for step in detail["steps"]:
            for fact in step["resources"]:
                if fact["resource"] in unknown:
                    fact.update(status="unknown", dispatched=True)
                    fact.pop("affected_count", None)
                    step.pop("counts", None)
                    step["status"] = "unknown"
                    matched.add(fact["resource"])
        if unknown != matched:
            # A stale summary omits some dispatched resources entirely.
            return serialize_execution_detail(None)
    return detail


def build_execution_detail(*, operation, execution_id, outcome, steps, resource_ids=None,
                           execution_record="complete", run_state="finished"):
    """Create storage JSON through the same allowlist used for reads."""
    candidate = {
        "version": VERSION, "operation": operation, "execution_id": execution_id,
        "outcome": outcome, "steps": steps, "resource_ids": resource_ids or {},
        "execution_record": execution_record,
        "run_state": run_state,
    }
    public = serialize_execution_detail(candidate)
    if public["detail_status"] != "available":
        raise ValueError("Invalid execution detail")
    return deepcopy({key: value for key, value in public.items() if key != "detail_status"})


def build_live_execution_detail(operation, execution_id, target_id, *, execution_record="complete",
                                run_state="finished"):
    """Summarize an invocation journal without retaining its track snapshots."""
    target_id = _ident(target_id)
    resources = operation.step_resources if hasattr(operation, "step_resources") else None
    raw_steps = operation.steps or [{"step": operation.kind, "status": operation.step_status(
        operation.step, default="failed" if operation.error_code else "complete"
    )}]
    steps = []
    resource_ids = {"target": target_id} if target_id else {}
    for source_step in raw_steps[:MAX_STEPS]:
        name = source_step.get("step")
        if not _choice(name, STEPS):
            continue
        step_resources = resources(name) if resources else []
        books = [b for b in operation.bookkeeping if b.get("step") == name]
        unread = next((b["failed_sources"] for b in books if b["kind"] == SOURCE_RESOLUTION), None)
        for kind in {b["kind"] for b in books} - BOOKKEEPING - {SOURCE_RESOLUTION}:
            logger.warning("Run details have no place for the bookkeeping kind %s", kind)
        for r in step_resources:
            rid = _ident(r.get("resource"))
            if rid and rid != target_id:
                resource_ids["archive" if name == "rotate" else "collection"] = rid
        facts = []
        for r in step_resources:
            fact = dict(r)
            fact["kind"] = ("target" if r.get("resource") == target_id else
                            "archive" if name == "rotate" else "collection")
            facts.append(fact)
        counts = _observed_counts(name, source_step, step_resources, books, target_id)
        steps.append({
            "step": name, "status": source_step.get("status", "unknown"),
            "unread_sources": None if unread is None else [source.get("name") for source in unread],
            "missing_snapshot": source_step.get("missing_snapshot"),
            "counts": counts, "resources": facts, "bookkeeping": books,
        })
    if not steps:
        raise ValueError("No execution steps")
    if run_state == "running":
        for pending in JOB_STEPS.get(operation.kind, ())[len(steps):]:
            steps.append({"step": pending, "status": "pending", "counts": {}, "resources": [], "bookkeeping": []})
    outcome = operation.outcome()["aggregate_status"]
    if run_state == "running" and outcome == "complete":
        outcome = "partial"
    return build_execution_detail(
        operation=operation.kind, execution_id=execution_id,
        outcome=outcome, steps=steps,
        resource_ids=resource_ids, execution_record=execution_record,
        run_state=run_state,
    )


def _observed_counts(name, step, resources, books, target_id):
    counts = {}
    if name == "raid":
        stage = next((b for b in books if b.get("kind") == "pending_stage"), None)
        if stage and stage.get("status") in ("complete", "not_required"):
            counts["tracks_collected"] = stage.get("affected_count")
        elif step.get("status") == "complete":
            counts["tracks_collected"] = step.get("tracks_added")
    elif name in ("drip", "shuffle"):
        for r in resources:
            if r.get("status") not in ("complete", "not_required"):
                continue
            is_target = r.get("resource") == target_id
            key = ("tracks_reordered" if name == "shuffle" else
                   "tracks_moved_to_target" if is_target else "tracks_removed_from_collection")
            counts[key] = r.get("affected_count")
        if name == "drip" and (step.get("status") == "not_started" or
                               (step.get("status") == "complete" and step.get("tracks_added") == 0)):
            counts.setdefault("tracks_moved_to_target", 0)
            counts.setdefault("tracks_removed_from_collection", 0)
        if name == "shuffle" and step.get("status") == "complete" and not resources:
            counts["tracks_reordered"] = 0
    elif name == "rotate":
        for r in resources:
            if r.get("status") != "complete":
                continue
            before, after = r.get("baseline_track_uris"), r.get("current_track_uris")
            if not isinstance(before, list) or not isinstance(after, list):
                continue
            removed = sum((Counter(before) - Counter(after)).values())
            added = sum((Counter(after) - Counter(before)).values())
            if r.get("step") == "archive_purge":
                counts["archive_overlaps_removed"] = removed
            elif r.get("resource") == target_id:
                counts["tracks_returned"] = added
                counts["tracks_removed_from_target"] = removed
            else:
                counts["tracks_archived"] = added
                counts["tracks_removed_from_archive"] = removed
        if step.get("status") == "not_started" or (
            step.get("status") == "complete" and step.get("tracks_added") == 0 and not resources
        ):
            counts["tracks_archived"] = 0
            counts["tracks_returned"] = 0
            counts["tracks_removed_from_target"] = 0
            counts["tracks_removed_from_archive"] = 0
    return counts
