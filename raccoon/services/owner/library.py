"""Read the current Library in its saved order without sharing provider content or history."""

import hmac

from pydantic import ValidationError

from raccoon.models.db import db
from raccoon.schemas.owner.library import (
    LibraryItem,
    LibraryList,
    LibraryMove,
    LibraryPage,
    LibraryPatch,
    LibraryReset,
    PlaylistDetail,
    PlaylistGet,
    PlaylistInspect,
    PlaylistInspection,
    PlaylistList,
    PlaylistSetup,
    Preferences,
)
from raccoon.schemas.owner.routines import RunStatus
from raccoon.schemas.playlist_preference_requests import SaveOrderRequest
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.schemas.requests import TRACK_URI_RE
from raccoon.services import agent_grants, agent_read, signed_digest
from raccoon.services import agent_playlist_match as match
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.live_action_context_service import INSPECTION_KINDS, inspection_payload
from raccoon.services.live_metadata_service import LiveMetadataService
from raccoon.services.live_playlist_service import LivePlaylistService
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.live_review_scope import fresh_reads
from raccoon.services.owner import history_access
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.playlist_preference_service import PlaylistPreferenceService
from raccoon.services.playlist_service import PlaylistService
from raccoon.spotify.api import playlist_item_count

UPDATE = "preview_library_update"
MOVE = "preview_library_move"
RESET = "preview_library_reset"

_COLLABORATION = "library_collaborator"
_SECTIONS = ("favorites", "playlists", "hidden")


def _facts(row, owner):
    """Validate provider identity before projecting even counts and flags."""
    if not isinstance(row, dict) or not is_playlist_id(row.get("id")):
        raise agent_read.ToolError("unavailable", retryable=True)
    owner_id = (row.get("owner") or {}).get("id")
    if not isinstance(owner_id, str) or not owner_id:
        raise agent_read.ToolError("unavailable", retryable=True)
    count = playlist_item_count(row, default=None)
    description = row.get("description")
    return {
        "id": row["id"], "owned": owner_id == owner, "collaborative": row.get("collaborative") is True,
        "public": row["public"] if type(row.get("public")) is bool else None,
        "track_count": count if type(count) is int and count >= 0 else None,
        "has_description": bool(description.strip()) if isinstance(description, str) else None,
    }


def _inventory(api, owner, name=None, *, refresh=False):
    """Ordinary reads use the complete matcher. An explicit refresh also updates the web cache."""
    playlists = (PlaylistService(api).get_user_playlists(skip_cache=True)
                 if refresh else api.get_current_user_playlists())
    if not isinstance(playlists, list):
        raise agent_read.ToolError("unavailable", retryable=True)
    found = {}
    for raw in playlists:
        row = _facts(raw, owner)
        if not (row["owned"] or row["collaborative"]):
            continue
        if name is not None:
            if not isinstance(raw.get("name"), str):
                raise agent_read.ToolError("unavailable", retryable=True)
            if match._fold(raw["name"]) != name:
                continue
        if found.setdefault(row["id"], row) != row:
            raise agent_read.ToolError("unavailable", retryable=True)
    return found


def _preferences(pref):
    pinned = bool(pref and pref.is_pinned)
    hidden = bool(pref and pref.is_hidden)
    section = "hidden" if hidden else "favorites" if pinned else "playlists"
    return Preferences(pinned=pinned, hidden=hidden, section=section)


def _item(ref, row, pref):
    return LibraryItem(
        playlist_ref=ref, preferences=_preferences(pref),
        blocked_reason=None if row["owned"] else "owner_required",
        **{key: value for key, value in row.items() if key != "id"},
    )


def _current_preferences(workspace_id, binding):
    """Version the saved preferences and connection without publishing a provider identifier."""
    with fresh_reads():
        prefs = PlaylistPreferenceService.get_workspace_preferences(workspace_id)
    digest = fingerprint({
        "workspace": workspace_id, "connection": [str(value) for value in binding],
        "rows": [(key, row.id, row.sort_order, row.is_pinned, row.is_hidden, row.updated_at.isoformat())
                 for key, row in sorted(prefs.items())],
    })
    revision = hmac.digest(signed_digest.key("raccoon.owner.library.v1"), digest.encode(), "sha256").hex()
    return prefs, revision


def list_library(context, arguments):
    return _list(context, parse(LibraryList, arguments), "library_page")


def list_playlists(context, arguments):
    request = parse(PlaylistList, arguments)
    filters = request.model_dump(exclude={"access"}, exclude_none=True)
    if request.access == "owned":
        filters["owned"] = True
    return _list(context, LibraryList(**filters), "playlist_picker")


def _list(context, query, purpose):
    try:
        name = match._normalize(query.name) if query.name is not None else None
    except match.MatchError:
        raise agent_read.ToolError("invalid_input") from None
    step = agent_read.setup_status(context)["step"]
    if step != "ready":
        return LibraryPage(connection_state=step, items=None, next_cursor=None, revision=None).model_dump(mode="json")
    workspace, owner, binding = targets.current_binding(context)
    inventory = targets.guarded_read(
        context, workspace, binding, lambda api: _inventory(api, owner, name, refresh=query.refresh),
    )
    prefs, revision = _current_preferences(workspace.id, binding)
    sections = PlaylistPreferenceService.apply_preferences(inventory.values(), prefs)
    rows = [
        row for section, playlists in zip(_SECTIONS, sections, strict=True)
        if query.section in ("all", section) or (query.section == "visible" and section != "hidden")
        for row in playlists if query.owned is None or query.owned == row["owned"]
    ]
    # Couple the cursor to the grant, connection, filters and ordered identity set. A reordered or
    # resized library requires a fresh walk instead of silently skipping or repeating a playlist.
    key = fingerprint({
        "binding": targets.binding_bytes(context, binding, purpose).hex(),
        "filters": query.model_dump(exclude={"cursor", "limit"}),
        "rows": [(row["id"], row["owned"], _preferences(prefs.get(row["id"])).model_dump()) for row in rows],
    }).encode()
    start, total = _page_bounds(query, key, len(rows))
    items = []
    remaining = agent_read.MAX_RESPONSE_BYTES - 512  # MCP envelope, pagination fields and cursor
    for row in rows[start:start + query.limit]:
        role = "playlist" if row["owned"] else _COLLABORATION
        ref = targets.seal_reference(context, binding, row["id"], role=role)
        item = _item(ref, row, prefs.get(row["id"]))
        remaining -= len(item.model_dump_json()) + 1
        if remaining < 0:
            break
        items.append(item)
    end = start + len(items)
    cursor = _next_cursor(key, end, total) if end < total else None
    page = LibraryPage(connection_state=step, items=items, next_cursor=cursor, revision=revision)
    return page.model_dump(mode="json")


def _owned_metadata(api, owner, playlist_id):
    row = _facts(api.get_playlist(playlist_id, skip_cache=True), owner)
    if row["id"] != playlist_id or not row["owned"]:
        raise agent_read.ToolError("not_found")
    return row


def require_collaboration(api, owner, playlist_id):
    """A collaborative flag alone is insufficient. Require current Library membership too."""
    row = _inventory(api, owner).get(playlist_id)
    if not row or row["owned"] or not row["collaborative"]:
        raise agent_read.ToolError("not_found")


def _local_target(context, binding, ref):
    """Local Library preferences apply to editable rows, with owner-only setup kept separate."""
    try:
        return targets.open_reference(context, binding, ref), True
    except agent_read.ToolError:
        return targets.open_reference(context, binding, ref, role=_COLLABORATION), False


def get_playlist(context, arguments):
    query = parse(PlaylistGet, arguments)
    workspace, owner, binding = targets.current_binding(context)
    playlist_id, owned = _local_target(context, binding, query.playlist_ref)
    if not owned:
        if query.pin_position is not None:
            raise agent_read.ToolError("scope_denied")
        inventory = targets.guarded_read(context, workspace, binding, lambda api: _inventory(api, owner))
        row = inventory.get(playlist_id)
        if row is None or row["owned"]:
            raise agent_read.ToolError("not_found")
        setup = None
    else:
        current, row = targets.inspect_setup(
            context, query.playlist_ref, query.pin_position, metadata_reader=_owned_metadata,
        )
        setup = PlaylistSetup(**{k: current[k] for k in PlaylistSetup.model_fields})
    prefs, revision = _current_preferences(workspace.id, binding)
    item = _item(query.playlist_ref, row, prefs.get(row["id"]))
    return PlaylistDetail(**item.model_dump(), setup=setup, revision=revision).model_dump(mode="json")


def _retained(context, playlist_id, run_ref):
    """Read the same retained result as Library. Never inspect a private command or an unrelated operation."""
    if run_ref is None:
        return None, "tracks", None
    operation, status = agent_read.owned_run_detail(history_access.snapshot(context), run_ref, expanded=True)
    if playlist_id not in operation["targets"]:
        raise agent_read.ToolError("not_found")
    run = RunStatus(**status, web_url=agent_read.web_url(agent_read.run_path(run_ref)))
    result = operation.get("result")
    if operation["kind"] == "workshop_commit":
        # Direct delegated orders use Workshop's single-target receipt. A fresh
        # observation cannot substitute for a missing or inconsistent saved order.
        saved = result.get("saved_track_uris") if isinstance(result, dict) else None
        if (run.effect == "target_verified" and operation["targets"] == [playlist_id]
                and isinstance(saved, list) and saved == result.get("current_track_uris")
                and all(isinstance(uri, str) and TRACK_URI_RE.fullmatch(uri) for uri in saved)):
            return run, "tracks", saved
        return run, "tracks", None
    detail = result.get("operation") if isinstance(result, dict) else None
    resources = detail.get("resources") if isinstance(detail, dict) else None
    visibility = operation["kind"] == "visibility"
    if isinstance(resources, list):
        for row in reversed(resources):
            if not isinstance(row, dict) or row.get("resource") != playlist_id:
                continue
            if visibility:
                metadata = row.get("desired_metadata")
                if isinstance(metadata, dict) and type(metadata.get("public")) is bool:
                    return run, "privacy", metadata["public"]
            else:
                desired = row.get("desired_track_uris")
                if isinstance(desired, list) and all(isinstance(uri, str) for uri in desired):
                    return run, "tracks", desired
    return run, "privacy" if visibility else "tracks", None


def inspect_playlist(context, arguments):
    """Compare a fresh observation against retained intent. Never promote that observation to a receipt."""
    request = parse(PlaylistInspect, arguments)
    workspace, owner, binding = targets.current_binding(context)
    playlist_id = targets.open_reference(context, binding, request.playlist_ref)
    run, kind, desired = _retained(context, playlist_id, request.run_ref)

    def read(api):
        _owned_metadata(api, owner, playlist_id)
        if kind == "privacy":
            result = LiveMetadataService(api).inspect_visibility(playlist_id, workspace, desired_public=desired)
        else:
            result = LivePlaylistService(api).inspect_tracks(playlist_id, workspace, desired_track_uris=desired)
        return inspection_payload(result, INSPECTION_KINDS[kind])[0]

    payload = targets.guarded_read(context, workspace, binding, read)
    detail = payload.get("operation") or {}
    rows = detail.get("resources") or []
    row = rows[0] if len(rows) == 1 and isinstance(rows[0], dict) else {}
    if row.get("resource") != playlist_id or detail.get("kind") != INSPECTION_KINDS[kind]:
        row = {}
    state = row.get("current_metadata")
    public = state.get("public") if isinstance(state, dict) and type(state.get("public")) is bool else None
    order = row.get("current_track_uris")
    count = len(order) if isinstance(order, list) and all(isinstance(uri, str) for uri in order) else None
    actual = public if kind == "privacy" else order if count is not None else None
    comparison = "observation_unavailable"
    if actual is not None:
        if desired is None:
            comparison = "intent_unavailable"
        elif (payload.get("success") is True and detail.get("aggregate_status") == "complete"
              and row.get("status") == "not_required" and actual == desired
              and (kind != "privacy" or payload.get("public") is desired)):
            comparison = "match"
        elif actual != desired and detail.get("error_code") in {"intent_not_observed", "verification_failed"}:
            comparison = "mismatch"
    return PlaylistInspection(
        playlist_ref=request.playlist_ref, inspection_only=True, kind="visibility" if kind == "privacy" else "tracks",
        comparison=comparison, track_count=count, public=public, run=run,
    ).model_dump(mode="json")


def _move(inventory, prefs, playlist_id, position):
    favorites, regular, hidden = PlaylistPreferenceService.apply_preferences(inventory.values(), prefs)
    if any(row["id"] == playlist_id for row in hidden):
        raise agent_read.ToolError("invalid_input")
    section = _preferences(prefs.get(playlist_id)).section
    rows = favorites if section == "favorites" else regular
    before = next(index for index, row in enumerate(rows) if row["id"] == playlist_id)
    after = min(position, len(rows)) - 1  # The web move control clamps past the last position.
    rows.insert(after, rows.pop(before))
    try:
        order = SaveOrderRequest(playlist_ids=[row["id"] for row in favorites + regular])
    except ValidationError:
        raise agent_read.ToolError("unsupported_change") from None
    return order.playlist_ids, {"section": section, "position": before + 1}, (
        {"position": after + 1} if before != after else {}
    )


def _review(context, tool, args, *, prior_receipt=None):
    """Obtain provider membership before the account and workspace transaction locks."""
    model = {UPDATE: LibraryPatch, MOVE: LibraryMove, RESET: LibraryReset}.get(tool)
    if model is None:
        raise agent_read.ToolError("invalid_input")
    request = parse(model, args)
    workspace, owner, binding = targets.current_binding(context)
    playlist_id = None
    if tool == RESET:
        agent_grants.require_write(db.session, context)
        targets.require_current_binding(context, workspace, binding, write=True)
    else:
        playlist_id, owned = _local_target(context, binding, request.playlist_ref)
        inventory = targets.guarded_read(context, workspace, binding, lambda api: _inventory(api, owner), write=True)
    if prior_receipt is not None and (receipt := prior_receipt()) is not None:
        return None, receipt
    prefs, revision = _current_preferences(workspace.id, binding)
    if request.expected_revision != revision:
        raise agent_read.ToolError("review_changed")
    order = None
    if tool == RESET:
        action = "library.reset"
        before = {"saved_preferences": len(prefs)}
        changes = {"reset_favorites_hidden_and_order": True} if prefs else {}
    elif playlist_id not in inventory or inventory[playlist_id]["owned"] != owned:
        raise agent_read.ToolError("not_found")
    elif tool == MOVE:
        action = "library.move"
        order, before, changes = _move(inventory, prefs, playlist_id, request.position)
    else:
        action = "library.update"
        before = _preferences(prefs.get(playlist_id)).model_dump()
        changes = {key: value for key, value in request.model_dump(include={"pinned", "hidden"}, exclude_unset=True)
                   .items() if before[key] != value}
    public = {"action": action, "revision": revision, "before": before, "changes": changes,
              "spotify_write_now": False}
    if playlist_id is not None:
        public["playlist_ref"] = request.playlist_ref
    if not changes:
        return None, {**public, "status": "no_changes"}
    private = {"tool": tool, "args": args, "target": playlist_id, "order": order, "changes": changes}
    return private, public


def prepare(context, tool, args):
    return _review(context, tool, args)


def apply(context, plan, *, prior_receipt):
    """Rebuild the exact local update before staging it with the same receipt transaction."""
    try:
        current, review = _review(context, plan["tool"], plan["args"], prior_receipt=prior_receipt)
    except agent_read.ToolError as error:
        if error.code in ("invalid_input", "not_found", "unsupported_change"):
            raise agent_read.ToolError("review_changed") from None
        raise
    if current is None and review.get("status") != "no_changes":
        return review
    if current != plan:
        raise agent_read.ToolError("review_changed")
    wid = context.workspace_id
    if plan["tool"] == RESET:
        PlaylistPreferenceService.reset_preferences(wid, commit=False)
    elif plan["tool"] == MOVE:
        PlaylistPreferenceService.save_order(wid, plan["order"], commit=False)
    else:
        # Toggle only the values that differ from the desired state in the locked revision.
        if "pinned" in plan["changes"]:
            PlaylistPreferenceService.toggle_pinned(wid, plan["target"], commit=False)
        if "hidden" in plan["changes"]:
            PlaylistPreferenceService.toggle_hidden(wid, plan["target"], commit=False)
    _, _, binding = targets.current_binding(context)
    _, revision = _current_preferences(wid, binding)
    return {"status": "applied", "action": review["action"], "changes": plan["changes"], "revision": revision}
