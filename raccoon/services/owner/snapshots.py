"""Grant-scoped snapshot metadata and confirmed local changes, never raw track lists."""

import hmac

from pydantic import ValidationError

from raccoon.enums import SnapshotType
from raccoon.models.db import PlaylistSnapshot, db
from raccoon.schemas.owner.snapshots import (
    SnapshotCreate,
    SnapshotDelete,
    SnapshotGet,
    SnapshotList,
    SnapshotPage,
    SnapshotView,
)
from raccoon.schemas.snapshot_requests import ManualSnapshotRequest
from raccoon.services import agent_grants, signed_digest
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, utc_text
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.owner import drafts, library
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotNotFoundError, PlaylistSnapshotService
from raccoon.services.storage_limits import StorageLimitReached, check_storage_growth
from raccoon.services.workshop_commit_service import WorkshopCommitService

CREATE = "preview_snapshot_create"
DELETE = "preview_snapshot_delete"
_ROLE = "snapshot"
_SHARED = "collaborative_snapshot"


def revision(context, binding, row):
    """An opaque commitment to this exact saved order and lifetime, including duplicate occurrences."""
    facts = fingerprint([
        targets.binding_bytes(context, binding, _ROLE).hex(), row.id, row.workspace_id, row.playlist_id,
        row.playlist_name, row.track_uris_json, row.track_count, row.snapshot_type, row.trigger_description,
        utc_text(row.created_at), row.job_execution_id,
    ])
    return hmac.digest(signed_digest.key("raccoon.owner.snapshot.v1"), facts.encode(), "sha256").hex()


def _view(context, binding, row, ref=None, *, owned=True):
    version = revision(context, binding, row)
    role = _ROLE if owned else _SHARED
    return SnapshotView(
        snapshot_ref=ref or targets.seal_reference(context, binding, f"{row.id}{version}", role=role),
        revision=version, created_at=utc_text(row.created_at), snapshot_type=SnapshotType(row.snapshot_type),
        track_count=row.track_count, linked_to_run=row.job_execution_id is not None,
    )


def resolve_snapshot(context, binding, snapshot_ref):
    """Never resolve a recycled ID, a different grant's reference or a playlist reference."""
    try:
        value = targets.open_reference(context, binding, snapshot_ref, role=_ROLE)
        owned = True
    except ToolError:
        value = targets.open_reference(context, binding, snapshot_ref, role=_SHARED)
        owned = False
    try:
        row = PlaylistSnapshotService.get_snapshot(int(value[:-64]), context.workspace_id)
    except (PlaylistSnapshotNotFoundError, ValueError):
        raise ToolError("not_found") from None
    version = revision(context, binding, row)
    if not hmac.compare_digest(version, value[-64:]):
        raise ToolError("not_found")
    return row, version, owned


def _locked_binding(context):
    agent_grants.lock_current_grant(db.session, context)
    return targets.current_binding(context)[2]


def list_snapshots(context, arguments):
    request = parse(SnapshotList, arguments)
    binding = _locked_binding(context)
    playlist_id, owned = library._local_target(context, binding, request.playlist_ref)
    timeline = PlaylistSnapshotService.timeline(context.workspace_id, playlist_id)
    # If a concurrent save rotated a row out, require a new walk instead of skipping a snapshot.
    identities = [(key, utc_text(created)) for key, created in timeline.with_entities(
        PlaylistSnapshot.id, PlaylistSnapshot.created_at,
    )]
    scope = targets.binding_bytes(context, binding, "snapshot_page").hex()
    key = fingerprint([scope, playlist_id, identities]).encode()
    start, total = _page_bounds(request, key, len(identities))
    rows = timeline.offset(start).limit(request.limit).all()
    end = start + len(rows)
    return SnapshotPage(items=[_view(context, binding, row, owned=owned) for row in rows],
                        next_cursor=_next_cursor(key, end, total) if end < total else None).model_dump(mode="json")


def get_snapshot(context, arguments):
    request = parse(SnapshotGet, arguments)
    binding = _locked_binding(context)
    row, _, _ = resolve_snapshot(context, binding, request.snapshot_ref)
    return _view(context, binding, row, request.snapshot_ref).model_dump(mode="json")


def _check_storage(context, playlist_id, *, deleting=None, lock=False):
    reason = OperationRepository().snapshot_blocked_reason(
        db.session, context.workspace_id, playlist_id, deleting=deleting, lock=lock,
    )
    if reason:
        raise ToolError(reason, retryable=reason == "playlist_busy")


def _retention(workspace_id, playlist_id):
    """Predict exactly the rotation when the new save takes one slot, including lowered limits."""
    limit = PlaylistSnapshotService._get_max_snapshots(workspace_id, session=db.session)
    rows = PlaylistSnapshotService.timeline(workspace_id, playlist_id).all()
    try:
        check_storage_growth(db.session, PlaylistSnapshot, workspace_id, {playlist_id},
                             row_growth=min(1, limit - len(rows)))
    except StorageLimitReached:
        raise ToolError("setup_prerequisites", web_path="/settings") from None
    return limit, rows[limit - 1:]


def _creation(context, playlist_id, workspace, owner, binding, *, owned, options=None, prior_receipt=None):
    """Bind the live version, optional exact Workshop revision and quota to one encrypted decision."""
    options = options or {}
    draft_ref = options.get("draft_ref")
    expected = options.get("expected_revision")
    state = None
    if expected:
        _, target, state = drafts.current(context, options["playlist_ref"], write=True)
        if target != playlist_id:
            raise ToolError("review_changed")
        observed = state.observed
    else:
        def read(api):
            if not owned:
                library.require_collaboration(api, owner, playlist_id)
            return WorkshopCommitService(api).read_complete(playlist_id, owner, require_owner=owned)

        observed = targets.guarded_read(context, workspace, binding, read, write=True)
    if prior_receipt is not None and (receipt := prior_receipt()) is not None:
        return None, None, receipt
    order = list(observed.track_uris)
    if draft_ref:
        row, draft = drafts.load(context, draft_ref, expected, lock=prior_receipt is not None, binding=binding)
        if draft["playlist"] != playlist_id or draft["baseline"] != state.revision:
            raise ToolError("review_changed")
        order = [item["uri"] for item in draft["rows"]]
    elif expected and expected != state.revision:
        raise ToolError("review_changed")
    try:
        body = ManualSnapshotRequest(playlist_name=observed.name, track_uris=order,
                                     trigger_description=options.get("description"))
    except ValidationError:
        raise ToolError("unsupported_order") from None
    provider_version = observed.snapshot_id
    _check_storage(context, playlist_id, lock=prior_receipt is not None)
    limit, expiring = _retention(context.workspace_id, playlist_id)
    scope = targets.binding_bytes(context, binding, "snapshot_create").hex()
    digest = fingerprint([scope, playlist_id, provider_version,
                          body.model_dump(), limit, [revision(context, binding, item) for item in expiring]])
    summary = {
        "action": "snapshot.create", "source": "workshop_draft" if draft_ref else "current_playlist",
        "track_count": len(body.track_uris),
        "retention_limit": limit, "deleted_count": len(expiring), "changes_spotify": False,
        "oldest_deleted_at": utc_text(expiring[-1].created_at) if expiring else None,
        "newest_deleted_at": utc_text(expiring[0].created_at) if expiring else None,
        "linked_deleted_count": sum(row.job_execution_id is not None for row in expiring),
    }
    plan = {"tool": CREATE, "playlist_id": playlist_id, "digest": digest}
    if not owned:
        plan["collaborative"] = True
    if options:
        plan["options"] = options
    if expected:
        summary["expected_revision"] = expected
    if draft_ref:
        summary.update(draft_ref=draft_ref, expires_at=utc_text(row.expires_at),
                       consequence="Save this draft order only. No playlist, pin or pending item will change.")
    if body.trigger_description is not None:
        summary["description_length"] = len(body.trigger_description)
    return body, plan, summary


def prepare(context, tool, args):
    if tool == CREATE:
        request = parse(SnapshotCreate, args)
        workspace, owner, binding = targets.current_binding(context)
        playlist_id, owned = library._local_target(context, binding, request.playlist_ref)
        options = request.model_dump(exclude_unset=True) if len(request.model_fields_set) > 1 else None
        _, plan, summary = _creation(context, playlist_id, workspace, owner, binding, owned=owned, options=options)
        return plan, {**summary, "playlist_ref": request.playlist_ref}
    if tool != DELETE:
        raise ToolError("invalid_input")
    request = parse(SnapshotDelete, args)
    agent_grants.require_write(db.session, context)
    binding = targets.current_binding(context)[2]
    row, version, _ = resolve_snapshot(context, binding, request.snapshot_ref)
    if version != request.expected_revision:
        raise ToolError("review_changed")
    _check_storage(context, row.playlist_id, deleting=row.id)
    plan = {"tool": DELETE, "id": row.id, "revision": version}
    return plan, {
        "action": "snapshot.delete", "permanent": True, "changes_spotify": False,
        **_view(context, binding, row, request.snapshot_ref).model_dump(mode="json"),
    }


def apply(context, plan, *, prior_receipt=None):
    """Stage exactly the confirmed local change. The caller commits the receipt in the same transaction."""
    if plan["tool"] == CREATE:
        workspace, owner, binding = targets.current_binding(context)
        owned = not plan.get("collaborative")
        body, fresh, summary = _creation(context, plan["playlist_id"], workspace, owner, binding, owned=owned,
                                         options=plan.get("options"), prior_receipt=prior_receipt)
        if fresh is None:
            return summary
        if fresh != plan:
            raise ToolError("review_changed")
        row = PlaylistSnapshotService.create_snapshot(
            context.workspace_id, plan["playlist_id"], body.playlist_name, body.track_uris, SnapshotType.MANUAL,
            trigger_description=body.trigger_description, session=db.session, commit=False,
        )
        return {**summary, "status": "applied", **_view(context, binding, row, owned=owned).model_dump(mode="json")}
    if plan["tool"] != DELETE:
        raise ToolError("review_changed")
    agent_grants.require_write(db.session, context)
    if prior_receipt is not None and (receipt := prior_receipt()) is not None:
        return receipt
    try:
        row = PlaylistSnapshotService.get_snapshot(plan["id"], context.workspace_id)
        if revision(context, targets.current_binding(context)[2], row) != plan["revision"]:
            raise ToolError("review_changed")
        _check_storage(context, row.playlist_id, deleting=row.id, lock=True)
        PlaylistSnapshotService.delete_snapshot(row.id, context.workspace_id, commit=False)
    except PlaylistSnapshotNotFoundError:
        raise ToolError("review_changed") from None
    return {"status": "applied", "action": "snapshot.delete", "revision": plan["revision"],
            "changes_spotify": False, "deleted_count": 1}
