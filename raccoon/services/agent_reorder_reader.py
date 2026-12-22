"""Complete revision-bracketed reads. Direct reorder requires ownership. Workshop can prove edit access."""

from raccoon.services.agent_reorder_preview import ReorderRejected
from raccoon.services.playlist_service import PlaylistAccessError
from raccoon.services.workshop_commit_service import (
    IncompletePlaylistRead,
    ObservedPlaylist,
    PlaylistChangedDuringRead,
    UnsupportedPlaylistItems,
    WorkshopCommitService,
)
from raccoon.spotify.api import MAX_PLAYLIST_TRACKS, playlist_item_count, unsupported_item


def _label(value):
    return isinstance(value, str) and bool(value.strip())


class _ReviewSource:
    """Workshop paging with fresh metadata at both ends and no cache population."""

    def __init__(self, api):
        self.api = api
        self.name = None

    def get_playlist_summary(self, playlist_id, *, include_revision):
        meta = self.api.get_playlist_summary(playlist_id, include_revision=include_revision)
        if not isinstance(meta, dict) or meta.get("id") != playlist_id or not _label(meta.get("name")):
            raise IncompletePlaylistRead()
        count = playlist_item_count(meta, default=None)
        if type(count) is not int or count < 0:
            raise IncompletePlaylistRead()
        if count > MAX_PLAYLIST_TRACKS:
            raise ReorderRejected("unsupported_order")
        if self.name is not None and self.name != meta["name"]:
            raise PlaylistChangedDuringRead()
        self.name = meta["name"]
        return meta

    def get_playlist_items_raw(self, playlist_id, *, fields, limit, offset):
        # The reader's fields leave out what unsupported_item checks (is_playable, restrictions, linked_from),
        # so this reads whole rows.
        page = self.api.get_playlist_items_raw(playlist_id, limit=limit, offset=offset)
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            raise IncompletePlaylistRead()
        if "next" not in page or (page["next"] is not None and not _label(page["next"])):
            raise IncompletePlaylistRead()
        for entry in page["items"]:
            if not isinstance(entry, dict):
                raise UnsupportedPlaylistItems()
            track = entry.get("item", entry.get("track"))
            if not isinstance(track, dict) or unsupported_item(entry) or unsupported_item(track):
                raise UnsupportedPlaylistItems()
            artists = track.get("artists")
            if not (
                _label(track.get("name")) and isinstance(artists, list) and artists
                and all(isinstance(a, dict) and _label(a.get("name")) for a in artists)
            ):
                raise UnsupportedPlaylistItems()
        return page


def read_preview_baseline(api, playlist_id: str, user_spotify_id: str, *, require_owner=True) -> ObservedPlaylist:
    """Check fresh edit rights twice. Browser edits, saved routines and Workshop may allow collaborators."""
    if not isinstance(user_spotify_id, str) or not user_spotify_id.strip():
        raise PlaylistAccessError("Choose a playlist you own.")
    try:
        reader = WorkshopCommitService(_ReviewSource(api))
        return reader.read_complete(playlist_id, user_spotify_id, require_owner=require_owner)
    except (AttributeError, IndexError, KeyError, TypeError):
        raise UnsupportedPlaylistItems() from None
    except ValueError:  # URL parsing can reject an invalid next-page URL.
        raise IncompletePlaylistRead() from None
