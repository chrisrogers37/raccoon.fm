"""Read-only, source-bound Workshop choices. A position never confers write access."""

import hmac
from typing import NamedTuple

from raccoon.schemas.owner.selections import (
    ArchiveList,
    ExternalCandidate,
    ExternalGet,
    ExternalPage,
    Occurrence,
    OccurrencePage,
    SearchPage,
    SnapshotTracks,
    TrackSearch,
    WorkshopGet,
)
from raccoon.schemas.playlist_setup_requests import is_playlist_id
from raccoon.schemas.requests import TRACK_URI_RE, search_page_fits
from raccoon.services import agent_playlist_match, signed_digest
from raccoon.services import agent_playlist_targets as targets
from raccoon.services.agent_read import ToolError, make_ref, utc_text
from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.agent_reorder_reader import read_preview_baseline
from raccoon.services.live_review_bindings import fingerprint
from raccoon.services.live_review_scope import fresh_reads, pair_ref
from raccoon.services.owner import snapshots
from raccoon.services.owner.pins import PinState
from raccoon.services.owner.routines import _next_cursor, _page_bounds, parse
from raccoon.services.playlist_pair_service import PlaylistPairService
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    UnsupportedPlaylistItems,
    WorkshopCommitService,
)
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS, external_gap, playlist_revision, playlist_window, unsupported_item
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyPlaylistReadUnsettled, spotify_failure_of
from raccoon.spotify.url_parser import parse_spotify_playlist_url

_EXTERNAL = "external-selection"
_ARCHIVE_WINDOW = 25


def _revision(context, binding, source, *facts):
    scope = targets.binding_bytes(context, binding, source).hex()
    digest = fingerprint([scope, *facts])
    return hmac.digest(signed_digest.key("raccoon.owner.selection.v1"), digest.encode(), "sha256").hex()


def _bounds(request, source, revision, count):
    # Keep cursors separate from pin and snapshot metadata pages even for the same revision.
    key = fingerprint(["occurrences", source, revision]).encode()
    start, _ = _page_bounds(request, key, count)
    end = min(count, start + request.limit)
    return start, end, _next_cursor(key, end, count) if end < count else None


def _choices(context, source, revision, uris, *, offset=0, start=0, end=None, pinned=None, dates=None):
    """One-based source positions, including gaps in catalog and external results."""
    positions = {}
    items = []
    for index, uri in enumerate(uris[:end]):
        if uri is None:
            continue
        position = offset + index + 1
        first = positions.setdefault(uri, position)
        if index >= start:
            # External pages rely on a provider revision. Bind each choice to the actual row too,
            # so a changed row in an otherwise identical snapshot cannot reuse its reference.
            scope = f"occurrence:{source}:{revision}"
            if dates is not None:
                scope += ":" + fingerprint([uri, dates[index]])
            items.append(Occurrence(
                position=position,
                occurrence_ref=make_ref(scope, context.workspace_id, position),
                pinned=None if pinned is None else position in pinned,
                duplicate_of=first if first != position else None,
            ))
    return items


def _unavailable(source, status="unsupported"):
    return OccurrencePage(source=source, status=status, revision=None, total=None,
                          pin_state="not_applicable", items=[], next_cursor=None)


def _page(context, request, source, revision, uris, *, offset=0, state=None):
    start, end, cursor = _bounds(request, source, revision, len(uris))
    pin_state, pinned = "not_applicable", None
    if state is not None:
        pin_state = "unresolved" if state.unresolved else "verified"
        if not state.unresolved:
            pinned = {pin.current_position for pin in state.pins.values()}
    items = _choices(context, source, revision, uris, offset=offset, start=start, end=end, pinned=pinned)
    return OccurrencePage(source=source, status="ready", revision=revision, total=offset + len(uris),
                          pin_state=pin_state, items=items, next_cursor=cursor)


def workshop_target(context, binding, playlist_ref):
    from raccoon.services.owner.library import _local_target

    return _local_target(context, binding, playlist_ref)


def workshop_baseline(api, playlist, owner, owned):
    if owned:
        return read_preview_baseline(api, playlist, owner)
    from raccoon.services.owner.library import require_collaboration

    require_collaboration(api, owner, playlist)
    return read_preview_baseline(api, playlist, owner, require_owner=False)


def get_workshop(context, arguments):
    request = parse(WorkshopGet, arguments)
    workspace, owner, binding = targets.current_binding(context)
    playlist, owned = workshop_target(context, binding, request.playlist_ref)

    def read(api):
        try:
            return workshop_baseline(api, playlist, owner, owned)
        except (UnsupportedPlaylistItems, ReorderRejected):
            if owned:
                agent_playlist_match.confirm_owned(api, owner, playlist)
            return None

    observed = targets.guarded_read(context, workspace, binding, read)
    if observed is None:
        return _unavailable("live").model_dump(mode="json")
    state = PinState(context, (workspace, owner, binding, playlist), observed)
    return _page(context, request, "live", state.revision, observed.track_uris, state=state).model_dump(mode="json")


def list_snapshot_tracks(context, arguments):
    request = parse(SnapshotTracks, arguments)
    row, revision, _ = snapshots.resolve_snapshot(context, snapshots._locked_binding(context), request.snapshot_ref)
    uris = row.track_uris
    if (not isinstance(uris, list) or len(uris) != row.track_count or len(uris) > MAX_PLAYLIST_TRACKS
            or any(not isinstance(uri, str) or not TRACK_URI_RE.fullmatch(uri) for uri in uris)):
        return _unavailable("snapshot").model_dump(mode="json")
    return _page(context, request, "snapshot", revision, uris).model_dump(mode="json")


class _Pick(NamedTuple):
    uri: str
    added_at: str | None
    album_group: str
    artist_group: str


def album_group(name):
    # Match Album Sequence's fallback without retaining provider labels in the draft.
    return fingerprint(name or "Unknown Album")


def artist_group(artists):
    # Artist Spacing uses only the first artist. Keep labels out of delegated drafts.
    return fingerprint(str(artists[0]) if artists else "Unknown")


def _pick(entry):
    track = entry.get("item", entry.get("track")) if isinstance(entry, dict) else None
    if unsupported_item(entry) or unsupported_item(track):
        raise UnsupportedPlaylistItems()
    row = WorkshopCommitService._represent_track(entry)
    if row["id"] != row["uri"].rsplit(":", 1)[-1]:
        raise UnsupportedPlaylistItems()
    return _Pick(row["uri"], row["added_at"], album_group(row["album_name"]), artist_group(row["artists"]))


def search_tracks(context, arguments, *, selected=None, guarded_api=None):
    request = parse(TrackSearch, arguments)
    workspace, _, binding = targets.current_binding(context)

    def read(api):
        raw = api.search_tracks(**request.model_dump(), skip_cache=True)
        if not isinstance(raw, list) or len(raw) > request.limit:
            raise IncompletePlaylistRead()
        picks = []
        for track in raw:
            try:
                picks.append(_pick({"item": track}) if track and track.get("id") else None)
            except UnsupportedPlaylistItems:
                picks.append(None)
        return picks

    # Composite Workshop edits share one guarded provider read. Only its
    # outer boundary takes the final workspace lock after the last page.
    picks = read(guarded_api) if guarded_api is not None else targets.guarded_read(context, workspace, binding, read)
    uris = [pick.uri if pick else None for pick in picks]
    revision = _revision(context, binding, "catalog", request.model_dump(), uris)
    items = _choices(context, "catalog", revision, uris, offset=request.offset)
    if selected is not None:
        for item in items:
            selected[item.occurrence_ref] = (picks[item.position - request.offset - 1], item.position)
    next_offset = request.offset + request.limit
    more = len(uris) == request.limit and search_page_fits(next_offset, request.limit)
    return SearchPage(revision=revision, items=items, next_offset=next_offset if more else None).model_dump(mode="json")


def _summary(api, playlist, required_owner):
    meta = api.get_playlist_summary(playlist, include_revision=True)
    try:
        version = playlist_revision(meta, playlist)
    except SpotifyPlaylistReadUnsettled:
        raise IncompletePlaylistRead() from None
    if required_owner is not None:
        if version is None:
            raise IncompletePlaylistRead()
        if version[0] != required_owner:
            raise ToolError("not_found")
    return version


def _window(api, playlist, offset, end, total, *, foreign, external):
    try:
        rows = playlist_window(api, playlist, offset, end, total, foreign=foreign)
    except SpotifyPlaylistReadUnsettled:
        raise IncompletePlaylistRead() from None
    if rows is None:
        return None
    return [
        None if external and external_gap(entry) else _pick(entry)
        for entry in rows
    ]


def _archive_revision(context, binding, archive, meta, uris, dates):
    """The same selection proof for a window listing and a complete source read."""
    version = _revision(context, binding, "archive", archive["archive_playlist_id"], archive, meta)
    window = list(zip(uris[-_ARCHIVE_WINDOW:], dates[-_ARCHIVE_WINDOW:], strict=True))
    return _revision(context, binding, "archive", version, window)


def _inspect(context, binding, api, request, playlist, owner, *, archive=None, selected=None):
    """Fresh metadata brackets the exact authorized window. Never walk an archive beyond the last 25."""
    source = "archive" if archive else "external"
    required_owner = owner if archive else None
    meta = _summary(api, playlist, required_owner)
    if meta is None:
        return _unavailable(source, "restricted")
    total = meta[2]
    if total > MAX_PLAYLIST_TRACKS:
        return _unavailable(source)
    if archive:
        start, end = max(0, total - _ARCHIVE_WINDOW), total
    else:
        version = _revision(context, binding, source, playlist, archive, meta)
        start, end, cursor = _bounds(request, source, version, total)
    try:
        rows = _window(api, playlist, start, end, total, foreign=meta[0] != owner, external=not archive)
    except SpotifyForbiddenError as error:
        if archive or spotify_failure_of(error):
            raise
        return _unavailable(source, "restricted")
    except UnsupportedPlaylistItems:
        return _unavailable(source)
    if meta != _summary(api, playlist, required_owner):
        raise IncompletePlaylistRead()
    if rows is None:
        return _unavailable(source, "restricted")
    uris = [row.uri if row else None for row in rows]
    dates = [row.added_at if row else None for row in rows]
    if selected is not None:
        selected.update(enumerate(rows, start + 1))
    if archive:
        revision = _archive_revision(context, binding, archive, meta, uris, dates)
        return _page(context, request, source, revision, uris, offset=start)
    items = _choices(context, source, version, uris, offset=start, dates=dates)
    return OccurrencePage(source=source, status="ready", revision=version, total=total,
                          pin_state="not_applicable", items=items, next_cursor=cursor)


def archive_pair(workspace_id, playlist):
    with fresh_reads():
        pair = PlaylistPairService.get_pair_for_playlist(workspace_id, playlist)
    if not pair or not is_playlist_id(pair.archive_playlist_id) or pair.archive_playlist_id == playlist:
        raise ToolError("not_found")
    return pair


def _archive(workspace_id, playlist):
    pair = archive_pair(workspace_id, playlist)
    return {**pair_ref(pair), "target": playlist, "created_at": utc_text(pair.created_at)}


def list_archived_tracks(context, arguments, *, selected=None, guarded_api=None):
    request = parse(ArchiveList, arguments)
    workspace, owner, binding = targets.current_binding(context)
    playlist = targets.open_reference(context, binding, request.playlist_ref)
    archive = _archive(workspace.id, playlist)

    def read(api):
        agent_playlist_match.confirm_owned(api, owner, playlist)
        return _inspect(context, binding, api, request, archive["archive_playlist_id"], owner,
                        archive=archive, selected=selected)

    result = read(guarded_api) if guarded_api is not None else targets.guarded_read(context, workspace, binding, read)
    if _archive(workspace.id, playlist) != archive:
        raise ToolError("unavailable", retryable=True)
    return result.model_dump(mode="json")


def _playlists(context, binding, api, request):
    raw = api.search_playlists(request.query, limit=10, skip_cache=True)
    if not isinstance(raw, list) or len(raw) > 10:
        raise IncompletePlaylistRead()
    candidates = []
    for row in raw:
        count = row.get("total_tracks")
        if not is_playlist_id(row["id"]) or (count is not None and (type(count) is not int or count < 0)):
            raise IncompletePlaylistRead()
        candidates.append((row["id"], count))
    revision = _revision(context, binding, "external_search", request.query, candidates)
    start, end, cursor = _bounds(request, "external_search", revision, len(candidates))
    results = [
        ExternalCandidate(playlist_ref=targets.seal_reference(context, binding, playlist, role=_EXTERNAL),
                          position=position, track_count=count)
        for position, (playlist, count) in enumerate(candidates[start:end], start + 1)
    ]
    return ExternalPage(mode="search", playlists=results, tracks=None, next_cursor=cursor)


def find_external_playlist(context, arguments, *, selected=None, guarded_api=None):
    request = parse(ExternalGet, arguments)
    workspace, owner, binding = targets.current_binding(context)

    def read(api):
        if request.query is not None:
            return _playlists(context, binding, api, request)
        if request.url is not None:
            playlist = parse_spotify_playlist_url(request.url)
            if not playlist:
                raise ToolError("invalid_input")
        else:
            playlist = targets.open_reference(context, binding, request.playlist_ref, role=_EXTERNAL)
        page = _inspect(context, binding, api, request, playlist, owner, selected=selected)
        return ExternalPage(mode="playlist", playlists=[], tracks=page, next_cursor=page.next_cursor)

    result = read(guarded_api) if guarded_api is not None else targets.guarded_read(context, workspace, binding, read)
    return result.model_dump(mode="json")
