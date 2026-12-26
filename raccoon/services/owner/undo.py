"""Undo just the previous confirmed version in this connection's playlist history."""

import hmac

from pydantic import ValidationError
from sqlalchemy import select

from raccoon.models.agent_grant import AgentHistory
from raccoon.models.db import JobExecution, db
from raccoon.schemas.owner.undo import HistoryGet, HistoryView, UndoPreview
from raccoon.services import agent_playlist_targets as targets
from raccoon.services import signed_digest
from raccoon.services.agent_read import ToolError, parse_ref
from raccoon.services.agent_reorder import _connection_scope, history_scope
from raccoon.services.live_action_context_service import LiveActionContextService
from raccoon.services.live_operation_service import DirectFailure
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.schemas import UndoCommand
from raccoon.services.operations.history import HistoryStore
from raccoon.services.owner import direct_order
from raccoon.services.owner.routines import parse
from raccoon.services.state_service import StateError, StateService
from raccoon.services.workshop_commit_service import WorkshopCommitService

_NEXT = {
    None: "preview_undo", "no_history": "none", "at_original": "none", "current_order_changed": "review_snapshots",
    "playlist_busy": "check_operation", "check_playlist": "review_activity", "unsupported_order": "review_snapshots",
}


def _history(storage, context, binding, playlist_id):
    """Never import browser history. Bind even equivalent orders to their confirmed receipt."""
    try:
        history = HistoryStore(session=storage).session_for(
            context.workspace_id, history_scope(context), [playlist_id],
        )
    except StateError:
        raise ToolError("unavailable") from None
    entry = history.before[playlist_id]
    facts = fingerprint([targets.binding_bytes(context, binding, "undo").hex(), playlist_id, history.revisions, entry])
    revision = hmac.digest(signed_digest.key("raccoon.owner.history.v1"), facts.encode(), "sha256").hex()
    return history, entry, revision


def _read(context, workspace, owner, binding, playlist_id, *, write):
    observed = targets.guarded_read(
        context, workspace, binding,
        lambda api: WorkshopCommitService(api).read_complete(playlist_id, owner, require_owner=True),
        write=write,
    )
    history, entry, revision = _history(db.session, context, binding, playlist_id)
    reason = direct_order.blocked_reason(context, playlist_id)
    review = None
    if reason is None:
        if not entry:
            reason = "no_history"
        elif entry["current_index"] == 0:
            reason = "at_original"
        elif list(observed.track_uris) != StateService.get_current_uris(history, playlist_id):
            # Don't overwrite changes that happened after this connection's last verified receipt.
            reason = "current_order_changed"
        else:
            try:
                review = LiveActionContextService._undo(playlist_id, observed, history)
            except (StateError, DirectFailure):
                reason = "unsupported_order"
    fields = {
        "revision": revision, "saved_versions": len(entry["states"]) if entry else 0,
        "undo_steps": entry["current_index"] if entry else 0, "eligible": review is not None,
        "blocked_reason": reason, "next_action": _NEXT[reason],
    }
    return fields, review


def last_changed(context):
    """The playlist whose order this connection's last confirmed change was for, or None.

    None also when that change did not go through or was an undo: an older one is never meant.
    """
    run_ref = db.session.scalar(
        select(AgentHistory.run_ref).filter_by(
            workspace_id=context.workspace_id, grant_ref=context.grant_ref, tool="apply_preview", result_class="ok",
        ).order_by(AgentHistory.id.desc()).limit(1)
    )
    job = db.session.get(JobExecution, parse_ref("run", context.workspace_id, run_ref) or 0)
    stopped = ("failed", "rolled_back", "needs_attention")
    return job.targets[0] if job and job.kind == "workshop_commit" and job.state not in stopped else None


def current_revision(context, playlist_id):
    """The revision that a review of this playlist's undo has to name, without a look at Spotify."""
    _, _, binding = targets.current_binding(context)
    return _history(db.session, context, binding, playlist_id)[2]


def get_playlist_history(context, args):
    request = parse(HistoryGet, args)
    workspace, owner, binding = targets.current_binding(context)
    playlist_id = targets.open_reference(context, binding, request.playlist_ref)
    fields, _ = _read(context, workspace, owner, binding, playlist_id, write=False)
    return HistoryView(playlist_ref=request.playlist_ref, **fields).model_dump()


def _review(context, workspace, owner, binding, playlist_id, version):
    fields, review = _read(context, workspace, owner, binding, playlist_id, write=True)
    reason = fields["blocked_reason"]
    if fields["revision"] != version or reason == "current_order_changed":
        raise ToolError("review_changed")
    if reason in ("no_history", "at_original"):
        raise ToolError("setup_prerequisites")
    if reason is not None:
        raise ToolError(reason, retryable=reason == "playlist_busy")
    proof = review["review_binding"]
    return {
        "playlist_id": playlist_id, "revision": version,
        "connection": fingerprint(_connection_scope(db.session, context.workspace_id)),
        "reviewed": {
            "reviewed_scope": proof["scope"], "reviewed_before_order": proof["before_order"],
            "reviewed_history": proof["history"],
        },
    }, review


def prepare(context, args):
    request = parse(UndoPreview, args)
    workspace, owner, binding = targets.current_binding(context)
    playlist_id = targets.open_reference(context, binding, request.playlist_ref)
    plan, review = _review(context, workspace, owner, binding, playlist_id, request.expected_revision)
    action = review["action"]
    changes = review["current"]["track_uris"] != action["desired_track_uris"]
    moves = {key: action[key] for key in ("move_count", "takes_minutes") if key in action}
    return plan, {
        "action": "playlist.undo", "scope": "connection", "playlist_ref": request.playlist_ref,
        "revision": request.expected_revision, "current_track_count": review["current"]["track_count"],
        "track_count": len(action["desired_track_uris"]), "remaining_steps": action["selected_index"],
        "changes_spotify": changes, "resets_add_dates": changes and not moves, **action["summary"], **moves,
    }


def _capture(storage, context, binding, plan):
    playlist_id = plan["playlist_id"]
    history, _, revision = _history(storage, context, binding, playlist_id)
    if revision != plan["revision"]:
        raise ToolError("review_changed")
    try:
        selection = StateService.peek_undo(history, playlist_id)
        command = UndoCommand(playlist_id=playlist_id, selection=selection.state_dict(), reviewed=plan["reviewed"])
    except (StateError, ValidationError):
        raise ToolError("review_changed") from None
    return command, {"scope": history.scope, "imports": {}, "revisions": history.revisions}


def apply(context, plan, digest, *, on_admit):
    workspace, owner, binding = targets.current_binding(context)
    fresh, _ = _review(context, workspace, owner, binding, plan["playlist_id"], plan["revision"])
    if fresh != plan:
        raise ToolError("review_changed")
    return direct_order.admit(
        context, plan, digest, action="playlist.undo", on_admit=on_admit,
        build=lambda storage: _capture(storage, context, binding, plan),
    )
