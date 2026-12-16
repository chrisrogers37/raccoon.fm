"""Guided starter discovery, an explicit eligible visit and evidence of a scheduled result."""

import struct

from sqlalchemy import select

from shuffify.models.db import JobExecution, Schedule, db
from shuffify.scheduler import get_schedule_registrations
from shuffify.schemas.owner.starter import (
    StarterCreate,
    StarterExample,
    StarterGet,
    StarterProgress,
    StarterView,
    StarterVisit,
)
from shuffify.services import agent_grants, agent_read, signed_digest
from shuffify.services import agent_playlist_targets as targets
from shuffify.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.owner import schedules
from shuffify.services.owner.routines import _next_cursor, _page_bounds, parse
from shuffify.services.routine_starter_eligibility import (
    stage_starter_visit,
    starter_available,
    starter_candidates,
    starter_grant,
    visit_assertion,
)
from shuffify.services.routine_starter_preview import starter_preview
from shuffify.services.routine_starter_progress import starter_card_progress
from shuffify.services.schedule_utils import schedule_revision
from shuffify.services.starter_policy import STARTER_POLICY_VERSION

CREATE = "preview_starter"
VISIT = "record_starter_visit"


def _principal(context, binding):
    # An offer cannot be used by a different client, another grant, a new connection or a browser session.
    return [context.audience, context.grant_id, context.generation, context.write_version,
            utc_text(binding[-1]), STARTER_POLICY_VERSION]


def _visit_ref(context, binding, grant, surface):
    if not context.write_enabled:
        return None
    token = visit_assertion(context.workspace_id, grant, surface, principal=_principal(context, binding))
    return agent_read._b64(struct.pack(">Q", token["issued_at"]) + bytes.fromhex(token["signature"]))


def record_starter_visit(context, args):
    """Only an explicit interaction may stage enrollment. This never calls a provider or creates a routine."""
    query = parse(StarterVisit, args)
    agent_grants.require_write(db.session, context)
    workspace, _, binding = targets.current_binding(context)
    try:
        raw = agent_read._unb64(query.visit_ref)
    except ValueError:
        raise ToolError("invalid_input") from None
    assertion = {
        "version": signed_digest.VERSION, "issued_at": struct.unpack(">Q", raw[:8])[0], "signature": raw[8:].hex(),
    }
    visit = stage_starter_visit(
        workspace.id, starter_grant(workspace), query.surface, assertion, principal=_principal(context, binding),
    )
    if visit is None:
        raise ToolError("review_changed")
    return {"status": "recorded", **visit}


def _progress(context, query):
    workspace = agent_read._workspace(context.workspace_id)
    if not agent_read._spotify_visible(workspace):
        raise ToolError("unavailable")
    statement = select(Schedule).filter_by(
        workspace_id=workspace.id, id=parse_ref("routine", workspace.id, query.routine_ref),
        starter_policy_version=STARTER_POLICY_VERSION,
    ).execution_options(populate_existing=True)
    row = db.session.scalar(statement)
    if row is None:
        raise ToolError("not_found")
    revision, grant = schedule_revision(row), starter_grant(workspace)
    registrations = get_schedule_registrations([row], include_starter_timing=True)
    # Wait for edits or withdrawal only after the worker read. A replaced timer cannot use the old registration.
    agent_grants.lock_current_grant(db.session, context)
    row = db.session.scalar(statement)
    if row is None or schedule_revision(row) != revision:
        raise ToolError("unavailable", retryable=True)
    card = starter_card_progress(
        db.session, workspace.id, [row], registrations, grant=grant,
    )[row.id]
    run_ref = None
    # A history-only skip has no operation to inspect. Never substitute a later manual execution.
    if card["execution_id"] and db.session.scalar(select(JobExecution.id).where(
        JobExecution.id == card["execution_id"], JobExecution.workspace_id == workspace.id,
        JobExecution.kind == "schedule_run", JobExecution.scheduled_for.is_not(None),
    )):
        run_ref = make_ref("run", workspace.id, card["execution_id"])
    return StarterProgress(
        routine_ref=query.routine_ref, state=card["state"], run_ref=run_ref,
        first_due_at=utc_text(row.starter_first_due_at) if card["state"] != "unavailable" else None,
        changed_positions=card["changed_positions"],
    )


def _example(context, query, workspace, binding, grant):
    target = targets.open_reference(context, binding, query.playlist_ref)
    reply, status = targets.guarded_read(
        context, workspace, binding, lambda api: starter_preview(api, workspace, target, grant, positions_only=True),
    )
    if status >= 500:
        raise ToolError("unavailable", retryable=True)
    if status != 200:
        raise ToolError("not_found")
    sample = reply["example"] or {}
    return StarterExample(
        playlist_ref=query.playlist_ref, can_create=reply["example"] is not None,
        candidate_routine_refs=[make_ref("routine", workspace.id, row["id"]) for row in reply["candidates"]],
        sampled_positions=sample.get("sampled_positions", []),
        sampled_source_positions=sample.get("sampled_source_positions", []),
        sampled_pinned_positions=sample.get("sampled_pinned_positions", []),
    )


def get_starter(context, args):
    query = parse(StarterGet, args)

    def view(status, **fields):
        return StarterView(
            status=status, surface=query.surface, policy_version=STARTER_POLICY_VERSION, **fields,
        ).model_dump(mode="json", exclude_unset=True)

    if query.routine_ref:
        return view("progress", progress=_progress(context, query))
    workspace, _, binding = targets.current_binding(context)
    grant = starter_grant(workspace)
    surface = None if query.playlist_ref else query.surface
    if not starter_available(db.session, workspace.id, grant, surface=surface):
        return view("unavailable")
    if query.playlist_ref:
        return view("example", example=_example(context, query, workspace, binding, grant))
    candidates = targets.guarded_read(
        context, workspace, binding, lambda api: starter_candidates(api, workspace, query.surface, grant),
    )
    if candidates is None or not starter_available(db.session, workspace.id, grant, surface=query.surface):
        return view("unavailable")
    if not candidates:
        return view("no_candidate")
    ids = [row["id"] for row in candidates]
    key = fingerprint({
        "starter": _principal(context, binding), "grant": grant, "surface": query.surface, "ids": ids,
    }).encode()
    start, _ = _page_bounds(query, key, len(ids))
    end = start + query.limit
    return view(
        "eligible", playlist_refs=[targets.seal_reference(context, binding, ident) for ident in ids[start:end]],
        next_cursor=_next_cursor(key, end, len(ids)) if end < len(ids) else None,
        visit_ref=_visit_ref(context, binding, grant, query.surface),
    )


def prepare(context, tool, args):
    if tool != CREATE:
        raise ToolError("invalid_input")
    request = parse(StarterCreate, args)
    return schedules.prepare(context, schedules.CREATE, {
        "playlist_ref": request.playlist_ref, "job_type": "shuffle",
        "algorithm_name": "BasicShuffle", "algorithm_params": {"keep_first": 0},
        "starter_policy_version": request.policy_version, "create_another": request.create_another,
        "timing": request.timing.model_dump(mode="json", exclude_unset=True),
    })


def apply(context, plan, *, prior_receipt):
    return schedules.apply(context, plan, prior_receipt=prior_receipt)
