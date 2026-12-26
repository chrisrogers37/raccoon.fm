"""Confirmed owner changes to saved routines. The caller commits the receipt and change together."""

import secrets
from contextlib import ExitStack
from types import SimpleNamespace

from sqlalchemy import select

from raccoon.models.db import RoutineActivationReceipt, Schedule, db
from raccoon.schemas.owner.schedules import (
    RoutineCreateRequest,
    RoutineDeleteRequest,
    RoutineEditRequest,
    RoutineStateRequest,
)
from raccoon.services import agent_grants
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import playlist_setup_service as setup
from raccoon.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from raccoon.services.agent_setup_apply import (
    _connection_binding,
    _grant_binding,
    _lock_setup_execution,
    _require_write_context,
)
from raccoon.services.owner.activation import activation_key, preview_digest
from raccoon.services.owner.routines import _timing, parse
from raccoon.services.playlist_lock import lock_configuration_targets
from raccoon.services.routine_activation_service import (
    ActivationEvidence,
    DefinitionError,
    RoutineActivationService,
    stage_state_change,
    validate_resume,
)
from raccoon.services.routine_graph_closing import run_under_way
from raccoon.services.routine_graph_registration import (
    CHANGED,
    CONTINUES,
    linked_graph,
    linked_schedules,
    others_after,
    schedule_membership,
)
from raccoon.services.routine_policy import NEWEST_FIRST_NOTICE, RoutinePolicyError, check_routine_write
from raccoon.services.schedule_utils import schedule_revision, serialize_timing, stored_definition
from raccoon.services.scheduler_service import (
    DELETE_ALL,
    LINKED_RUN_MESSAGE,
    ScheduleReviewChanged,
    stage_linked_delete,
)

CREATE = "preview_routine_create"
EDIT = "preview_routine_edit"
STATE = "preview_routine_state"
DELETE = "preview_routine_delete"


def _request(tool, args):
    if tool == CREATE:
        return parse(RoutineCreateRequest, args)
    if tool == EDIT:
        return parse(RoutineEditRequest, args)
    if tool == STATE:
        return parse(RoutineStateRequest, args)
    if tool == DELETE:
        return parse(RoutineDeleteRequest, args)
    raise ToolError("invalid_input")


def _owned(context, ref, *, lock=False):
    ident = parse_ref("routine", context.workspace_id, ref)
    if ident is None:
        return None
    query = select(Schedule).filter_by(workspace_id=context.workspace_id, id=ident)
    return db.session.scalar((query.with_for_update() if lock else query).execution_options(populate_existing=True))


def _check_resume(context, workspace, binding, row):
    """Read permissions and dependencies before taking the workspace lock, just as in setup review."""
    def validate(api):
        _, state = setup.PlaylistSetupService.get_context_and_state(workspace, row.target_playlist_id, api)
        try:
            validate_resume(api, workspace, row, state)
        except DefinitionError:
            raise ToolError("setup_prerequisites") from None
        return setup.configuration_revision(state)

    return targets.guarded_read(context, workspace, binding, validate, write=True)


def _check_capacity(row):
    try:
        return check_routine_write(
            row.workspace_id, row.target_playlist_id, row.schedule_type, row.schedule_value, existing_id=row.id,
        )
    except RoutinePolicyError:
        raise ToolError("setup_prerequisites") from None


def _plan(context, tool, request, row, connection, dependencies, *, lock=False):
    if row is None or schedule_revision(row) != request.expected_revision:
        raise ToolError("review_changed")
    if dependencies is not None:
        current = setup.read_state(row.workspace_id, row.target_playlist_id)
        if setup.configuration_revision(current) != dependencies:
            raise ToolError("review_changed")
    return {
        "version": 1, "tool": tool, "request": request.model_dump(), "grant": _grant_binding(context),
        "connection": connection, "created_at": utc_text(row.created_at), "target": row.target_playlist_id,
        "graph": schedule_membership(db.session, row, lock=lock), "dependencies": dependencies,
    }


def _linked_effect(request, row):
    """What a deletion does to the routines linked with this one, in words an agent can pass on."""
    graph = linked_graph(db.session, row)
    rows, effect = linked_schedules(db.session, graph), "all_deleted"
    if request.linked_routines == DELETE_ALL:
        note = f"All {len(rows)} linked routines are deleted, and none of them runs any more."
    else:
        rows = [other for other in rows if other.id != row.id]
        after, effect = others_after(db.session, graph, row), "others_continue"
        if len(rows) == 1:
            note = "The other linked routine goes on without it, at the same time, on its own."
        elif after == CONTINUES:
            note = f"The other {len(rows)} linked routines go on without it, at the same time and in the same order."
        else:
            effect, note = "others_stay_stopped", f"The other {len(rows)} linked routines stay stopped, because " + (
                "one of them was changed after they were linked. "
                "Open Routines on the site and choose Let them go on."
                if after == CHANGED else "one of them can't run the way it is set up now.")
    return {
        "graph_effect": effect, "linked_note": note,
        "linked_routines": [{
            "routine_ref": make_ref("routine", other.workspace_id, other.id), "schedule_id": other.id,
            "job_type": other.job_type,
        } for other in rows],
    }


def _check_linked_run(request, row):
    """A chain can't close up while it runs. Deleting all of it needs no such wait."""
    graph = linked_graph(db.session, row)
    if graph is not None and request.linked_routines != DELETE_ALL and run_under_way(
            db.session, graph, agent_grants.utcnow()):
        raise ToolError("playlist_busy", retryable=True, next_action=LINKED_RUN_MESSAGE)


def _summary(tool, request, row, graph):
    role = ("anchor" if row.id == graph[2] else "linked") if graph else None
    summary = {
        "routine_ref": request.routine_ref, "schedule_id": row.id, "revision": request.expected_revision,
        "job_type": row.job_type, "timing": _timing(serialize_timing(row)).model_dump(exclude_unset=True),
        "enabled": row.is_enabled, "graph_role": role, "runs_now": False,
    }
    if tool == DELETE:
        return {
            **summary, "action": "routine.delete", "removes_legacy_history": True,
            "retains_run_receipts": True, "retains_snapshots": True, "deletes_playlist": False,
            "graph_effect": None, **(_linked_effect(request, row) if graph else {}),
        }
    return {
        **summary, "action": "routine.state", "desired_enabled": request.desired_enabled,
        "graph_effect": ("recheck_all_members" if request.desired_enabled else "block_graph") if graph else None,
    }


def prepare(context, tool, args):
    _require_write_context(context)
    request = _request(tool, args)
    workspace, owner, binding = targets.current_binding(context)
    if tool in (CREATE, EDIT):
        return _prepare_definition(context, tool, request, workspace, owner, binding)
    row = _owned(context, request.routine_ref)
    if row is None:
        raise ToolError("not_found")
    if schedule_revision(row) != request.expected_revision:
        raise ToolError("review_changed")
    if tool == STATE and not row.target_playlist_id:
        raise ToolError("setup_prerequisites")
    dependencies = None
    if tool == STATE and request.desired_enabled and not row.is_enabled:
        dependencies = _check_resume(context, workspace, binding, row)
    else:
        agent_grants.require_write(db.session, context)
        targets.require_current_binding(context, workspace, binding, write=True)
    row = _owned(context, request.routine_ref)
    plan = _plan(context, tool, request, row, _connection_binding(owner, binding), dependencies)
    if tool == DELETE:
        _check_linked_run(request, row)
    public = _summary(tool, request, row, plan["graph"])
    if tool == STATE and request.desired_enabled == row.is_enabled:
        return None, {**public, "status": "no_changes", "graph_effect": None}
    if dependencies is not None:
        _check_capacity(row)
    return plan, public


def apply(context, plan, *, prior_receipt):
    _require_write_context(context)
    if plan.get("version") != 1 or plan.get("grant") != _grant_binding(context):
        raise ToolError("review_changed")
    tool = plan["tool"]
    workspace, owner, binding = targets.current_binding(context)
    if tool in (CREATE, EDIT):
        return _apply_definition(context, plan, workspace, owner, binding, prior_receipt)
    request = _request(tool, plan["request"])
    connection = _connection_binding(owner, binding)
    row = _owned(context, request.routine_ref)
    dependencies = None
    # Avoid provider reads for a replay, a moved target or an unrelated connection.
    if (plan["dependencies"] is not None and connection == plan["connection"] and row is not None
            and schedule_revision(row) == request.expected_revision and utc_text(row.created_at) == plan["created_at"]):
        dependencies = _check_resume(context, workspace, binding, row)
    else:
        agent_grants.require_write(db.session, context)
        targets.require_current_binding(context, workspace, binding, write=True)
    previous = prior_receipt()
    if previous is not None:
        return previous
    if row is None or connection != plan["connection"]:
        raise ToolError("review_changed")
    with ExitStack() as locks:
        target = plan["target"] or f"unbound-schedule:{row.id}"
        if tool == DELETE and not _lock_setup_execution(locks, target):
            raise ToolError("playlist_busy", retryable=True)
        if not lock_configuration_targets(locks, [target], session=db.session):
            raise ToolError("playlist_busy", retryable=True)
        row = _owned(context, request.routine_ref, lock=True)
        if _plan(context, tool, request, row, connection, dependencies, lock=tool == DELETE) != plan:
            raise ToolError("review_changed")
        receipt = {"status": "applied", "routine_ref": request.routine_ref, "schedule_id": row.id}
        if tool == STATE:
            broken_grant = _check_capacity(row) if request.desired_enabled else None
            stage_state_change(row, request.desired_enabled, broken_grant)
            db.session.flush()
            return {**receipt, "action": "routine.state", "enabled": row.is_enabled, "revision": schedule_revision(row)}
        _check_linked_run(request, row)
        try:
            stage_linked_delete(row, linked=request.linked_routines)
        except ScheduleReviewChanged:
            raise ToolError("review_changed") from None
        return {**receipt, "action": "routine.delete", "deleted": True}


def _refusal(result, *, applying=False):
    payload, status = result
    code = payload["error_code"]
    if status >= 500:
        raise ToolError("unavailable", retryable=True)
    if code == "workspace_paused":
        raise ToolError("workspace_paused")
    if code == "intent_expired":
        raise ToolError("review_expired")
    if applying or code in ("routine_changed", "prerequisites_changed"):
        raise ToolError("review_changed")
    if code in ("routine_not_found", "access_denied", "playlist_not_found"):
        raise ToolError("not_found")
    if code == "routine_graph_member":
        raise ToolError("routine_graph_linked")
    if code == "invalid_definition":
        path = payload.get("field_errors", [{}])[0].get("path")
        if path not in ("definition.job_type", "definition.target_playlist_id"):
            raise ToolError("invalid_input")
    raise ToolError("setup_prerequisites")


def _prepare_definition(context, tool, args, workspace, owner, binding):
    """Only the sealed review carries the signed intent, provider identifiers and normalized definition."""
    definition = args.model_dump(
        mode="json", include={"job_type", "algorithm_name", "algorithm_params", "timing"}, exclude_unset=True,
    )
    ref = secrets.token_urlsafe(24)
    request = {"request_key": activation_key(context, preview_digest(ref), workspace), "definition": definition}
    target = targets.open_reference(context, binding, args.playlist_ref) if args.playlist_ref else None
    existing = None
    if tool == EDIT:
        existing = _owned(context, args.routine_ref)
        if existing is None:
            raise ToolError("not_found")
        if schedule_revision(existing) != args.expected_revision:
            raise ToolError("review_changed")
        if target:
            if existing.target_playlist_id:
                raise ToolError("invalid_input")
            request["rebind_target"] = True
        else:
            target = existing.target_playlist_id
            if not target:
                raise ToolError("setup_prerequisites")
        request.update(schedule_id=existing.id, expected_revision=args.expected_revision)
        if args.desired_enabled is not None:
            request["desired_enabled"] = args.desired_enabled
    else:
        request["create_another"] = args.create_another
        if args.starter_policy_version is not None:
            request["starter_policy_version"] = args.starter_policy_version
    created_at = utc_text(existing.created_at) if existing else None
    review, status = targets.guarded_read(
        context, workspace, binding,
        lambda api: RoutineActivationService.review(api, workspace, target, request), write=True,
    )
    if status != 200:
        _refusal((review, status))
    if review["candidate_schedule_ids"] and not request.get("create_another"):
        raise ToolError("existing_routine")
    request.update({key: review[key] for key in ("intent", "dependency_revision", "definition")})
    saved = request["definition"]
    try:
        check_routine_write(workspace.id, target, saved["schedule_type"], saved["schedule_value"],
                            existing_id=request.get("schedule_id"), definition_edit=True)
    except RoutinePolicyError as error:
        raise ToolError("routine_graph_linked" if error.code == "routine_graph_member"
                        else "setup_prerequisites", next_action=str(error)) from None
    scope = review["resource_scope"]
    rebind = request.get("rebind_target", False)
    enabled = not rebind and request.get("desired_enabled", existing.is_enabled if existing else True)
    public = {
        "action": "routine.create" if tool == CREATE else "routine.edit", "runs_now": False,
        "playlist_ref": args.playlist_ref or targets.seal_reference(context, binding, target),
        "job_type": saved["job_type"], "desired_enabled": enabled, "rebind_target": rebind,
        "timing": _timing(serialize_timing(SimpleNamespace(**saved))).model_dump(exclude_unset=True),
        "source_count": len(scope["source_ids"]) + len(scope["routine_only_source_playlist_ids"]),
        "has_collection": scope["collection_id"] is not None, "has_archive": scope["archive_id"] is not None,
    }
    if NEWEST_FIRST_NOTICE in review["warnings"]:
        public["date_warning"] = NEWEST_FIRST_NOTICE
    # The target-only repair path can contain unvalidated legacy options. Do not project them.
    if not rebind:
        public.update(algorithm_name=saved["algorithm_name"], algorithm_params=saved["algorithm_params"])
    if starter := request["intent"].get("starter"):
        public.update(starter_policy_version=starter["policy_version"], first_due_at=starter["first_due_at"])
        if starter["first_due_at"]:
            # Never advertise a decision window beyond the reviewed first occurrence.
            public["expires_at"] = starter["first_due_at"]
    if existing:
        public.update(schedule_id=existing.id, routine_ref=args.routine_ref, revision=args.expected_revision,
                      enabled=existing.is_enabled)
        if not rebind and stored_definition(existing) == saved and existing.is_enabled == enabled:
            return None, {**public, "status": "no_changes"}
    else:
        public.update(create_another=args.create_another, same_kind_count=len(review["candidate_schedule_ids"]))
    return {
        "version": 1, "tool": tool, "grant": _grant_binding(context), "created_at": created_at,
        "connection": _connection_binding(owner, binding), "request": request, "target": target,
        "_activation_preview_ref": ref,
    }, public


def _apply_definition(context, plan, workspace, owner, binding, prior_receipt):
    """Use normal activation evidence and staging, with no inner commit or scheduler call."""
    if _connection_binding(owner, binding) != plan["connection"]:
        raise ToolError("review_changed")
    target, request = plan["target"], plan["request"]
    editing = plan["tool"] == EDIT
    lock_targets = [target]
    if request.get("rebind_target"):
        lock_targets.append(f"unbound-schedule:{request['schedule_id']}")
    with ExitStack() as locks:
        execution_lock = editing or request.get("starter_policy_version")
        if execution_lock and not all(_lock_setup_execution(locks, key) for key in sorted(lock_targets)):
            raise ToolError("playlist_busy", retryable=True)
        if not lock_configuration_targets(locks, lock_targets, session=db.session):
            raise ToolError("playlist_busy", retryable=True)
        evidence = targets.guarded_read(
            context, workspace, binding,
            lambda api: RoutineActivationService.validate_activation(api, workspace, target, request), write=True,
        )
        previous = prior_receipt()
        if previous is not None:
            return previous
        if not isinstance(evidence, ActivationEvidence):
            _refusal(evidence, applying=True)
        if editing:
            row = evidence.existing
            db.session.refresh(row, with_for_update=True)
            if (row.workspace_id != workspace.id or utc_text(row.created_at) != plan["created_at"]
                    or schedule_revision(row) != request["expected_revision"]):
                raise ToolError("review_changed")
        if setup.configuration_revision(setup.read_state(workspace.id, target)) != request["dependency_revision"]:
            raise ToolError("review_changed")
        try:
            receipt = RoutineActivationService.stage_activation(workspace, target, request, evidence)
        except RoutinePolicyError as error:
            code = "review_changed" if error.code == "routine_graph_member" else "setup_prerequisites"
            raise ToolError(code) from None
        if not isinstance(receipt, RoutineActivationReceipt):
            _refusal(receipt, applying=True)
        if receipt.rejection_code:
            raise ToolError("review_expired")
        db.session.flush()
        row = db.session.get(Schedule, receipt.schedule_id)
        return {
            "status": "applied", "action": "routine.edit" if editing else "routine.create",
            "schedule_id": row.id, "routine_ref": make_ref("routine", workspace.id, row.id),
            "revision": schedule_revision(row), "enabled": row.is_enabled, "accepted_at": utc_text(receipt.accepted_at),
        }
