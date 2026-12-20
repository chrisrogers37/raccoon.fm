"""Scoped Activity reads and an explicit review of a partial result. Holds remain independent."""

from datetime import datetime, timedelta

from sqlalchemy import select

from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import db
from raccoon.schemas.owner.activity import (
    ActivityEntry,
    ActivityGet,
    ActivityList,
    ActivityPage,
    ActivityReview,
    ActivitySummary,
    SummaryRequest,
)
from raccoon.services import DashboardService, activity_feed, agent_grants, agent_read
from raccoon.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.routine_incidents import review_partial
from raccoon.services.workspace_control import lock_control

REVIEW = "preview_activity_review"


def _access(context):
    snapshot = activity_feed.access_snapshot(db.session, context.workspace_id)
    if snapshot is None:
        raise ToolError("scope_denied")
    return snapshot


def _checked(context, snapshot, data):
    if _access(context) != snapshot:
        raise ToolError("unavailable", retryable=True)
    return data.model_dump(mode="json")


def _project(access, value):
    kind = value["type"] if value["type"] in activity_feed.FEED_TYPES else "workspace_activity"
    # A history-only scheduled skip has an execution ID but no queue receipt.
    run_id = value.get("operation_id")
    visible = access.history_visible
    fields = {
        "entry_ref": make_ref("activity", access.id, value["id"]), "type": kind,
        "occurred_at": utc_text(datetime.fromisoformat(value["occurred_at"])),
        "state": value["state"], "origin": value.get("triggered_by") or "unknown",
        "run_ref": make_ref("run", access.id, run_id) if visible and run_id else None,
        "reviewable": bool(visible and kind == "routine_partial" and value["state"] == "open"),
    }
    if visible and value.get("rollback_scope") == "track_order_only":
        fields["rollback_scope"] = "track_order_only"
    if visible and (run := value.get("run")):
        fields["run_state"] = agent_read.public_run_state(value.get("run_state"), run["status"])
    if visible and (skip := (value["run"] or {}).get("scheduled_skip")):
        fields["scheduled_skip"] = {
            "reason": skip["reason"], "scheduled_for": utc_text(datetime.fromisoformat(skip["scheduled_for"])),
        }
    return ActivityEntry(**fields, revision=fingerprint({"entry": fields, "access": list(access)}))


def list_activity(context, args):
    query = parse(ActivityList, args)
    access = _access(context)
    key = fingerprint({
        "purpose": "feed", "access": list(access), "grant": context.grant_id, "generation": context.generation,
        "filters": query.model_dump(exclude={"limit", "cursor"}),
    }).encode()
    cursor = None
    if query.cursor:
        micros, row_id = _page_bounds(query, key, 0)
        cursor = f"{(agent_read._EPOCH + timedelta(microseconds=micros)).isoformat()}|{row_id}"
    result = activity_feed.list_entries(
        db.session, access.id, show_spotify=access.history_visible, activity_type=query.type,
        origin=query.origin, state=query.state, limit=query.limit, cursor=cursor, queue_refs=True,
    )
    more = None
    if result["next_cursor"]:
        when, last = activity_feed._cursor(result["next_cursor"])
        more = _next_cursor(key, agent_read._micros(when), last)
    return _checked(context, access, ActivityPage(
        items=[_project(access, item) for item in result["entries"]], next_cursor=more,
        history_visible=access.history_visible,
    ))


def get_activity(context, args):
    query = parse(ActivityGet, args)
    access = _access(context)
    run = query.run_ref is not None
    source_id = parse_ref("run" if run else "activity", access.id, query.run_ref or query.entry_ref)
    if source_id is None:
        raise ToolError("not_found")
    selector = {"run_id" if run else "entry_id": source_id}
    item = activity_feed.lookup_entry(db.session, access.id, show_spotify=access.history_visible,
                                      queue_refs=True, **selector)
    if item is None:
        raise ToolError("not_found")
    return _checked(context, access, _project(access, item))


def get_activity_summary(context, args):
    parse(SummaryRequest, args)
    access = _access(context)
    stats = DashboardService.get_quick_stats(access.id, strict=True) if access.history_visible else {}
    return _checked(context, access, ActivitySummary(
        history_visible=access.history_visible,
        **{name: stats.get(name) for name in ActivitySummary.model_fields if name != "history_visible"},
    ))


def _review(context, query):
    item = get_activity(context, {"entry_ref": query.entry_ref})
    if item["revision"] != query.expected_revision or not item["reviewable"]:
        raise ToolError("review_changed")
    return {"action": "activity.review", "entry_ref": query.entry_ref, "run_ref": item["run_ref"],
            "from": "open", "to": "reviewed", "releases_hold": False, "changes_playlist": False}


def prepare(context, tool, args):
    agent_grants.require_write(db.session, context)
    query = parse(ActivityReview, args)
    return query.model_dump(), _review(context, query)


def apply(context, plan, *, prior_receipt):
    agent_grants.require_write(db.session, context)
    prior = prior_receipt()
    if prior is not None:
        return prior
    query = parse(ActivityReview, plan)
    entry_id = parse_ref("activity", context.workspace_id, query.entry_ref)
    lock_control(db.session, context.workspace_id, shared=True)
    db.session.scalar(select(WorkspaceFeedEvent).filter_by(
        id=entry_id, workspace_id=context.workspace_id,
    ).with_for_update().execution_options(populate_existing=True))
    receipt = _review(context, query)
    if not review_partial(db.session, context.workspace_id, entry_id):
        raise ToolError("review_changed")
    return {**receipt, "status": "applied"}
