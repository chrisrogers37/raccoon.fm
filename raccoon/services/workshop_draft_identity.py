"""Occurrence identity shared with Workshop's core/draft-identity.ts version 1."""

import hashlib
import json
import re
from datetime import datetime, timezone

from raccoon.schemas.requests import TRACK_URI_RE
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS


def _valid_draft_label(value, limit):
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit
        and not any(character == "\x00" or 0xD800 <= ord(character) <= 0xDFFF for character in value)
    )


def _valid_draft_additions(additions, sources):
    if not isinstance(additions, dict) or len(additions) > len(sources):
        return False
    for position, track in additions.items():
        if not re.fullmatch(r"0|[1-9][0-9]{0,3}", position):
            return False
        index = int(position)
        if index >= len(sources) or sources[index] is not None:
            return False
        if not isinstance(track, dict) or set(track).difference({"primary_exact"}) != {"name", "artists"}:
            return False
        name, artists = track["name"], track["artists"]
        if "primary_exact" in track and (track["primary_exact"] is not True or not artists):
            return False
        if not _valid_draft_label(name, 256):
            return False
        if not isinstance(artists, list) or len(artists) > 5 or any(
            not _valid_draft_label(artist, 128) for artist in artists
        ):
            return False
    return True


def valid_map(mapping, track_uris):
    fields = {"version", "baseline_count", "fingerprint", "snapshot_id", "sources"}

    if not isinstance(mapping, dict) or set(mapping).difference({"additions"}) != fields:
        return False
    count = mapping["baseline_count"]
    snapshot = mapping["snapshot_id"]
    sources = mapping["sources"]
    if (
        type(mapping["version"]) is not int or mapping["version"] != 1
        or type(count) is not int or not 0 <= count <= MAX_PLAYLIST_TRACKS
        or not isinstance(mapping["fingerprint"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", mapping["fingerprint"])
        or (snapshot is not None and (
            not isinstance(snapshot, str) or not snapshot.strip() or len(snapshot) > 512
        ))
        or track_uris is None
        or not all(isinstance(uri, str) and TRACK_URI_RE.fullmatch(uri) for uri in track_uris)
        or not isinstance(sources, list) or len(sources) != len(track_uris)
    ):
        return False
    seen = set()
    for position in sources:
        if position is None:
            continue
        if type(position) is not int or not 0 <= position < count or position in seen:
            return False
        seen.add(position)
    if "additions" in mapping and not _valid_draft_additions(mapping["additions"], sources):
        return False
    return True


def _needs_snapshot(observed, sources):
    referenced = {observed.track_uris[i] for i in sources if i is not None}
    seen = set()
    for uri, stamp in zip(observed.track_uris, observed.track_added_at, strict=True):
        if uri not in referenced:
            continue
        try:
            value = datetime.fromisoformat(stamp)
            if value.utcoffset() is None:
                return True
            instant = value.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        except (TypeError, ValueError, OverflowError):
            return True
        if (uri, instant) in seen:
            return True
        seen.add((uri, instant))
    return False


def occurrence_map(playlist, observed, order, sources):
    """Bind the browser's ordered URI/date pairs without retaining a second baseline."""
    snapshot = None
    if _needs_snapshot(observed, sources):
        snapshot = observed.snapshot_id
        if not snapshot or not snapshot.strip() or len(snapshot) > 512:
            return None
    baseline = list(zip(observed.track_uris, observed.track_added_at, strict=True))
    proof = json.dumps([1, playlist, baseline, order, sources, snapshot], ensure_ascii=False, separators=(",", ":"))
    return {
        "version": 1, "baseline_count": len(baseline), "snapshot_id": snapshot, "sources": sources,
        "fingerprint": hashlib.sha256(proof.encode()).hexdigest(),
    }


def matches_map(mapping, playlist, observed, order):
    if not valid_map(mapping, order) or mapping["baseline_count"] != len(observed.track_uris):
        return False
    sources = mapping["sources"]
    if any(i is not None and observed.track_uris[i] != uri for i, uri in zip(sources, order, strict=True)):
        return False
    expected = occurrence_map(playlist, observed, order, sources)
    return expected is not None and all(mapping[key] == value for key, value in expected.items())
