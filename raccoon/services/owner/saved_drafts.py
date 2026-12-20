"""Named drafts share the browser's session inventory. Persist decision and session together."""

import json
from collections import Counter

from sqlalchemy import select

from raccoon.models.db import WorkshopSession, db
from raccoon.schemas.owner import drafts as schema
from raccoon.schemas.requests import TRACK_URI_RE
from raccoon.services import agent_grants
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, make_ref, parse_ref, utc_text
from raccoon.services.owner import drafts, selections
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.storage_limits import StorageLimitReached
from raccoon.services.workshop_draft_identity import matches_map, valid_map
from raccoon.services.workshop_session_service import (
    MAX_SESSIONS_PER_PLAYLIST,
    WorkshopSessionError,
    WorkshopSessionService,
)
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked

SAVE = "preview_saved_draft"
EDIT = "preview_saved_draft_edit"
DELETE = "preview_saved_draft_delete"


def _summary(context, binding, row):
    return schema.Session(
        session_ref=make_ref("workshop.session", context.workspace_id, row.id),
        revision=selections._revision(context, binding, "session", row.id, row.playlist_id, row.session_name,
                                      row.track_uris_json, row.version, row.occurrence_map, utc_text(row.created_at)),
        track_count=len(_tracks(row)), updated_at=utc_text(row.updated_at),
    )


def _resolve(context, binding, ref, *, lock=False):
    key = parse_ref("workshop.session", context.workspace_id, ref)
    query = select(WorkshopSession).filter_by(id=key, workspace_id=context.workspace_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.session.scalar(query)
    if row is None:
        raise ToolError("not_found")
    return row, _summary(context, binding, row)


def _tracks(row):
    try:
        uris = json.loads(row.track_uris_json)
    except (ValueError, TypeError):
        raise ToolError("unsupported_order") from None
    if (not isinstance(uris, list) or len(uris) > MAX_PLAYLIST_TRACKS
            or any(not isinstance(uri, str) or not TRACK_URI_RE.fullmatch(uri) for uri in uris)):
        raise ToolError("unsupported_order")
    return uris


def list_saved_drafts(context, arguments):
    request = parse(schema.SessionList, arguments)
    agent_grants.lock_current_grant(db.session, context)
    binding = targets.current_binding(context)[2]
    playlist, _ = selections.workshop_target(context, binding, request.playlist_ref)
    rows = WorkshopSessionService.list_sessions(context.workspace_id, playlist)
    return schema.SessionPage(items=[_summary(context, binding, row) for row in rows],
                              quota=MAX_SESSIONS_PER_PLAYLIST).model_dump(mode="json")


def get_saved_draft(context, arguments):
    request = parse(schema.SessionGet, arguments)
    workspace, owner, binding = targets.current_binding(context)
    row, reviewed = _resolve(context, binding, request.session_ref)
    playlist = row.playlist_id
    from raccoon.services.owner.library import _COLLABORATION

    def role(api):
        metadata = api.get_playlist_summary(playlist, include_revision=True)
        if (metadata.get("owner") or {}).get("id") == owner:
            return "playlist"
        if metadata.get("collaborative") is True:
            return _COLLABORATION
        raise ToolError("not_found")

    # Dispatch takes its own workspace lock. Hold ours only after Spotify has
    # answered, then prove the exact session is still the one we inspected.
    access = targets.guarded_read(context, workspace, binding, role)
    row, summary = _resolve(context, binding, request.session_ref, lock=True)
    if summary.revision != reviewed.revision or row.playlist_id != playlist:
        raise ToolError("review_changed")
    uris = _tracks(row)
    key = summary.revision.encode()
    start, total = _page_bounds(request, key, len(uris))
    end = min(total, start + request.limit)
    return schema.SessionDetail(
        **summary.model_dump(), playlist_ref=targets.seal_reference(context, binding, row.playlist_id, role=access),
        removed_identity=not valid_map(row.occurrence_map, uris),
        items=drafts.items([drafts._row("saved", i, uri) for i, uri in enumerate(uris, 1)], start, end),
        next_cursor=_next_cursor(key, end, total) if end < total else None,
    ).model_dump(mode="json")


def restore_rows(context, edit, playlist, observed):
    binding = targets.current_binding(context)[2]
    row, summary = _resolve(context, binding, edit.session_ref)
    if row.playlist_id != playlist or summary.revision != edit.expected_revision:
        raise ToolError("review_changed")
    desired = _tracks(row)
    if row.occurrence_map is not None:
        if not matches_map(row.occurrence_map, playlist, observed, desired):
            raise ToolError("review_changed")
        additions = row.occurrence_map.get("additions", {})
        restored = []
        for i, (uri, source) in enumerate(zip(desired, row.occurrence_map["sources"], strict=True)):
            if source is not None:
                restored.append(drafts._row("live", source + 1, uri))
                continue
            saved = drafts._row("saved", i + 1, uri)
            label = additions.get(str(i), {})
            if label.get("primary_exact") is True:
                saved["artist_group"] = selections.artist_group(label["artists"])
            restored.append(saved)
        return restored
    # Historical sessions contain URIs, no proof of which identical copy was meant.
    current, wanted = Counter(observed.track_uris), Counter(desired)
    if any(current[uri] > 1 or wanted[uri] > 1 for uri in current.keys() & wanted.keys()):
        raise ToolError("ambiguous_copy")
    positions = {uri: i for i, uri in enumerate(observed.track_uris, 1)}
    return [drafts._row("live", positions[uri], uri) if uri in positions else drafts._row("saved", i, uri)
            for i, uri in enumerate(desired, 1)]


def _plan(context, tool, args, *, lock=False):
    request = parse({SAVE: schema.Save, EDIT: schema.Edit, DELETE: schema.Delete}[tool], args)
    binding = targets.current_binding(context)[2]
    session = None
    if tool != SAVE:
        session, prior = _resolve(context, binding, request.session_ref, lock=lock)
        if prior.revision != request.expected_revision:
            raise ToolError("review_changed")
    draft = None
    if getattr(request, "draft_ref", None):
        expected = request.expected_revision if tool == SAVE else request.draft_revision
        draft, body = drafts.load(context, request.draft_ref, expected, lock=lock, binding=binding)
        if session is not None and session.playlist_id != body["playlist"]:
            raise ToolError("invalid_input")
        if drafts.staged_sources(body):
            raise ToolError("unsupported_change")
        uris = [item["uri"] for item in body["rows"]]
        playlist = body["playlist"]
        mapping = body.get("occurrence_map")
        if not valid_map(mapping, uris):
            raise ToolError("review_changed")
    else:
        mapping = session.occurrence_map
        playlist, uris = session.playlist_id, _tracks(session)
    if (tool == SAVE
            and len(WorkshopSessionService.list_sessions(context.workspace_id, playlist)) >= MAX_SESSIONS_PER_PLAYLIST):
        raise ToolError("setup_prerequisites")
    summary = {
        "action": {SAVE: "session.save", EDIT: "session.edit", DELETE: "session.delete"}[tool],
        "changes_spotify": False, "track_count": len(uris), "sets_name": bool(getattr(request, "name", None)),
        "permanent": tool == DELETE, "revision": request.expected_revision,
        "duplicate_count": len(uris) - len(set(uris)), "saves_copy_identity": tool != DELETE and mapping is not None,
    }
    if session:
        summary["session_ref"] = request.session_ref
    if draft:
        summary.update(draft_ref=request.draft_ref, draft_revision=body["revision"],
                       expires_at=utc_text(draft.expires_at))
    return request, session, playlist, uris, mapping, summary


def prepare(context, tool, args):
    agent_grants.require_write(db.session, context)
    request, _, _, _, _, public = _plan(context, tool, args)
    return {"tool": tool, "arguments": request.model_dump(exclude_unset=True)}, public


def apply(context, plan, *, prior_receipt):
    agent_grants.require_write(db.session, context)
    if receipt := prior_receipt():
        return receipt
    tool = plan["tool"]
    request, row, playlist, uris, mapping, summary = _plan(context, tool, plan["arguments"], lock=True)
    workspace = context.workspace_id
    try:
        if tool == SAVE:
            row = WorkshopSessionService.save_session(workspace, playlist, request.name, uris,
                                                       occurrence_map=mapping, record_activity=True, commit=False)
        elif tool == EDIT:
            row = WorkshopSessionService.update_session(
                row.id, workspace, uris, request.name, occurrence_map=mapping,
                expected_revision=row.version, commit=False,
            )
        else:
            WorkshopSessionService.delete_session(row.id, workspace, record_activity=True, commit=False)
    except (WorkshopSessionError, StorageLimitReached, SpotifyDispatchBlocked):
        raise ToolError("review_changed") from None
    result = {"status": "applied", "action": summary["action"], "session_ref": make_ref(
        "workshop.session", workspace, row.id,
    )}
    if tool != DELETE:
        result.update(_summary(context, targets.current_binding(context)[2], row).model_dump(mode="json"))
    return result
