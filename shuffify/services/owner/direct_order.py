"""Admit one confirmed direct action with the existing durable worker and its exact resource locks."""

from contextlib import nullcontext

from flask import current_app, has_request_context
from flask_limiter.errors import RateLimitExceeded

from shuffify.models.db import db
from shuffify.services import agent_grants
from shuffify.services.agent_read import ToolError, make_ref, utc_text
from shuffify.services.agent_reorder import _connection_scope
from shuffify.services.live_review_bindings import fingerprint
from shuffify.services.operations.repository import (
    BusyOperation,
    OperationRepository,
    OutstandingOperationLimit,
    PlaylistNeedsReview,
    RequestKeyConflict,
)
from shuffify.services.workspace_control import WorkspaceAdmissionBlocked

UNDO = "playlist.undo"
RESTORE = "snapshot.restore"
OPERATION_RESTORE = "operation.restore"
DISMISS = "inbox.dismiss"
VISIBILITY = "playlist.visibility"
SHUFFLE = "playlist.shuffle"


def blocked_reason(context, playlist_id):
    """Avoid recording partial results or removing recovery options while a target is held."""
    repository = OperationRepository()
    selected = [playlist_id]
    if repository._unresolved_attention(db.session, context.workspace_id, selected) is not None:
        return "check_playlist"
    overlap = repository._target_overlap(selected)
    if repository._admission_blocker(db.session, overlap, selected, context.workspace_id) is not None:
        return "playlist_busy"
    return None


def check_available(context, playlist_id):
    if reason := blocked_reason(context, playlist_id):
        raise ToolError(reason, retryable=reason == "playlist_busy")


def admit(context, plan, digest, *, action, build, on_admit, task_key=None):
    """Capture local facts after replay lookup, with a durable receipt in the queue transaction."""
    db.session.rollback()  # Release the review's grant locks before taking the queue lock.
    repository = OperationRepository()
    key = (task_key or action.replace(".", "-")) + ":" + digest
    intent = {"review": fingerprint(plan), "channel": context.audience}
    with repository._transaction(write=True) as storage:
        repository._admission_locks(storage, targets=(), workspace_id=context.workspace_id, request_key=key,
                                    schedule_id=None, scheduled_for=None)
        agent_grants.require_write(storage, context)

        def capture(session):
            budget = current_app.extensions["interactive_queue_limit"] if has_request_context() else nullcontext()
            with budget:
                if fingerprint(_connection_scope(session, context.workspace_id)) != plan["connection"]:
                    raise ToolError("review_changed")
                command, history = build(session)
                payload = {"version": 1, "command": command.model_dump(mode="json")}
                if history is not None:
                    payload["history"] = history
                return getattr(command, "reserved_targets", [command.playlist_id]), payload

        try:
            accepted = repository.enqueue(
                kind={
                    "asset.create": "setup_playlist_create", "archive.link": "pair_create",
                    "collection.link": "raid_link_create", "archive.unarchive": "unarchive",
                    "collection.collect": "raid_now", "collection.add": "drip_now",
                    "collection.collect_and_add": "raid_and_drip",
                    "workshop.commit": "workshop_commit",
                    "cleanup.promote": "workshop_finalize_raids", "cleanup.return": "workshop_finalize_restore",
                    "cleanup.append": "workshop_archive_append",
                    UNDO: "undo", RESTORE: "snapshot_restore", DISMISS: "pending_dismiss",
                    VISIBILITY: "visibility", SHUFFLE: "workshop_commit", OPERATION_RESTORE: "operation_restore",
                }[action],
                workspace_id=context.workspace_id, intent=intent,
                command_factory=capture, request_key=key, storage=storage,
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
            "status": "accepted", "action": action,
            "channel": context.audience, "revision": plan["revision"],
            "run_ref": make_ref("run", context.workspace_id, accepted.id),
            "accepted_at": utc_text(accepted.admitted_at),
        }
        on_admit(storage, receipt)
        return receipt
