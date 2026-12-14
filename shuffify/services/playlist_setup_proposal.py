"""Compare a proposed setup with the current one. No writes or client-specific identifiers."""

from dataclasses import dataclass

from shuffify.schemas.playlist_setup_requests import is_playlist_id
from shuffify.services import playlist_setup_service as service


@dataclass(frozen=True)
class Proposal:
    # The prospective configuration contains private data. Only the caller builds the public summary.
    work: dict
    affected: set[int]
    missing: list[str]
    # Requested addition index -> one-based saved source ordinal, only for exact matches.
    saved_matches: dict[int, int]


def _saved_source(state, change):
    if change.op == "add_playlist_source":
        matches = [n for n, s in enumerate(state.sources, 1)
                   if s.source_type in ("own", "external") and s.source_playlist_id == change.playlist_id]
    elif change.op == "add_search_source":
        matches = [n for n, s in enumerate(state.sources, 1)
                   if s.source_type == "search_query" and s.search_query == change.search_query]
    else:
        return None
    # Never guess between two saved sources. The web checks reject an ambiguous duplicate.
    return matches[0] if len(matches) == 1 else None


def propose(api, workspace, state, changes, *, routine, linked):
    """Evaluate validated web actions against one observed setup. Never stage a duplicate source."""
    linking = any(c.op in ("link_collection", "replace_collection") for c in changes)
    automatic = next((c for c in changes if c.op == "set_drip"), None)
    needs_link = automatic is not None and not state.link and not linking
    matches = {}
    pending = []
    for index, change in enumerate(changes):
        if ordinal := _saved_source(state, change):
            matches[index] = ordinal
        elif not (needs_link and change is automatic):
            pending.append(change)
    work, affected = service.preview_changes(api, workspace, state, pending)

    link = work["collection"]
    needed = set(routine["prerequisites"]) if routine else set()
    missing = []
    if "check_saved_sources" in needed:
        if not work["sources"]:
            missing.append("choose_source")
        elif any(not service.source_is_complete(s)
                 or (s.source_type != "search_query" and not is_playlist_id(s.source_playlist_id))
                 for s in state.sources):
            missing.append("repair_source")
    if needs_link or ("check_linked_collection" in needed and not link):
        missing.append("link_collection")
    checks_link = needed & {"check_linked_collection", "check_existing_linked_collection"}
    if linked == "unavailable" and not linking and (checks_link or automatic is not None):
        missing.append("check_collection")
    if "check_drip_enabled" in needed and not (link and link["drip_enabled"]):
        if not (needs_link and automatic.drip_enabled):
            missing.append("enable_automatic_add")
    if "select_prerequisite_routine" in needed:
        missing.append("choose_prerequisite_routine")
    # Preserve readable legacy setups. Collect cannot find new tracks in its own collection.
    if link:
        check_all = linking or "check_saved_sources" in needed
        candidates = work["sources"] if check_all else work["sources"][len(state.sources):]
        if any(s["source_type"] != "search_query" and s["source_playlist_id"] == link["playlist_id"]
               for s in candidates):
            missing.append("choose_distinct_source")
    return Proposal(work, affected, missing, matches)
