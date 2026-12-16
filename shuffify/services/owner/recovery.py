"""Recover a known partial operation through its existing immutable, worker-verified child."""

import json
from itertools import zip_longest

from sqlalchemy import select

from shuffify.models.db import JobExecution, db
from shuffify.schemas.owner.recovery import RestorePreview
from shuffify.services import agent_playlist_targets as targets
from shuffify.services import agent_read
from shuffify.services.agent_read import ToolError
from shuffify.services.agent_reorder import _connection_scope, history_scope
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations import restore_review
from shuffify.services.operations.commands.restore import capture_command
from shuffify.services.operations.history import HistoryStore
from shuffify.services.operations.restoration import RestoreUnavailable, capture_restore
from shuffify.services.operations.restore_attempts import require_no_attempt
from shuffify.services.owner import direct_order, holds, library
from shuffify.services.owner.routines import parse
from shuffify.services.state_service import StateError


def _review(context, parent_id):
    workspace, owner, binding = targets.current_binding(context)
    parent = db.session.scalar(select(JobExecution).filter_by(id=parent_id, workspace_id=workspace.id)
                               .execution_options(populate_existing=True))
    if parent is None:
        raise ToolError("not_found")
    try:
        captured = capture_restore(parent, workspace.id)
        require_no_attempt(db.session, workspace.id, parent_id)
    except RestoreUnavailable:
        raise ToolError("review_changed") from None

    def read(api):
        owned = {target: holds.editor(api, target, owner)["owner"]["id"] == owner for target in captured.targets}
        before = restore_review.read_all(
            captured, lambda resource: restore_review.read_tracks(api, workspace, resource),
            lambda resource: restore_review.read_metadata(api, workspace, resource),
        )

        return before, owned

    before, owned = targets.guarded_read(context, workspace, binding, read, write=True)
    proof = restore_review.bindings(captured, before)
    private = {
        "parent_id": parent_id, "reviewed": proof.model_dump(mode="json"),
        "revision": proof.reviewed_scope, "connection": fingerprint(_connection_scope(db.session, workspace.id)),
    }
    private["access"] = owned
    return private, captured, before, binding


def prepare(context, args):
    request = parse(RestorePreview, args)
    parent_id = agent_read.parse_ref("run", context.workspace_id, request.run_ref)
    if parent_id is None:
        raise ToolError("not_found")
    private, captured, before, binding = _review(context, parent_id)

    def private_review(reason):
        return None, {
            "status": "owner_review_required", "run_ref": request.run_ref,
            "web_url": agent_read.web_url(agent_read.run_path(request.run_ref)), "reason": reason,
            "resource_count": len(captured.observations), "write_count": len(captured.resources),
        }

    if any(set(item.metadata) - {"public"} for item in captured.resources):
        return private_review("private_metadata")
    desired = {item.playlist_id: item for item in captured.resources}
    resources = []
    for item in captured.observations:
        playlist = item.playlist_id
        current, restore = before[playlist], desired.get(playlist)
        owned = private["access"][playlist]
        entry = {
            "playlist_ref": targets.seal_reference(context, binding, playlist, role="playlist" if owned
                                          else library._COLLABORATION),
            "access": "owner" if owned else "collaborator",
            "role": "restore" if restore else "guard", "scope": item.scope,
        }
        if "track_uris" in current:
            entry["current_count"] = len(current["track_uris"])
        if restore and restore.track_uris is not None:
            order = current["track_uris"]
            entry.update(desired_count=len(restore.track_uris),
                         changed_positions=sum(a != b for a, b in zip_longest(order, restore.track_uris)))
        if restore and "public" in restore.metadata:
            if type(current["metadata"].get("public")) is not bool or type(restore.metadata["public"]) is not bool:
                raise ToolError("unsupported_change")
            entry.update(current_public=current["metadata"]["public"], desired_public=restore.metadata["public"])
        resources.append(entry)
    # The owner must see every role and effect together, including guard-only observations.
    if len(json.dumps(resources).encode()) > agent_read.MAX_RESPONSE_BYTES - 1024:
        return private_review("large_scope")
    return private, {
        "action": "operation.restore", "run_ref": request.run_ref, "resources": resources,
        "consequence": "Restore each listed target to its original state. Guard playlists must stay unchanged.",
    }


def _capture(storage, context, plan):
    try:
        command = capture_command(storage, context.workspace_id, plan["parent_id"], plan["reviewed"])
        history = HistoryStore(session=storage).capture(
            context.workspace_id, history_scope(context), command.reserved_targets,
        )
        return command, history
    except (RestoreUnavailable, StateError):
        raise ToolError("review_changed") from None


def apply(context, plan, digest, *, on_admit):
    fresh, *_ = _review(context, plan["parent_id"])
    if fresh != plan:
        raise ToolError("review_changed")
    return direct_order.admit(
        context, plan, digest, action=direct_order.OPERATION_RESTORE, on_admit=on_admit,
        build=lambda storage: _capture(storage, context, plan),
    )


def confirmed_child(workspace_id, operation_id, journal):
    """A terminal child alone cannot resolve the parent. Check their reciprocal receipts."""
    result = journal.get("result")
    if not isinstance(result, dict):
        return False
    parent_id = result.get("parent_operation_id")
    if type(parent_id) is not int:
        return False
    parent = db.session.scalar(select(JobExecution.journal).where(
        JobExecution.id == parent_id, JobExecution.workspace_id == workspace_id,
        JobExecution.state == "needs_attention",
    ))
    if not agent_read._restored(workspace_id, parent_id, parent):
        return False
    return parent["runtime"]["restoration"]["operation_id"] == operation_id
