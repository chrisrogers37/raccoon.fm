"""Workspace-scoped discovery and inspection. Never fetch a Spotify playlist to enumerate timers."""

import secrets
import struct
from datetime import datetime, timedelta
from functools import cache
from zoneinfo import available_timezones

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError
from sqlalchemy import func, select, tuple_

from raccoon.enums import JOB_STEPS, JobType
from raccoon.models.db import JobExecution, db
from raccoon.schemas.owner.routines import (
    HistoryItem,
    HistoryPage,
    LatestItem,
    LatestRequest,
    LatestResults,
    Routine,
    RoutineDetail,
    RoutineGet,
    RoutineHistory,
    RoutineList,
    RoutinePage,
    RunGet,
    RunStatus,
    Timing,
)
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import agent_read, signed_digest
from raccoon.services.execution_result_service import operation_available, run_outcome, scheduled_skip
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.owner import history_access
from raccoon.services.routine_activation_service import routine_days, schedule_payloads
from raccoon.services.routine_policy import check_timing
from raccoon.services.scheduler_service import (
    EXECUTION_ORDER,
    EXECUTION_TIME,
    SchedulerService,
    routine_history_facts,
    routine_origin,
)
from raccoon.services.workspace_control import read_control
from raccoon.shuffle_algorithms.registry import ShuffleRegistry

_CURSOR = "raccoon.owner.page.v1"


@cache
def _zones():
    # Scanning the zoneinfo database is only needed when presenting saved schedules.
    return frozenset(available_timezones())


def parse(model, arguments):
    try:
        return model.model_validate(arguments)
    except ValidationError as error:
        field = error.errors(include_input=False)[0]["loc"]
        raise agent_read.ToolError("invalid_cursor" if field == ("cursor",) else "invalid_input") from None


def _page_key(context, query, control):
    return fingerprint({
        "workspace": context.workspace_id, "grant": context.grant_id, "generation": context.generation,
        "control": [control.state, control.generation], "operation": type(query).__name__,
        "filters": query.model_dump(exclude={"cursor", "limit"}),
    }).encode()


def _page_bounds(query, key, maximum, *, timed=False):
    if query.cursor is None:
        return (0, maximum, None) if timed else (0, maximum)
    try:
        raw = agent_read._unb64(query.cursor)
        body = AESGCM(signed_digest.key(_CURSOR)).decrypt(raw[:12], raw[12:], key)
        if timed:
            last, maximum, micros = struct.unpack(">QQq", body)
            return last, maximum, agent_read._EPOCH + timedelta(microseconds=micros)
        return struct.unpack(">QQ", body)
    except (InvalidTag, ValueError, OverflowError, struct.error):
        raise agent_read.ToolError("invalid_cursor") from None


def _next_cursor(key, last, maximum, *, at=None):
    nonce = secrets.token_bytes(12)
    body = struct.pack(">QQ", last, maximum)
    if at is not None:
        body += struct.pack(">q", agent_read._micros(at))
    return agent_read._b64(nonce + AESGCM(signed_digest.key(_CURSOR)).encrypt(nonce, body, key))


def _timing(raw):
    zone = raw["effective_timezone"]
    fields = {k: raw[k] for k in ("time", "weekday", "interval") if k in raw}
    if raw["kind"] == "advanced" and raw["schedule_type"] == "cron":
        try:
            check_timing("cron", raw["expression"])
        except ValueError:
            pass
        else:
            fields["expression"] = raw["expression"]
    return Timing(kind=raw["kind"], timezone=zone if zone in _zones() else None, **fields)


def _project(context, control, payload, connected):
    definition = payload["definition"]
    role = (payload.get("graph") or {}).get("role")
    blocked = None
    if role == "linked":
        blocked = "routine_graph_linked"
    elif control.state == "paused":
        blocked = "workspace_paused"
    elif not connected or not definition["target_playlist_id"]:
        blocked = "workspace_disconnected"
    algorithm = definition["algorithm_name"]
    params = definition["algorithm_params"]
    jitter = params.get("jitter", 5) if algorithm == "NewestFirstShuffle" and isinstance(params, dict) else None
    when = payload["registration"]["next_run_at"]
    return Routine(
        schedule_id=payload["schedule_id"],
        routine_ref=agent_read.make_ref("routine", context.workspace_id, payload["schedule_id"]),
        revision=payload["schedule_revision"], job_type=JobType(definition["job_type"]),
        state=payload["state"], timing=_timing(payload["timing"]), enabled=payload["schedule"]["is_enabled"],
        graph_role=role, blocked_reason=blocked,
        algorithm=algorithm if algorithm in ShuffleRegistry.get_available_algorithms() else None,
        jitter=jitter if type(jitter) is int else None,
        next_run_at=agent_read.utc_text(datetime.fromisoformat(when)) if when else None,
    )


def _rows(context, control):
    from raccoon.routes import usable_connection

    workspace = agent_read._workspace(context.workspace_id)
    connected = usable_connection(workspace) is not None and not control.blocks_spotify
    schedules = sorted(SchedulerService.get_workspace_schedules(context.workspace_id), key=lambda s: s.id)
    # Include anchors even for a single linked selector. Membership changes its registration.
    for payload in schedule_payloads(schedules):
        yield payload, _project(context, control, payload, connected)


def _playlist_filter(context, query):
    from raccoon.services.owner.library import _local_target

    if query.playlist_ref is None:
        return None
    _, _, binding = targets.current_binding(context)
    # A playlist selector only narrows existing workspace rows. It confers no edit rights.
    target, _owned = _local_target(context, binding, query.playlist_ref)
    return target


def list_routines(context, arguments):
    query = parse(RoutineList, arguments)
    target = _playlist_filter(context, query)
    control = read_control(db.session, context.workspace_id)
    saved = list(_rows(context, control))
    days = {} if query.weekday is None else routine_days([payload for payload, _ in saved])
    rows = [item for payload, item in saved
            if (target is None or payload["definition"]["target_playlist_id"] == target)
            and (query.job_type is None or item.job_type == query.job_type)
            and (query.state is None or item.state == query.state)]
    key = _page_key(context, query, control)
    after, maximum = _page_bounds(query, key, rows[-1].schedule_id if rows else 0)
    advanced = sum(item.timing.kind == "advanced" for item in rows)
    wanted = [item for item in rows if after < item.schedule_id <= maximum
              and (query.weekday is None or query.weekday in days[item.schedule_id][0])]
    page = wanted[:query.limit]
    more = _next_cursor(key, page[-1].schedule_id, maximum) if len(wanted) > len(page) else None
    result = RoutinePage(items=page, next_cursor=more, advanced_count=advanced, **({} if query.weekday is None else {
        "weekday_unclear": [item.schedule_id for item in page if not days[item.schedule_id][1]],
    }))
    return result.model_dump(mode="json", exclude_unset=True)


def get_routine(context, arguments):
    query = parse(RoutineGet, arguments)
    schedule_id = query.schedule_id or agent_read.parse_ref("routine", context.workspace_id, query.routine_ref)
    control = read_control(db.session, context.workspace_id)
    for _, item in _rows(context, control):
        if item.schedule_id == schedule_id:
            return item.model_dump(mode="json", exclude_unset=True)
    raise agent_read.ToolError("not_found")


def _history_item(workspace_id, row, origin, skip_code):
    return HistoryItem(
        scheduled_skip=scheduled_skip(row.status, skip_code, agent_read.utc_text(row.started_at)),
        run_ref=agent_read.make_ref("run", workspace_id, row.id) if operation_available(row) else None,
        outcome=run_outcome(row.state, row.status),
        state=agent_read.public_run_state(row.state, row.status), trigger=origin or "unknown",
        accepted_at=agent_read.utc_text(row.admitted_at or row.started_at),
        completed_at=agent_read.utc_text(row.completed_at),
    )


class LatestPage(dict):
    """Track the exact increase in existing fields without adding private facts to the wire."""

    def __init__(self, data, projection_growth):
        super().__init__(data)
        self.projection_growth = projection_growth


def list_routine_latest(context, arguments):
    query = parse(LatestRequest, arguments)
    access = history_access.snapshot(context)
    if not access.history_visible:
        raise agent_read.ToolError("unavailable")
    target = _playlist_filter(context, query)

    growth = 0

    def project(row):
        nonlocal growth
        current = _history_item(access.id, row, *routine_history_facts(row)).model_dump()
        # Before the new history projection, origin came solely from admission.
        # A history-only rollback had no known state. Other fields retain their wire sizes.
        command = row.payload.get("command") if isinstance(row.payload, dict) else None
        admitted = command.get("triggered_by") if isinstance(command, dict) else None
        previous_trigger = routine_origin(row, admitted) or "unknown"
        previous_state = ("unknown" if not row.state and row.status == "failed_rolled_back" else current["state"])
        growth += len(current["trigger"]) - len(previous_trigger) + len(current["state"]) - len(previous_state)
        return current

    rows = SchedulerService.get_latest_executions(access.id, target, project=project)
    page = history_access.checked(context, access, LatestResults(items=[
        LatestItem(routine_ref=agent_read.make_ref("routine", access.id, key), latest=value)
        for key, value in sorted(rows.items())
    ]))
    return LatestPage(page, growth)


def list_routine_history(context, arguments):
    query = parse(RoutineHistory, arguments)
    access = history_access.snapshot(context)
    item = get_routine(context, {"routine_ref": query.routine_ref})
    control = read_control(db.session, context.workspace_id)
    legacy_key = _page_key(context, query, control)
    key = legacy_key + b":execution-time"
    filters = [JobExecution.workspace_id == context.workspace_id, JobExecution.schedule_id == item["schedule_id"]]
    if not access.history_visible:
        filters.append(agent_read._reduced_visible())
    statement = select(
        JobExecution.id, JobExecution.kind, JobExecution.status, JobExecution.state, JobExecution.started_at,
        JobExecution.admitted_at, JobExecution.completed_at, JobExecution.scheduled_for,
        agent_read._COMMAND_ORIGIN.label("origin"),
        JobExecution.result_json["schedule_skip_code"].as_string().label("skip_code"),
        JobExecution.result_json["metadata"]["triggered_by"].as_string().label("recorded_origin"),
    ).where(*filters)
    highest = db.session.scalar(select(func.max(JobExecution.id)).where(*filters)) or 0
    # A history-only skip may be pruned before the next page is requested.
    # Keep authenticated pre-upgrade traversals in their original ID order.
    try:
        before, maximum, boundary = _page_bounds(query, key, highest, timed=True)
    except agent_read.ToolError as error:
        if error.code != "invalid_cursor":
            raise
        before, maximum = _page_bounds(query, legacy_key, highest)
        boundary = None
    legacy = bool(before and boundary is None)
    if legacy:
        statement = statement.where(JobExecution.id < before)
    elif before:
        statement = statement.where(tuple_(EXECUTION_TIME, JobExecution.id) < (boundary, before))
    order = (JobExecution.id.desc(),) if legacy else EXECUTION_ORDER
    rows = db.session.execute(statement.where(JobExecution.id <= maximum)
                              .order_by(*order).limit(query.limit + 1)).all()
    items = [_history_item(access.id, row, routine_origin(row, row.origin, row.recorded_origin), row.skip_code)
             for row in rows[:query.limit]]
    cursor = None
    if len(rows) > query.limit:
        last = rows[query.limit - 1]
        cursor = (_next_cursor(legacy_key, last.id, maximum) if legacy else
                  _next_cursor(key, last.id, maximum, at=last.admitted_at or last.started_at))
    return history_access.checked(context, access, HistoryPage(items=items, next_cursor=cursor))


def _settled_detail(operation_id, state, journal):
    """Use the worker's uncertainty rules before projecting any resource or count."""
    from raccoon.services.execution_result_service import terminal_schedule_detail

    if state not in ("succeeded", "failed", "needs_attention") or not isinstance(journal, dict):
        return None
    result = journal.get("result")
    if not isinstance(result, dict):
        return None
    try:
        detail = terminal_schedule_detail(operation_id, result, journal)
    except (TypeError, ValueError):
        # An ill-formed legacy batch or resource list cannot substantiate completion.
        return None
    if detail.get("detail_status") != "available" or detail.get("run_state") != "finished":
        return None
    return detail


def _project_detail(detail, effect):
    """Expose only ordered step labels and observed counts. No IDs, plans or provider content."""
    if detail is None:
        return None
    # A stale or reduced summary alone cannot substantiate a successful change.
    uncertain = effect == "unknown"

    def status(item):
        value = item["status"]
        return "unknown" if uncertain and value in ("complete", "not_required") else value

    def facts(items):
        return [{"kind": item.get("kind"), "status": status(item),
                 "affected_count": None if uncertain else item.get("affected_count")} for item in items]

    return RoutineDetail(
        execution_record=detail.get("execution_record", "unknown"),
        steps=[{
            "step": step["step"], "status": status(step),
            "counts": [] if uncertain else [
                {"name": key, "value": value} for key, value in sorted(step.get("counts", {}).items())
            ],
            "resources": facts(step["resources"]), "bookkeeping": facts(step["bookkeeping"]),
        } for step in detail["steps"]],
    )


def routine_evidence(operation_id, state, journal):
    detail = _settled_detail(operation_id, state, journal)
    effect, positions = _proof(operation_id, state, journal, detail)
    return effect, positions, _project_detail(detail, effect)


def _proof(operation_id, state, journal, detail):
    """Return only settled facts from this execution. Absence of a write alone proves nothing."""
    from raccoon.services.operations.commands.routine_facts import proves_playlist_write

    if detail is None:
        return "unknown", None
    result = journal["result"]
    if detail["outcome"] == "partial":
        return "partial_known", None
    if state != "succeeded" or detail["outcome"] != "complete" or result.get("error_code"):
        return "unknown", None
    resources = [fact for step in detail["steps"] for fact in step["resources"]]
    orders = [fact for fact in resources if fact.get("mutation_type") == "track_order"]
    count = orders[0].get("affected_count") if len(orders) == 1 else None
    changed = proves_playlist_write(operation_id, result, journal)
    if not _proves_accepted_steps(operation_id, journal, detail, changed):
        return "unknown", None
    if changed:
        return "target_verified", count
    staged = any(step["step"] == "raid" and step["counts"]["tracks_collected"] for step in detail["steps"])
    return ("inbox_verified" if staged else "unchanged_verified"), count


def _proves_accepted_steps(operation_id, journal, detail, changed):
    """A proven write cannot attest to an unchanged sibling or an Inbox-only Collect."""
    target = detail.get("resource_ids", {}).get("target")
    steps = detail["steps"]
    boundaries, plans = journal.get("boundaries"), journal.get("plans")
    accepted = boundaries.get("accepted") if isinstance(boundaries, dict) else None
    result = journal["result"]
    if (not target or detail.get("execution_record") != "complete" or result.get("success") is not True
            or type(result.get("execution_id")) is not int or result["execution_id"] != operation_id
            or result.get("execution_state") != "recorded" or journal.get("status") != "succeeded"
            or tuple(step["step"] for step in steps) != JOB_STEPS.get(detail["operation"])
            or not isinstance(accepted, list) or len(steps) != len(accepted) or boundaries.get("current") is not None
            or not isinstance(plans, list) or journal.get("compensation") != []):
        return False

    cursor = 0
    for step, boundary in zip(steps, accepted, strict=True):
        if (not isinstance(boundary, dict) or boundary.get("name") != step["step"]
                or boundary.get("state") != "accepted" or type(boundary.get("start")) is not int
                or boundary["start"] != cursor
                or type(boundary.get("end")) is not int or not cursor <= boundary["end"] <= len(plans)):
            return False
        scope = plans[cursor:boundary["end"]]
        written = changed and any(fact["status"] == "complete" and fact.get("affected_count", 0) > 0
                                  for fact in step["resources"])
        if not written and not _unchanged_step(step, boundary, target, scope):
            return False
        cursor = boundary["end"]
    return cursor == len(plans)


def _unchanged_step(step, boundary, target, plans):
    child = boundary.get("result")
    if not isinstance(child, dict):
        return False
    before, after, baselines = child.get("before"), child.get("after"), boundary.get("baselines")
    name = step["step"]
    staged = step.get("counts", {}).get("tracks_collected") if name == "raid" else 0
    expected = {"tracks_collected": staged} if name == "raid" else {}
    if (step["status"] != "complete" or not step.get("counts")
            or type(staged) is not int
            or (name == "shuffle" and step["counts"] != {"tracks_reordered": 0})
            or any(value != expected.get(key, 0) for key, value in step["counts"].items())
            or not all(isinstance(rows, dict) for rows in (before, after, baselines)) or target not in before
            or not before.keys() == after.keys() == baselines.keys()):
        return False
    for key, view in before.items():
        baseline = baselines[key]
        if (not isinstance(view, dict) or not isinstance(after[key], dict) or not _same_occurrences(view, after[key])
                or not isinstance(baseline, dict) or baseline.get("snapshot_id") != view["snapshot_id"]
                or not isinstance(baseline.get("baseline"), dict)
                or baseline["baseline"].get("track_uris") != view["track_uris"]):
            return False
    outcome = child.get("result")
    if (not isinstance(outcome, dict) or outcome.get("tracks_added") != staged
            or outcome.get("success") is False or outcome.get("error_code")):
        return False
    if name in ("raid", "drip"):
        if outcome.get("success") is not True or pending_count(step, child, target) != staged:
            return False
    elif step["bookkeeping"]:
        return False
    if name == "raid":
        return not plans and not step["resources"]
    if len(step["resources"]) != 1:
        return False
    fact = step["resources"][0]
    order = name == "shuffle"
    if (fact["resource"] != target or fact["dispatched"] or fact.get("affected_count") != 0
            or fact.get("mutation_type") != ("track_order" if order else "track_membership")
            or fact["status"] != ("not_required" if order else "complete")):
        return False
    if not plans:
        return True
    # Legacy shuffles freeze a replacement even when the planner emitted no batches.
    plan = plans[0]
    uris = before[target]["track_uris"]
    return (order and len(plans) == 1 and isinstance(plan, dict) and plan.get("resource") == target
            and plan.get("kind") == "replace" and plan.get("batches") == [] and plan.get("batches_done") == 0
            and isinstance(plan.get("baseline"), dict) and plan["baseline"].get("track_uris") == uris
            and plan["baseline"] == plan.get("desired")
            and plan.get("intent") == {"kind": "replace", "resource": target, "track_uris": uris})


def pending_count(step, child, target):
    """Corroborate each Inbox fact against the IDs committed with this accepted child."""
    receipt = child.get("receipt")
    if not isinstance(receipt, dict) or len(step["bookkeeping"]) != 1:
        return None
    collect = step["step"] == "raid"
    key = "pending_stage" if collect else "pending_promotion"
    ids = receipt.get("staged_ids" if collect else "promoted_ids")
    if (not isinstance(ids, list) or any(type(i) is not int or i <= 0 for i in ids)
            or len(ids) != len(set(ids))):
        return None
    proof = {"status": "complete" if ids else "not_required", "affected_count": len(ids)}
    if receipt.get(key) != {**proof, "ids": ids} or step["bookkeeping"][0] != {
        **proof, "kind": key, "resource": target,
    }:
        return None
    return len(ids)


def _same_occurrences(before, after):
    snapshot, uris, dates = (before.get(key) for key in ("snapshot_id", "track_uris", "track_added_at"))
    if (not isinstance(snapshot, str) or not snapshot or snapshot != after.get("snapshot_id")
            or not isinstance(uris, list) or not isinstance(dates, list) or len(uris) != len(dates)
            or not all(isinstance(uri, str) and uri for uri in uris)):
        return False
    try:
        if any(datetime.fromisoformat(date).tzinfo is None for date in dates):
            return False
    except (ValueError, TypeError):
        return False
    return uris == after.get("track_uris") and dates == after.get("track_added_at")


def get_run(context, arguments):
    query = parse(RunGet, arguments)
    access = history_access.snapshot(context)
    _, status = agent_read.owned_run_detail(access, query.run_ref, expanded=True)
    return history_access.checked(context, access, RunStatus(
        **status, web_url=agent_read.web_url(agent_read.run_path(query.run_ref)),
    ))
