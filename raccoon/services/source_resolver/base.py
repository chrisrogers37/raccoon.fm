"""Base types for the source resolver package."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Protocol

if TYPE_CHECKING:
    from raccoon.models.db import UpstreamSource

logger = logging.getLogger(__name__)


@dataclass
class ResolveResult:
    """Result of resolving a single source.

    Attributes:
        track_uris: URIs the pathway resolved (empty on failure, or when
            the source has no tracks).
        pathway_name: Identifier of the pathway that produced this result.
        success: True iff the pathway completed and read the source. A
            source with no tracks is a success with no track URIs.
        partial: True if results are a subset (e.g. search returns top-N).
        applicable: False means "this pathway did not apply to the input"
            — the resolver should skip silently to the next pathway
            without logging a failure. ``can_handle()`` is the primary
            gate, but ``applicable=False`` covers cases that only become
            visible inside ``resolve()`` (e.g. ``api=None`` for a pathway
            that needs an API client, or a search source with no query).
        error_message: Short, log-friendly failure reason.
        details: What the Inbox shows of a song, by URI, for the songs whose
            name the pathway has read. See ``song_details()``.
    """

    track_uris: List[str]
    pathway_name: str
    success: bool
    partial: bool = False
    applicable: bool = True
    error_message: Optional[str] = None
    details: Dict[str, Dict[str, Any]] = field(default_factory=dict)


def storable(value: Any) -> Any:
    """A text from Spotify without half an emoji and without a NUL.

    PostgreSQL refuses both in a text column. It also refuses every read inside a saved JSON
    document that contains one of them, whichever part of the document is asked for.
    """
    return value.encode("utf-8", "ignore").decode().replace("\0", "") if isinstance(value, str) else value


def song_details(tracks: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The fields that the Inbox stores, by URI, for each of these Spotify tracks that has a name.

    A track without one (a local file, a song that is gone) is left out, and so is any
    field that does not have the expected shape. Never raises for what Spotify sends.
    """
    def text(value):
        return storable(value) if isinstance(value, str) else ""

    def record(value):
        return value if isinstance(value, dict) else {}

    def records(value):
        return [record(item) for item in value] if isinstance(value, list) else []

    found = {}
    for track in records(tracks):
        uri, name = text(track.get("uri")), text(track.get("name"))
        if not uri or not name.strip():
            continue
        album, duration = record(track.get("album")), track.get("duration_ms")
        found[uri] = {
            "uri": uri, "name": name,
            "artists": list(filter(None, (text(artist.get("name")) for artist in records(track.get("artists"))))),
            "album_name": text(album.get("name")),
            "album_image_url": next((text(image.get("url")) for image in records(album.get("images"))), ""),
            "duration_ms": duration if type(duration) is int else None,
        }
    return found


def find_nested_key(data: Any, key: str) -> Any:
    """Find the first occurrence of a key in a nested structure.

    Recursively searches dicts and lists for a matching key.
    Shared by scraper-based code in both the source resolver
    and playlist service.
    """
    if isinstance(data, dict):
        if key in data:
            return data[key]
        for value in data.values():
            result = find_nested_key(value, key)
            if result is not None:
                return result
    elif isinstance(data, list):
        for item in data:
            result = find_nested_key(item, key)
            if result is not None:
                return result
    return None


class ResolvePathway(Protocol):
    """Protocol for source resolution pathways."""

    @property
    def name(self) -> str: ...

    def can_handle(self, source: UpstreamSource) -> bool: ...

    def resolve(
        self, source: UpstreamSource, api: Any = None
    ) -> ResolveResult: ...
