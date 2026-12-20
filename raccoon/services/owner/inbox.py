"""Read local Inbox evidence and submit one reviewed selection to the existing dismissal worker."""

import hmac
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import select

from raccoon.models.db import RaidPlaylistLink, db
from raccoon.schemas.owner.inbox import (
    InboxDetail,
    InboxDismiss,
    InboxGet,
    InboxGroup,
    InboxList,
    InboxPage,
    PendingItem,
)
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.services import agent_grants, signed_digest
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from raccoon.services.agent_reorder import _connection_scope
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.commands.dismiss_capture import DismissRejected, capture_dismiss, recapture
from raccoon.services.operations.commands.dismiss_schemas import PendingDismissCommand
from raccoon.services.operations.commands.dismissal import BINDING_KEY
from raccoon.services.owner import direct_order
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.pending_raid_service import PendingRaidService

_DESTINATION = "inbox"
_CURSOR = "inbox_destinations"


def _binding(context):
    agent_grants.lock_current_grant(db.session, context)
    return targets.current_binding(context)[2]


def _item(workspace_id, key, created):
    return PendingItem(pending_ref=make_ref("pending", workspace_id, key), created_at=utc_text(created))


def list_inbox(context, arguments):
    request = parse(InboxList, arguments)
    binding = _binding(context)
    after = None
    if request.cursor:
        try:
            after = targets.open_reference(context, binding, request.cursor, role=_CURSOR)
        except ToolError:
            raise ToolError("invalid_cursor") from None
    page = PendingRaidService.inbox_summary(context.workspace_id, after)
    items = []
    for group in page["destinations"]:
        target = group["target_playlist_id"]
        if not is_playlist_id(target):
            raise ToolError("unavailable")
        # A local Inbox record is not proof of current provider ownership. Never issue a general playlist ref.
        items.append(InboxGroup(
            inbox_ref=targets.seal_reference(context, binding, target, role=_DESTINATION),
            pending_count=group["pending_count"],
            newest=[_item(context.workspace_id, row["id"], datetime.fromisoformat(row["created_at"]))
                    for row in group["tracks"]],
        ))
    cursor = page["next_cursor"]
    return InboxPage(items=items, next_cursor=targets.seal_reference(context, binding, cursor, role=_CURSOR)
                     if cursor else None).model_dump(mode="json")


def collection_binding(workspace_id, target):
    links = db.session.execute(select(RaidPlaylistLink.id, RaidPlaylistLink.raid_playlist_id).filter_by(
        workspace_id=workspace_id, target_playlist_id=target,
    )).all()
    if len(links) > 1:
        raise ToolError("review_changed")
    return {"id": links[0].id, "playlist_id": links[0].raid_playlist_id} if links else None


def _selection(context, request, *, draft_binding=None):
    # Staging reads the linked providers under a single dispatch guard. Its
    # final grant lock and local selection recheck follow the last network read.
    binding = _binding(context) if draft_binding is None else draft_binding
    if request.inbox_ref:
        target = targets.open_reference(context, binding, request.inbox_ref, role=_DESTINATION)
    else:
        target = targets.open_reference(context, binding, request.playlist_ref)
    rows = PendingRaidService.pending_identities(context.workspace_id, target, for_draft=draft_binding is not None)
    collection = collection_binding(context.workspace_id, target)
    digest = fingerprint([
        targets.binding_bytes(context, binding, _DESTINATION).hex(), target, collection,
        [(row.id, row.track_uri, utc_text(row.created_at)) for row in rows],
    ])
    revision = hmac.digest(signed_digest.key("raccoon.owner.inbox.v1"), digest.encode(), "sha256").hex()
    return target, binding, rows, revision, collection


def get_inbox(context, arguments):
    request = parse(InboxGet, arguments)
    target, binding, rows, revision, _ = _selection(context, request)
    start, total = _page_bounds(request, revision.encode(), len(rows))
    items = [_item(context.workspace_id, row.id, row.created_at) for row in rows[start:start + request.limit]]
    end = start + len(items)
    return InboxDetail(
        inbox_ref=request.inbox_ref or targets.seal_reference(context, binding, target, role=_DESTINATION),
        revision=revision, pending_count=total, items=items,
        next_cursor=_next_cursor(revision.encode(), end, total) if end < total else None,
    ).model_dump(mode="json")


def _refusal(error):
    if error.retryable:
        return ToolError("unavailable", retryable=True)
    return ToolError("review_changed")


def prepare(context, arguments):
    request = parse(InboxDismiss, arguments)
    target, _, rows, revision, collection = _selection(context, request)
    if request.expected_revision != revision:
        raise ToolError("review_changed")
    ids = [parse_ref("pending", context.workspace_id, ref) for ref in request.pending_refs]
    current = {row.id: row for row in rows}
    if any(key not in current for key in ids):
        raise ToolError("not_found")
    try:
        command = capture_dismiss(db.session, context.workspace_id, target, track_ids=ids,
                                  expected_uris=[current[key].track_uri for key in ids])
    except DismissRejected as error:
        raise _refusal(error) from None
    if command.model_dump()["source_binding"] != collection:
        raise ToolError("review_changed")
    for playlist_id in command.reserved_targets:
        direct_order.check_available(context, playlist_id)
    plan = {
        "connection": fingerprint(_connection_scope(db.session, context.workspace_id)),
        "revision": revision, "command": command.model_dump(mode="json"),
    }
    cleanup = command.source_binding is not None
    public = {
        "action": "inbox.dismiss", "revision": revision, "dismiss_count": len(ids),
        "pending_refs": request.pending_refs, "target_playlist_changes": False,
        "collection_cleanup": "remove_all_matching_copies" if cleanup else "not_required",
        "dismissal_retained_if_cleanup_fails": cleanup, "includes_later_arrivals": False,
        **({"inbox_ref": request.inbox_ref} if request.inbox_ref else {"playlist_ref": request.playlist_ref}),
    }
    return plan, public


def apply(context, plan, digest, *, on_admit):
    def build(storage):
        try:
            command = PendingDismissCommand.model_validate(plan["command"])
            # Only the reviewed IDs and linked collection matter here. Later arrivals remain pending.
            recapture(storage, context.workspace_id, command)
        except DismissRejected as error:
            raise _refusal(error) from None
        except ValidationError:
            raise ToolError("review_changed") from None
        return command, None

    return direct_order.admit(context, plan, digest, action="inbox.dismiss", build=build, on_admit=on_admit)


def effect(state, journal):
    """A queued request has no effect proof. Local dismissal survives a failed collection cleanup."""
    if not isinstance(journal, dict) or state not in ("succeeded", "failed", "rolled_back", "needs_attention"):
        return "unknown"
    result, boundaries = journal.get("result"), journal.get("boundaries")
    if not isinstance(result, dict) or not isinstance(boundaries, dict):
        return "unknown"
    accepted = boundaries.get("accepted")
    if not isinstance(accepted, list) or not all(isinstance(step, dict) for step in accepted):
        return "unknown"
    steps = {step.get("name"): step.get("result") for step in accepted if isinstance(step.get("name"), str)}
    local = steps.get("dismiss")
    receipt = local.get("receipt") if isinstance(local, dict) else None
    if not isinstance(receipt, dict) or result.get("database_status") != "complete":
        return "unknown"
    try:
        frozen = journal["runtime"]["prepared"][BINDING_KEY]["command"]
        command = PendingDismissCommand.model_validate(frozen)
    except (TypeError, KeyError, ValidationError):
        return "unknown"
    if (not command.pending_rows or command.playlist_id != result.get("playlist_id")
            or receipt.get("confirmed_ids") != command.track_ids or result.get("dismissed_ids") != command.track_ids
            or receipt.get("track_uris") != [row.track_uri for row in command.pending_rows]):
        return "unknown"
    if state != "succeeded":
        return "partial_known"
    if result.get("success") is not True or result.get("error_code"):
        return "unknown"
    if command.source_binding is None:
        if result.get("source_status") == "not_required" and result.get("source_playlist_id") is None:
            return "target_verified"
        return "unknown"
    cleanup = steps.get("dismiss_cleanup")
    proof = cleanup.get("result") if isinstance(cleanup, dict) else None
    removed = result.get("source_removed_count")
    if (result.get("source_playlist_id") == command.source_binding.playlist_id
            and result.get("source_status") == "complete" and isinstance(proof, dict)
            and proof.get("source_status") == "complete" and type(removed) is int and removed >= 0
            and proof.get("source_removed_count") == removed):
        return "target_verified"
    return "unknown"
