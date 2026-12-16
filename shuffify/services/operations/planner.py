"""Freeze complete ordered states and the actual 100-item Spotify batch boundaries.

A playlist batch keeps its request body and the hashes of the states before and after it, not the
states themselves. `advance` applies a batch's body to the state before it, so the state after any
batch follows from its plan's baseline and the batches before it, and a journal grows with its track
lists.
"""

import hashlib
import json
from copy import deepcopy

from shuffify.services.occurrence_moves import plan_ranges
from shuffify.spotify.api import MAX_PLAYLIST_TRACKS, TOO_MANY_TRACKS

BATCH_SIZE = 100
DETAIL_FIELDS = frozenset(("name", "public", "description"))
TRACK_ADDED_AT = "track_added_at"


class PlanTooLarge(ValueError):
    """A plan would list, or leave in its playlist, more tracks than one Spotify playlist can hold."""


def content(observed, *, occurrences=False):
    tracks = observed.get("track_uris")
    metadata = observed.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("Playlist metadata must be an object")
    if observed.get("scope") == "metadata":
        return {"scope": "metadata", "metadata": {key: deepcopy(value) for key, value in metadata.items()
                                                   if key in DETAIL_FIELDS}}
    if not isinstance(tracks, (list, tuple)) or any(not isinstance(uri, str) for uri in tracks):
        raise ValueError("A complete ordered track list is required")
    state = {"track_uris": list(tracks), "metadata": {key: deepcopy(value) for key, value in metadata.items()
                                                     if key in DETAIL_FIELDS}}
    stamps = observed.get(TRACK_ADDED_AT)
    if (occurrences and isinstance(stamps, (list, tuple)) and len(stamps) == len(tracks)
            and all(stamp is None or isinstance(stamp, str) for stamp in stamps)):
        state[TRACK_ADDED_AT] = list(stamps)
    return state


def is_move(item):
    return item["path"].endswith("/items") and item["method"] == "PUT" and "range_start" in item["body"]


def state_hash(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def batch(method, path, body, before, after, before_hash=None):
    return {
        "method": method, "path": path, "body": deepcopy(body),
        "before_hash": before_hash or state_hash(before), "after_hash": state_hash(after),
        "state": "prepared", "attempts": 0, "snapshot_before": None, "snapshot_id": None,
    }


def apply_action_rows(rows, action):
    """Apply a frozen playlist action to (URI, source slot) rows. New entries have no source."""
    uris, kind = action["track_uris"], action["kind"]
    if kind == "remove":
        removed = set(uris)
        return [row for row in rows if row[0] not in removed]
    added = [(uri, None) for uri in uris]
    if kind == "replace":
        return added
    if kind != "add":
        raise ValueError(f"Unknown playlist action: {kind}")
    position = action.get("position")
    position = len(rows) if position is None else position
    result = rows.copy()
    result[position:position] = added
    return result


def advance(state, item):
    """Return the state after the playlist batch `item`, given the state before it."""
    method, path, body = item["method"], item["path"], item["body"]
    after = {**state, "metadata": dict(state["metadata"])}
    if "track_uris" in state:
        after["track_uris"] = list(state["track_uris"])
    if not path.endswith("/items"):
        after["metadata"].update(deepcopy(body))
    elif is_move(item):
        start, before, length = body["range_start"], body["insert_before"], body.get("range_length", 1)
        at = before - length if before > start else before
        for field in ("track_uris", TRACK_ADDED_AT):
            if field in state:
                rows = list(state[field])
                block = rows[start:start + length]
                del rows[start:start + length]
                rows[at:at] = block
                after[field] = rows
    elif method == "PUT":
        after.pop(TRACK_ADDED_AT, None)  # A replacement assigns new added_at values.
        after["track_uris"] = list(body["uris"])
    elif method == "POST":
        after.pop(TRACK_ADDED_AT, None)
        index = body.get("position", len(after["track_uris"]))
        after["track_uris"][index:index] = body["uris"]
    elif method == "DELETE":
        removed = {entry["uri"] for entry in body["items"]}
        if TRACK_ADDED_AT in state:
            after[TRACK_ADDED_AT] = [
                stamp for uri, stamp in zip(state["track_uris"], state[TRACK_ADDED_AT]) if uri not in removed
            ]
        after["track_uris"] = [uri for uri in after["track_uris"] if uri not in removed]
    else:
        raise ValueError("Unsupported Spotify mutation method")
    return after


def replay(state, batches):
    """Return the state after each batch, applying the batches in order from `state`."""
    states = []
    for item in batches:
        state = advance(state, item)
        states.append(state)
    return states


def action_batches_v1(kind, resource, values, position):
    """The ordered add/remove requests stored in v1 journals, before dispatch metadata."""
    path = f"/playlists/{resource}/items"
    for start in range(0, len(values), BATCH_SIZE):
        chunk = values[start:start + BATCH_SIZE]
        if kind == "add":
            body = {"uris": chunk}
            if position is not None:
                body["position"] = position + start
            yield "POST", path, body
        elif kind == "remove":
            yield "DELETE", path, {"items": [{"uri": uri} for uri in chunk]}
        else:
            raise ValueError("Unsupported action kind")


def plan(kind, resource, before, *, uris=(), position=None, details=None, sources=None):
    values = list(uris)
    # An add is measured by the playlist it leaves; every other plan by the list it sends.
    size = len(values) + (len(before["track_uris"]) if kind == "add" else 0)
    if size > MAX_PLAYLIST_TRACKS:
        raise PlanTooLarge(TOO_MANY_TRACKS)
    current = deepcopy(before)
    batches = []
    path = f"/playlists/{resource}/items"

    def append(method, target, body):
        nonlocal current
        after = advance(current, {"method": method, "path": target, "body": body})
        # Each batch starts from the state the previous one left, so reuse its hash.
        batches.append(batch(method, target, body, current, after,
                             batches[-1]["after_hash"] if batches else None))
        current = after

    if kind == "replace":
        if current["track_uris"] == values:
            return current, batches
        for start in range(0, max(1, len(values)), BATCH_SIZE):
            append("PUT" if start == 0 else "POST", path, {"uris": values[start:start + BATCH_SIZE]})
    elif kind in ("add", "remove"):
        if kind == "add" and position is not None and (
            type(position) is not int or not 0 <= position <= len(current["track_uris"])
        ):
            raise ValueError("Insertion position is outside the baseline playlist")
        for request in action_batches_v1(kind, resource, values, position):
            append(*request)
    elif kind == "move":
        rows = current["track_uris"]
        if (sources is None or len(sources) != len(rows) or len(values) != len(rows)
                or any(type(source) is not int for source in sources)
                or [rows[source] for source in sources if 0 <= source < len(rows)] != values):
            raise ValueError("The row sources do not describe a rearrangement of the baseline")
        for start, before_index, length in plan_ranges(sources):
            append("PUT", path, {"range_start": start, "insert_before": before_index, "range_length": length})
    elif kind == "details":
        body = {key: deepcopy(value) for key, value in (details or {}).items()
                if key in DETAIL_FIELDS and (key not in current["metadata"] or current["metadata"][key] != value)}
        if body:
            append("PUT", f"/playlists/{resource}", body)
    else:
        raise ValueError("Unsupported Spotify mutation kind")
    return current, batches
