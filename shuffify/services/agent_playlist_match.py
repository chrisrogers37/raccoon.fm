"""Match user-supplied names or links to one owned playlist. Only the caller sees the provider ID."""

import re
import unicodedata
from urllib.parse import urlsplit

from shuffify.schemas.playlist_setup_requests import is_playlist_id

ERROR_CODES = ("invalid_input", "not_found", "ambiguous", "unavailable")
MAX_NAME_LENGTH = 255
MAX_URL_LENGTH = 2048
_HOST = "open.spotify.com"
_PATH = re.compile(r"/(?:intl-[a-z]{2}/)?playlist/([^/]+)")
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")


class MatchError(Exception):
    """A playlist could not be matched. ``code`` is one of ``ERROR_CODES``; the message is the code."""

    def __init__(self, code):
        assert code in ERROR_CODES
        super().__init__(code)
        self.code = code


def resolve(api, owner_id, arguments):
    """The Spotify ID of the one playlist ``arguments`` names that ``owner_id`` owns, or a ``MatchError``."""
    if not isinstance(owner_id, str) or not owner_id:
        raise MatchError("unavailable")
    if not isinstance(arguments, dict) or len(arguments) != 1:
        raise MatchError("invalid_input")
    (key, value), = arguments.items()
    if key == "name":
        wanted = _normalize(value)
        playlist_id = _by_name(api, wanted)
    elif key == "url":
        wanted = None
        playlist_id = playlist_id_from_url(value)
    else:
        raise MatchError("invalid_input")
    confirm_owned(api, owner_id, playlist_id, wanted)
    return playlist_id


def _normalize(value):
    if not isinstance(value, str) or len(value) > MAX_NAME_LENGTH:
        raise MatchError("invalid_input")
    text = _fold(value)
    if not text:
        raise MatchError("invalid_input")
    return text


def playlist_id_from_url(value):
    if not isinstance(value, str) or not value or len(value) > MAX_URL_LENGTH or _UNSAFE.search(value):
        raise MatchError("invalid_input")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise MatchError("invalid_input") from None
    if parts.scheme != "https" or parts.netloc.lower() != _HOST or port is not None:
        raise MatchError("invalid_input")
    found = _PATH.fullmatch(parts.path)
    if found is None or not is_playlist_id(found.group(1)):
        raise MatchError("invalid_input")
    return found.group(1)


def _by_name(api, wanted):
    playlists = api.get_current_user_playlists()
    if not isinstance(playlists, list):
        raise MatchError("unavailable")
    matches = set()
    for item in playlists:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("name"), str):
            raise MatchError("unavailable")
        # Spotify can repeat the same playlist at page boundaries.
        if _fold(item["name"]) == wanted:
            matches.add(item["id"])
    if not matches:
        raise MatchError("not_found")
    if len(matches) > 1:
        raise MatchError("ambiguous")
    playlist_id = matches.pop()
    if not is_playlist_id(playlist_id):
        raise MatchError("unavailable")
    return playlist_id


def _fold(name):
    return unicodedata.normalize("NFC", name).strip().casefold()


def confirm_owned(api, owner_id, playlist_id, wanted=None):
    summary = api.get_playlist_summary(playlist_id)
    if not isinstance(summary, dict) or summary.get("id") != playlist_id:
        raise MatchError("unavailable")
    owner = summary.get("owner")
    actual_owner = owner.get("id") if isinstance(owner, dict) else None
    if not isinstance(actual_owner, str) or not actual_owner:
        raise MatchError("unavailable")
    name = summary.get("name")
    if wanted is not None and not isinstance(name, str):
        raise MatchError("unavailable")
    if actual_owner != owner_id or (wanted is not None and _fold(name) != wanted):
        raise MatchError("not_found")
