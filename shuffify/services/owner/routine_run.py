"""Review a saved routine and admit one manual execution without changing its timer."""

from contextlib import ExitStack, nullcontext
from datetime import timedelta

from flask import current_app, has_request_context
from flask_limiter.errors import RateLimitExceeded
from pydantic import ValidationError
from sqlalchemy import select

from shuffify.models.db import Schedule, TrackLock, db
from shuffify.models.routine_graph import RoutineGraph, RoutineGraphMember
from shuffify.schemas.owner.routines import RunPreviewRequest
from shuffify.services import agent_grants
from shuffify.services import agent_playlist_targets as targets
from shuffify.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from shuffify.services.agent_reorder import _connection_scope
from shuffify.services.agent_reorder_preview import ALGORITHM, preview_routine_order
from shuffify.services.agent_reorder_reader import read_preview_baseline
from shuffify.services.agent_reorder_review import pin_evidence
from shuffify.services.live_executor_context_service import LiveExecutorContextService
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.live_review_scope import ReviewChanged
from shuffify.services.operations.commands.routine_capture import (
    CaptureNotFound,
    CaptureRejected,
    capture_schedule,
    configuration_digest,
    require_review,
)
from shuffify.services.operations.repository import (
    BusyOperation,
    OperationRepository,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from shuffify.services.owner.routines import get_routine, parse
from shuffify.services.playlist_lock import lock_configuration_targets
from shuffify.services.routine_policy import requires_graph_run
from shuffify.services.schedule_utils import schedule_revision
from shuffify.services.track_lock_service import ObservedPinRows, TrackLockService, pin_slots_need_observation
from shuffify.services.worker_control import review_worker_ready
from shuffify.services.workspace_control import WorkspaceAdmissionBlocked


def _capture(storage, workspace_id, schedule_id, *, expected_revision=None, reviewed=None):
    """Bind execution settings, saved timing, graph membership and active pin lifetimes."""
    row = storage.scalar(select(Schedule).filter_by(id=schedule_id, workspace_id=workspace_id)
                         .execution_options(populate_existing=True))
    if row is None or (expected_revision and schedule_revision(row) != expected_revision):
        raise ToolError("review_changed")
    if requires_graph_run(storage, workspace_id, schedule_id):
        raise ToolError("routine_graph_linked")
    graph = storage.execute(
        select(RoutineGraph.id, RoutineGraph.digest).join(RoutineGraphMember)
        .where(RoutineGraph.workspace_id == workspace_id, RoutineGraphMember.schedule_id == schedule_id)
    ).one_or_none()
    try:
        command = capture_schedule(storage, workspace_id, schedule_id, reviewed=reviewed)
    except (CaptureNotFound, CaptureRejected, ValidationError):
        raise ToolError("review_changed" if reviewed else "setup_prerequisites") from None
    pins = []
    if "shuffle" in command.steps or "rotate" in command.steps:
        pins = storage.scalars(select(TrackLock).where(
            TrackLock.workspace_id == workspace_id, TrackLock.spotify_playlist_id == command.playlist_id,
            TrackLockService._active_filter(),
        ).execution_options(populate_existing=True)).all()
    binding = fingerprint({
        "created_at": utc_text(row.created_at), "revision": schedule_revision(row),
        "graph": list(graph) if graph else None, "config": configuration_digest(command),
        "pins": pin_evidence(pins), "connection": _connection_scope(storage, workspace_id),
    })
    return command, binding, pins


def _review(api, workspace, command, pins):
    payload, status = LiveExecutorContextService(api).schedule(command.definition.schedule_id, workspace)
    if status != 200:
        code = payload["operation"].get("error_code")
        if code == "routine_graph_linked":
            raise ToolError(code)
        if code == "configuration_changed":
            raise ToolError("pin_unresolved")
        if status in (403, 404):
            raise ToolError("not_found")
        if status == 429:
            raise ToolError("rate_limited", retryable=True)
        if status >= 500:
            raise ToolError("unavailable", retryable=True)
        raise ToolError("setup_prerequisites")

    review = payload["context"]
    extras, order = _order_review(api, workspace, command, pins, review)
    return review, extras, order


def _order_review(api, workspace, command, pins, review):
    extras, order = {}, {"exact_order_digest": None}
    definition = command.definition
    if (definition.job_type == "shuffle" and definition.algorithm_name == ALGORITHM
            and isinstance(definition.algorithm_params, dict)
            and type(definition.algorithm_params.get("jitter")) is int
            and definition.algorithm_params["jitter"] == 1):
        observed = read_preview_baseline(api, command.playlist_id, workspace.spotify_connection.spotify_id)
        planned = preview_routine_order(observed, pins)
        # A separate sample for pin resolution must describe the same playlist revision.
        checked = command.model_copy(update={"reviewed": {"reviewed_scope": review["review_binding"]["scope"]}})
        try:
            slots = ObservedPinRows(observed.tracks, observed.snapshot_id).resolve_locks(pins)
            require_review(checked, pins=slots, snapshot_id=observed.snapshot_id)
        except ReviewChanged:
            raise ToolError("review_changed") from None
        order = {"exact_order_digest": planned.digest, "exact_order_method": planned.method}
        sources, moves = planned.sources, planned.moves
        uris = [track["uri"] for track in observed.tracks]
        occurrence_only = bool(moves) and uris == [uris[source] for source in sources]
        extras = {"track_count": len(sources), "move_count": moves, "order_method": planned.method,
                  "date_warning": ("Spotify will reset Date Added when Raccoon replaces these tracks in batches. "
                                   "Undo and snapshots cannot restore those dates."
                                   if planned.method == "replace" else None),
                  "occurrence_only": occurrence_only,
                  "recovery_warning": ("Undo and snapshots cannot restore the original add dates of identical copies."
                                       if occurrence_only else None),
                  "position_mapping": [source + 1 for source in sources] if planned.method != "no_change" else []}
    return extras, order


def _plan(workspace, command, before, review, order):
    schedule_id = command.definition.schedule_id
    reviewed = {"reviewed_scope": review["review_binding"]["scope"]}
    _, after, pins = _capture(db.session, workspace.id, schedule_id, reviewed=reviewed)
    if before != after:
        raise ToolError("review_changed")
    private = {"schedule_id": schedule_id, "binding": before, "reviewed": reviewed, **order}
    expires_at = min([agent_grants.utcnow() + timedelta(minutes=10), *(p.expires_at for p in pins if p.expires_at)])
    return private, {
        "changes_schedule": False, "expires_at": utc_text(expires_at),
        "pinned_positions": sorted(pin.position + 1 for pin in pins),
    }


def browser_plan(actor, workspace, schedule_id, api, review):
    """Attach a private binding to the existing web review without persisting Spotify data."""
    command, before, pins = _capture(db.session, workspace.id, schedule_id)
    detail = get_routine(actor, {"schedule_id": schedule_id})
    extras, order = _order_review(api, workspace, command, pins, review)
    # If execution settings changed while the browser read names, refuse before offering the decision.
    if not pin_slots_need_observation(command.config.locks):
        try:
            reviewed = {"reviewed_scope": review["review_binding"]["scope"]}
            require_review(command.model_copy(update={"reviewed": reviewed}))
        except ReviewChanged:
            raise ToolError("review_changed") from None
    private, summary = _plan(workspace, command, before, review, order)
    return private, {**summary, **extras, **{key: detail[key] for key in (
        "revision", "timing", "enabled", "next_run_at", "graph_role",
    )}}


def prepare(context, args):
    """Project only owned, content-free facts. No titles, URIs, dated rows or private commands."""
    request = parse(RunPreviewRequest, args)
    schedule_id = parse_ref("routine", context.workspace_id, request.routine_ref)
    if schedule_id is None:
        raise ToolError("not_found")
    detail = get_routine(context, {"routine_ref": request.routine_ref})
    if detail["revision"] != request.expected_revision:
        raise ToolError("review_changed")
    if reason := detail["blocked_reason"]:
        raise ToolError(reason if reason in ("workspace_paused", "routine_graph_linked") else "setup_prerequisites")

    workspace, _, binding = targets.current_binding(context)
    command, before, pins = _capture(db.session, workspace.id, schedule_id, expected_revision=request.expected_revision)
    review, extras, order = targets.guarded_read(
        context, workspace, binding, lambda api: _review(api, workspace, command, pins), write=True,
    )
    private, summary = _plan(workspace, command, before, review, order)
    public = {
        **{key: detail[key] for key in (
            "routine_ref", "schedule_id", "revision", "job_type", "timing", "state", "graph_role",
            "jitter", "next_run_at",
        )},
        **summary, "action": "routine.run", "trigger": "manual",
        "enabled": review["current"]["is_enabled"], "steps": review["steps"],
        "algorithm": detail["algorithm"] if "shuffle" in command.steps else None,
        "resources": [{key: item[key] for key in ("role", "access", "mutation_type")} for item in review["resources"]],
        "source_count": review["current"]["source_count"], "drip": review["action"]["drip"],
        "rotation": review["action"]["rotation"], **extras,
    }
    return private, public


def order_worker_ready(plan, worker):
    """Keep older positional reviews usable during a rolling worker update."""
    if not plan.get("exact_order_digest"):
        return True
    versions = ["exact_order_version"]
    if plan.get("exact_order_method"):
        versions.append("exact_order_methods_version")
    return review_worker_ready(worker, *versions)


def capture_review(storage, workspace_id, plan, locks):
    """Capture the command from the current owned row under configuration and workspace locks."""
    schedule_id = plan["schedule_id"]
    target = storage.scalar(select(Schedule.target_playlist_id).filter_by(id=schedule_id, workspace_id=workspace_id))
    if not target:
        raise ToolError("review_changed")
    if not lock_configuration_targets(locks, [target], session=storage):
        raise ToolError("playlist_busy", retryable=True)
    command, binding, _ = _capture(storage, workspace_id, schedule_id, reviewed=plan["reviewed"])
    if binding != plan["binding"] or command.playlist_id != target:
        raise ToolError("review_changed")
    if plan["exact_order_digest"]:
        command = command.model_copy(update={
            "exact_order_digest": plan["exact_order_digest"], "exact_order_method": plan.get("exact_order_method"),
        })
    return command


def apply(context, plan, digest, *, on_admit):
    """Recheck under the queue's locks. Commit admission and the preview receipt together."""
    repository = OperationRepository()
    schedule_id = plan["schedule_id"]
    key = "routine-run:" + digest
    channel = getattr(context, "audience", "mcp")
    intent = {"schedule_id": schedule_id, "review": fingerprint(plan), "channel": channel}

    with ExitStack() as locks, repository._transaction(write=True) as storage:
        # Match normal admission's lock order before taking the grant's workspace lock.
        repository._admission_locks(storage, targets=(), workspace_id=context.workspace_id, request_key=key,
                                    schedule_id=schedule_id, scheduled_for=None)
        agent_grants.require_write(storage, context)

        def capture(session):
            budget = current_app.extensions["interactive_queue_limit"] if has_request_context() else nullcontext()
            with budget:
                command = capture_review(session, context.workspace_id, plan, locks)
                return command.reserved_targets, {"version": 1, "command": command.model_dump(mode="json")}

        try:
            accepted = repository.enqueue(
                kind="schedule_run", workspace_id=context.workspace_id, schedule_id=schedule_id, scheduled_for=None,
                intent=intent, command_factory=capture, request_key=key, storage=storage,
            )
        except PlaylistNeedsReview:
            raise ToolError("check_playlist") from None
        except BusyOperation:
            raise ToolError("playlist_busy", retryable=True) from None
        except (OutstandingOperationLimit, RateLimitExceeded):
            raise ToolError("rate_limited", retryable=True) from None
        except (WorkspaceAdmissionBlocked, RequestKeyConflict):
            raise ToolError("review_changed") from None

        receipt = {
            "status": "accepted", "action": "routine.run", "trigger": "manual", "channel": channel,
            "run_ref": make_ref("run", context.workspace_id, accepted.id),
            "routine_ref": make_ref("routine", context.workspace_id, schedule_id),
            "accepted_at": utc_text(accepted.admitted_at),
        }
        on_admit(storage, receipt)
        return receipt
