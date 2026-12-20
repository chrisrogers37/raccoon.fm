"""Connection-local Workshop staging. Keep source identity on the server until discard or expiry."""

import hashlib
import json
import secrets
from collections import Counter
from datetime import timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import func, select

from raccoon.models.agent_preview import AgentPreview
from raccoon.models.db import db
from raccoon.schemas.owner import drafts as schema
from raccoon.schemas.owner.direct import ShufflePreview
from raccoon.schemas.owner.inbox import InboxGet
from raccoon.services import agent_grants, signed_digest
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, make_ref, utc_text
from raccoon.services.owner import inbox, selections
from raccoon.services.owner.library import _COLLABORATION
from raccoon.services.owner.pins import PinState
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.shuffle_service import ShuffleError, ShuffleService
from raccoon.services.workshop_draft_identity import occurrence_map
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS

_KIND = "workshop_draft"
_TTL = timedelta(seconds=targets.TTL_SECONDS - 2)
_MAX_DRAFTS = 10


def _digest(ref):
    # This key space is disjoint from confirmation references, including for a write-enabled grant.
    return hashlib.sha256(f"{_KIND}:{ref}".encode()).hexdigest()


def _cipher():
    return AESGCM(signed_digest.key("raccoon.workshop.draft.v1"))


def _aad(context, binding, row):
    return targets.binding_bytes(context, binding, f"{_KIND}:{row.digest}:{row.write_version}")


def load(context, ref, revision=None, *, lock=False, storage=None, binding=None):
    storage = storage or db.session
    if binding is None:
        binding = targets.current_binding(context)[2]
    query = select(AgentPreview).filter_by(digest=_digest(ref), grant_id=context.grant_id, tool=_KIND,
                                           generation=context.generation, write_version=context.write_version)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = storage.scalar(query)
    if row is None or row.plan is None:
        raise ToolError("not_found")
    if row.expires_at <= agent_grants.utcnow():
        raise ToolError("review_expired")
    try:
        body = json.loads(_cipher().decrypt(row.plan[:12], row.plan[12:], _aad(context, binding, row)))
    except (InvalidTag, ValueError):
        raise ToolError("not_found") from None
    if revision is not None and body["revision"] != revision:
        raise ToolError("review_changed")
    return row, body


def _store(context, binding, body, request, observed):
    grant = agent_grants.lock_current_grant(db.session, context)
    if grant.write_version != context.write_version:
        raise ToolError("review_changed")
    now = agent_grants.utcnow()
    ref = request.draft_ref
    if ref:
        row, _ = load(context, ref, request.expected_revision, lock=True, binding=binding)
    else:
        count = db.session.scalar(select(func.count()).select_from(AgentPreview).where(
            AgentPreview.grant_id == grant.id, AgentPreview.tool == _KIND, AgentPreview.expires_at > now,
        ))
        if count >= _MAX_DRAFTS:
            raise ToolError("rate_limited", retryable=True)
        ref = secrets.token_urlsafe(24)
        row = AgentPreview(digest=_digest(ref), grant_id=grant.id, tool=_KIND, generation=context.generation,
                           write_version=context.write_version, expires_at=min(now + _TTL, grant.expires_at))
        db.session.add(row)
        # Bracket the full draft lifetime even when its original picker link was close to expiry.
        body["playlist_ref"] = targets.seal_reference(context, binding, body["playlist"], role=body["role"])
    body["occurrence_map"] = occurrence_map(
        body["playlist"], observed, [item["uri"] for item in body["rows"]],
        [item["position"] - 1 if item["source"] == "live" else None for item in body["rows"]],
    )
    body["revision"] = secrets.token_hex(32)
    nonce = secrets.token_bytes(12)
    row.plan = nonce + _cipher().encrypt(nonce, json.dumps(body, separators=(",", ":")).encode(),
                                         _aad(context, binding, row))
    return _page(row, body, schema.DraftGet(draft_ref=ref))


def items(rows, start, end, pins=()):
    seen, result = {}, []
    for pos, item in enumerate(rows[:end], 1):
        first = seen.setdefault(item["uri"], pos)
        if pos > start:
            result.append(schema.DraftItem(position=pos, source=item["source"], source_position=item["position"],
                                           duplicate_of=first if first != pos else None, pinned=pos in pins))
    return result


def staged_sources(body):
    # Older drafts stored every source choice as an added row. A find already
    # present in the target still needs its own, separately reviewed cleanup.
    if "staged_sources" in body:
        return body["staged_sources"]
    return [r for r in body["rows"] if r["source"] in ("archive", "inbox")]


def _stage_missing(body, choices):
    staged = staged_sources(body)
    present = {r["uri"] for r in body["rows"]}
    for choice in choices:
        staged.append(choice)
        if choice["uri"] not in present:
            body["rows"].append(choice)
            present.add(choice["uri"])
    body["staged_sources"] = staged


def _removed_source(body, removed):
    """Mirror Workshop's manual removal and pendingAfterRemoval rules."""
    uri = removed["uri"]
    staged = staged_sources(body)
    if not staged:
        return
    remaining = [row for row in body["rows"] if row["uri"] == uri]
    related = [r for r in staged if r["uri"] == uri]
    inbox = any(r["source"] == "inbox" for r in related)
    if any(r["source"] == "archive" for r in related) and (remaining or inbox):
        raise ToolError("unsupported_change")
    additions = [r for r in [removed, *remaining] if r["source"] != "live"]
    if inbox and remaining and additions and sum(r["source"] == "inbox" for r in additions) != 1:
        raise ToolError("unsupported_change")
    # An Inbox addition owns its occurrence. Repeated finds that were staged
    # without adding another copy use membership as long as one copy remains.
    bound = {r["pending_id"] for r in [removed, *remaining] if r["source"] == "inbox"}
    overlap = any(r["source"] == "inbox" and r["uri"] == uri and r["pending_id"] not in bound for r in staged)
    body["staged_sources"] = [
        row for row in staged if row["uri"] != uri or (
            row["source"] == "inbox" and remaining and (overlap or row["pending_id"] != removed.get("pending_id"))
        )
    ]


def _page(row, body, request):
    key = body["revision"].encode()
    start, total = _page_bounds(request, key, len(body["rows"]))
    end = min(start + request.limit, total)
    counts = Counter(r["source"] for r in staged_sources(body))
    return schema.DraftPage(
        draft_ref=request.draft_ref, playlist_ref=body["playlist_ref"], revision=body["revision"],
        expires_at=utc_text(row.expires_at), track_count=total,
        items=items(body["rows"], start, end, body["pins"]),
        next_cursor=_next_cursor(key, end, total) if end < total else None,
        pending_count=counts["inbox"], archive_count=counts["archive"],
    ).model_dump(mode="json")


def get_draft(context, arguments):
    request = parse(schema.DraftGet, arguments)
    agent_grants.lock_current_grant(db.session, context)
    row, body = load(context, request.draft_ref)
    return _page(row, body, request)


def discard_draft(context, arguments):
    request = parse(schema.DraftChange, arguments)
    agent_grants.lock_current_grant(db.session, context)
    row, _ = load(context, request.draft_ref, request.expected_revision, lock=True)
    db.session.delete(row)
    return {"status": "discarded"}


def current(context, playlist_ref, *, write=False, guarded_api=None):
    workspace, owner, binding = targets.current_binding(context)
    playlist, owned = selections.workshop_target(context, binding, playlist_ref)

    def read(api):
        return selections.workshop_baseline(api, playlist, owner, owned)

    observed = (read(guarded_api) if guarded_api is not None
                else targets.guarded_read(context, workspace, binding, read, write=write))
    state = PinState(context, (workspace, owner, binding, playlist), observed)
    if state.unresolved:
        raise ToolError("pin_unresolved")
    return binding, playlist, state


def _row(source, position, uri, **extra):
    return {"source": source, "position": position, "uri": uri, **extra}


def _check(body):
    rows = body["rows"]
    if len(rows) > MAX_PLAYLIST_TRACKS:
        raise ToolError("invalid_input")
    for pos in body["pins"]:
        if pos > len(rows) or rows[pos - 1]["source"] != "live" or rows[pos - 1]["position"] != pos:
            raise ToolError("pin_unresolved")


def _from_page(page, positions, refs, source):
    if page["status"] != "ready":
        raise ToolError("unsupported_order")
    choices = {item["occurrence_ref"]: item["position"] for item in page["items"]}
    if not set(refs) <= choices.keys():
        raise ToolError("not_found")
    rows = []
    for ref in refs:
        position = choices[ref]
        pick = positions[position]
        rows.append(_row(source, position, pick.uri, ref=ref, album_group=pick.album_group,
                         artist_group=pick.artist_group,
                         added_at=pick.added_at if source == "external" else None))
    return rows


def _selected(context, edit, pages, api):
    # Frozen, normalized models include the full window, selector and defaults. The page
    # belongs only to this stage request. Check each edit's references, including repeats.
    query = edit.catalog or edit.external
    if query not in pages:
        selected = {}
        resolve = selections.search_tracks if edit.catalog else selections.find_external_playlist
        page = resolve(context, query.model_dump(exclude_unset=True), selected=selected, guarded_api=api)
        pages[query] = (page, selected)
    page, selected = pages[query]
    if edit.catalog:
        if not set(edit.occurrence_refs) <= selected.keys():
            raise ToolError("not_found")
        return [_row("catalog", selected[ref][1], selected[ref][0].uri, ref=ref,
                     album_group=selected[ref][0].album_group, artist_group=selected[ref][0].artist_group)
                for ref in edit.occurrence_refs]
    return _from_page(page["tracks"], selected, edit.occurrence_refs, "external")


def _edit(context, body, edit, observed, pages, api):
    rows = body["rows"]
    if edit.op in ("move", "remove"):
        if edit.position > len(rows) or (edit.op == "move" and edit.to > len(rows)):
            raise ToolError("invalid_input")
        if edit.op == "remove" and "staged_sources" not in body:
            body["staged_sources"] = staged_sources(body)
        removed = rows.pop(edit.position - 1)
        if edit.op == "move":
            rows.insert(edit.to - 1, removed)
        else:
            _removed_source(body, removed)
    elif edit.op == "load":
        from raccoon.services.owner import saved_drafts

        rows[:] = saved_drafts.restore_rows(context, edit, body["playlist"], observed)
        body.pop("staged_sources", None)
    else:
        additions = _selected(context, edit, pages, api)
        if edit.op == "replace":
            rows.clear()
            body.pop("staged_sources", None)
        if edit.op == "missing":
            present = {row["uri"] for row in rows}
            for row in additions:
                if row["uri"] not in present:
                    present.add(row["uri"])
                    rows.append(row)
        else:
            index = (edit.position - 1) if edit.position else len(rows)
            if index > len(rows):
                raise ToolError("invalid_input")
            rows[index:index] = additions
    if len(rows) > MAX_PLAYLIST_TRACKS:
        raise ToolError("invalid_input")


def _open(context, request, *, guarded_api=None):
    if request.draft_ref:
        _, body = load(context, request.draft_ref, request.expected_revision)
        playlist_ref = body["playlist_ref"]
    else:
        body = None
        playlist_ref = request.playlist_ref
    binding, playlist, state = current(context, playlist_ref, guarded_api=guarded_api)
    if body:
        if (hasattr(request, "playlist_ref")
                and selections.workshop_target(context, binding, request.playlist_ref)[0] != playlist):
            raise ToolError("not_found")
        if body["baseline"] != state.revision:
            raise ToolError("review_changed")
    else:
        if state.revision != request.expected_revision:
            raise ToolError("review_changed")
        _, owned = selections.workshop_target(context, binding, playlist_ref)
        body = {"playlist": playlist, "role": "playlist" if owned else _COLLABORATION,
                "playlist_ref": playlist_ref, "baseline": state.revision,
                "pins": sorted(pin.current_position for pin in state.pins.values()),
                "rows": [_row("live", i, uri) for i, uri in enumerate(state.observed.track_uris, 1)]}
    return binding, state.observed, body


def stage_draft(context, arguments):
    request = parse(schema.Stage, arguments)
    workspace, _, binding = targets.current_binding(context)

    def read(api):
        _, observed, body = _open(context, request, guarded_api=api)
        pages = {}
        for edit in request.edits:
            _edit(context, body, edit, observed, pages, api)
        return observed, body

    observed, body = targets.guarded_read(context, workspace, binding, read)
    _check(body)
    return _store(context, binding, body, request, observed)


def shuffle_draft(context, arguments):
    request = parse(schema.Shuffle, arguments)
    binding, observed, body = _open(context, request)
    validated = parse(ShufflePreview, {
        "playlist_ref": body["playlist_ref"], "algorithm_name": request.algorithm_name,
        "algorithm_params": request.algorithm_params.model_dump(exclude_unset=True),
    })
    rows = body["rows"]
    if not rows:
        raise ToolError("unsupported_order")
    tracks = []
    for row in rows:
        live = row["source"] == "live"
        track = (dict(observed.tracks[row["position"] - 1]) if live
                 else {"uri": row["uri"], "added_at": row.get("added_at")})
        # Order-only restores and drafts created before source details were captured
        # must not silently substitute a different sort. Fresh catalog/Inbox/archive
        # choices, like their browser equivalents, have no date on the target yet.
        if request.algorithm_name == "NewestFirstShuffle":
            if row["source"] == "saved" or (row["source"] == "external" and "added_at" not in row):
                raise ToolError("unsupported_order")
        elif request.algorithm_name == "AlbumSequenceShuffle":
            if not live and "album_group" not in row:
                raise ToolError("unsupported_order")
            track["album_name"] = selections.album_group(track.get("album_name")) if live else row["album_group"]
        elif request.algorithm_name == "ArtistSpacingShuffle":
            if not live and not row.get("artist_group"):
                raise ToolError("unsupported_order")
            track["artists"] = [selections.artist_group(track.get("artists")) if live else row["artist_group"]]
        tracks.append(track)
    locks = {pos - 1: rows[pos - 1]["uri"] for pos in body["pins"]}
    try:
        result = ShuffleService.execute_occurrences(request.algorithm_name, tracks, validated.normalized_params(),
                                                    locked_positions=locks)
    except ShuffleError:
        raise ToolError("unsupported_order") from None
    body["rows"] = [rows[i] for i in result.sources]
    _check(body)
    return _store(context, binding, body, request, observed)


def _check_joint_sources(context, body, owner, binding, api):
    """Check overlapping songs or a shared source against complete orders."""
    staged = staged_sources(body)
    pending = [r["uri"] for r in staged if r["source"] == "inbox"]
    returning = [r["uri"] for r in staged if r["source"] == "archive"]
    if not returning:
        return
    # Use the link captured at selection time. A relink must not make
    # a previously shared source look independent and bypass review.
    pair = selections._archive(context.workspace_id, body["playlist"])
    if body.get("archive_pair") != pair:
        raise ToolError("review_changed")
    collection = body.get("pending_collection")
    source = collection["playlist_id"] if collection else None
    archive = pair["archive_playlist_id"]
    if not pending or (source != archive and set(pending).isdisjoint(returning)):
        return pair
    observed = selections.workshop_baseline(api, archive, owner, True)
    meta = (owner, observed.snapshot_id, len(observed.track_uris))
    revision = selections._archive_revision(context, binding, pair, meta, observed.track_uris, observed.track_added_at)
    if any(row.get("archive_revision") != revision for row in staged if row["source"] == "archive"):
        raise ToolError("review_changed")
    copies = Counter(observed.track_uris)
    if len(set(returning)) != len(returning) or any(copies[uri] != 1 for uri in returning):
        raise ToolError("unsupported_change")
    if source:
        if source != archive:
            copies = Counter(selections.workshop_baseline(api, source, owner, True).track_uris)
        # A shared Archive allows local-only promotion. A distinct collection
        # can remove one matching copy of each selected track.
        allowed = 0 if source == archive else 1
        if len(set(pending)) != len(pending) or any(copies[uri] > allowed for uri in pending):
            raise ToolError("unsupported_change")
    return pair


def _stage_source(context, request):
    workspace, owner, binding = targets.current_binding(context)

    def read(api):
        _, observed, body = _open(context, request, guarded_api=api)
        if isinstance(request, schema.StagePending):
            query = InboxGet(playlist_ref=body["playlist_ref"])
            selection = inbox._selection(context, query, draft_binding=binding)
            _add_pending(context, request, body, selection)
        else:
            selection = None
            _add_archived(context, request, body, api)
        pair = _check_joint_sources(context, body, owner, binding, api)
        return observed, body, selection, pair

    observed, body, selection, pair = targets.guarded_read(context, workspace, binding, read)
    if pair is not None and pair != selections._archive(context.workspace_id, body["playlist"]):
        raise ToolError("review_changed")
    if selection is not None:
        query = InboxGet(playlist_ref=body["playlist_ref"])
        if inbox._selection(context, query, draft_binding=binding) != selection:
            raise ToolError("review_changed")
    elif any(row["source"] == "inbox" for row in staged_sources(body)):
        if inbox.collection_binding(context.workspace_id, body["playlist"]) != body.get("pending_collection"):
            raise ToolError("review_changed")
    _check(body)
    return _store(context, binding, body, request, observed)


def stage_pending(context, arguments):
    return _stage_source(context, parse(schema.StagePending, arguments))


def stage_archived(context, arguments):
    return _stage_source(context, parse(schema.StageArchive, arguments))


def _add_pending(context, request, body, selection):
    _, _, pending, revision, collection = selection
    if revision != request.inbox_revision:
        raise ToolError("review_changed")
    available = {}
    for i, r in enumerate(pending, 1):
        artists = r.track_artist_names
        if artists is None and ", " not in (r.track_artists or ""):
            artists = [r.track_artists] if r.track_artists else []
        available[make_ref("pending", context.workspace_id, r.id)] = _row(
            "inbox", i, r.track_uri, pending_id=r.id, created_at=utc_text(r.created_at),
            album_group=selections.album_group(r.track_album),
            artist_group=selections.artist_group(artists) if artists is not None else None,
        )
    used = {r["pending_id"] for r in staged_sources(body) if r["source"] == "inbox"}
    if used and ("pending_collection" not in body or body["pending_collection"] != collection):
        raise ToolError("review_changed")
    selected = request.pending_refs or [key for key, row in available.items() if row["pending_id"] not in used]
    if not selected or len(set(selected)) != len(selected) or not set(selected) <= available.keys():
        raise ToolError("invalid_input")
    if any(available[p]["pending_id"] in used for p in selected):
        raise ToolError("invalid_input")
    body["pending_collection"] = collection
    _stage_missing(body, (available[p] for p in selected))


def _add_archived(context, request, body, api):
    pair = selections._archive(context.workspace_id, body["playlist"])
    positions = {}
    page = selections.list_archived_tracks(
        context, {"playlist_ref": body["playlist_ref"]}, selected=positions, guarded_api=api,
    )
    if request.archive_revision != page["revision"]:
        raise ToolError("review_changed")
    prior = [r for r in staged_sources(body) if r["source"] == "archive"]
    if any(r["archive_revision"] != request.archive_revision for r in prior):
        raise ToolError("review_changed")
    used = {r["ref"] for r in prior}
    refs = request.occurrence_refs or [
        item["occurrence_ref"] for item in reversed(page["items"]) if item["occurrence_ref"] not in used
    ]
    if not refs or len(set(refs)) != len(refs) or used.intersection(refs):
        raise ToolError("invalid_input")
    chosen = _from_page(page, positions, refs, "archive")
    copies = Counter(pick.uri for pick in positions.values())
    if any(copies[r["uri"]] != 1 for r in chosen):
        raise ToolError("unsupported_change")
    if not request.all and len(chosen) == 1 and any(r["uri"] == chosen[0]["uri"] for r in body["rows"]):
        raise ToolError("unsupported_change")
    body["archive_pair"] = pair
    _stage_missing(body, ({**r, "archive_revision": request.archive_revision} for r in chosen))
