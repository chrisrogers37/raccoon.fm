"""Review a stored order and admit its exact restoration through the direct worker."""

from pydantic import ValidationError
from sqlalchemy import select

from raccoon.models.db import PlaylistSnapshot, db
from raccoon.schemas.owner.snapshots import SnapshotRestore
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError
from raccoon.services.agent_reorder import _connection_scope, history_scope
from raccoon.services.live_action_context_service import LiveActionContextService
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.schemas import SnapshotRestoreCommand
from raccoon.services.operations.history import HistoryStore
from raccoon.services.owner import direct_order, library, snapshots
from raccoon.services.owner.routines import parse
from raccoon.services.state_service import StateError


def _owned(storage, context, binding, snapshot_id, version):
    row = storage.scalar(select(PlaylistSnapshot).filter_by(id=snapshot_id, workspace_id=context.workspace_id)
                         .execution_options(populate_existing=True))
    if row is None or snapshots.revision(context, binding, row) != version:
        raise ToolError("review_changed")
    return row


def _review(context, workspace, binding, snapshot_id, version, *, owned):
    def read(api):
        if not owned:
            target = _owned(db.session, context, binding, snapshot_id, version).playlist_id
            library.require_collaboration(api, workspace.spotify_connection.spotify_id, target)
        payload, status = LiveActionContextService(api).snapshot_restore(snapshot_id, workspace, require_owner=owned)
        if status in (403, 404):
            raise ToolError("not_found")
        if status == 429:
            raise ToolError("rate_limited", retryable=True)
        if status >= 500:
            raise ToolError("unavailable", retryable=True)
        if status == 400 and payload.get("operation", {}).get("error_code") == "empty_snapshot":
            raise ToolError("empty_snapshot")
        if status != 200:
            raise ToolError("unsupported_order")
        return payload["context"]

    review = targets.guarded_read(context, workspace, binding, read, write=True)
    row = _owned(db.session, context, binding, snapshot_id, version)
    proof = review["review_binding"]
    plan = {
        "id": snapshot_id, "revision": version,
        "connection": fingerprint(_connection_scope(db.session, context.workspace_id)),
        "reviewed": {"reviewed_scope": proof["scope"], "reviewed_before_order": proof["before_order"]},
    }
    if not owned:
        plan["collaborative"] = True
    return plan, row, review


def prepare(context, args):
    request = parse(SnapshotRestore, args)
    workspace, _, binding = targets.current_binding(context)
    row, version, owned = snapshots.resolve_snapshot(context, binding, request.snapshot_ref)
    if version != request.expected_revision:
        raise ToolError("review_changed")
    plan, row, review = _review(context, workspace, binding, row.id, version, owned=owned)
    direct_order.check_available(context, row.playlist_id)
    summary = {
        **snapshots._view(context, binding, row, request.snapshot_ref).model_dump(mode="json"),
        "action": "snapshot.restore", "current_track_count": review["current"]["track_count"],
        **review["action"]["summary"],
    }
    if review["current"]["track_uris"] == review["action"]["desired_track_uris"]:
        return None, {**summary, "status": "no_changes", "changes_spotify": False}
    return plan, {**summary, "changes_spotify": True}


def _capture(storage, context, binding, plan):
    row = _owned(storage, context, binding, plan["id"], plan["revision"])
    try:
        command = SnapshotRestoreCommand(
            playlist_id=row.playlist_id, snapshot={**row.to_dict(), "workspace_id": context.workspace_id},
            reviewed=plan["reviewed"],
        )
        history = HistoryStore(session=storage).capture(context.workspace_id, history_scope(context), [row.playlist_id])
    except (ValidationError, StateError):
        raise ToolError("review_changed") from None
    return command, history


def apply(context, plan, digest, *, on_admit):
    """Reject order drift before admission. The existing worker checks again inside its target lock."""
    workspace, _, binding = targets.current_binding(context)
    _owned(db.session, context, binding, plan["id"], plan["revision"])
    fresh, _, _ = _review(context, workspace, binding, plan["id"], plan["revision"],
                          owned=not plan.get("collaborative"))
    if fresh != plan:
        raise ToolError("review_changed")
    return direct_order.admit(
        context, plan, digest, action="snapshot.restore", on_admit=on_admit,
        build=lambda storage: _capture(storage, context, binding, plan),
    )
