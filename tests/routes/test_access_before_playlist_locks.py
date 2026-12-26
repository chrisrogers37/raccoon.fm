"""Everyone who edits a playlist shares its locks, so a request proves access before it takes one."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import DEFAULT, Mock, patch
from uuid import uuid4

import pytest

from raccoon.models.db import TrackLock, UpstreamSource
from raccoon.services.playlist_lock import playlist_configuration_lock, playlist_lock
from raccoon.spotify.exceptions import SpotifyForbiddenError, SpotifyNotFoundError
from tests.mutable_spotify import uri
from tests.playlist_setup_fixtures import SetupSpotify
from tests.routes.test_playlist_setup_routes import CONTEXT, SETTINGS, TARGET, reviewed_body
from tests.routes.test_track_locks_routes import _observed_copies

pytestmark = pytest.mark.usefixtures("no_scraping")
READS = ("get_playlist", "get_playlist_summary", "get_playlist_items_raw")
DATES = ["2026-10-16T02:39:41Z", "2026-12-11T23:42:00Z"]


class WatchedLocks:
    """At each of a request's Spotify reads, note whether someone else could take both locks of its playlist."""

    def __init__(self, api):
        self.free = []
        for name in READS:
            read = getattr(api, name)
            if isinstance(read, Mock):
                # Returning DEFAULT keeps the mock's own answer; a page read or a failure is its side effect.
                read.side_effect = self._watch(read.side_effect or (lambda *args, **kwargs: DEFAULT))
            else:
                setattr(api, name, self._watch(read))

    def _watch(self, read):
        def watched(*args, **kwargs):
            with ThreadPoolExecutor(max_workers=1) as someone_else:
                self.free.append(someone_else.submit(self._take_both).result())
            if isinstance(read, Exception):
                raise read
            return read(*args, **kwargs)

        return watched

    @staticmethod
    def _take_both():
        with playlist_lock(TARGET, timeout_s=0) as execution:
            with playlist_configuration_lock(TARGET, timeout_s=0) as configuration:
                return execution and configuration


def setup_save(client):
    api = SetupSpotify()
    _, body = reviewed_body(client, api, [{"op": "add_search_source", "search_query": "lofi"}])
    return api, lambda: client.put(SETTINGS, json=body)


def activation(client):
    api = SetupSpotify()
    body = {"request_key": uuid4().hex, "definition": {
        "job_type": "shuffle", "algorithm_name": "BasicShuffle",
        "timing": {"kind": "interval", "interval": "daily", "timezone": "UTC"},
    }}
    path = CONTEXT.replace("/setup/context", "/routines/")
    with patch("raccoon.routes.require_auth", return_value=api):
        reviewed = client.post(path + "review", json=body)
    assert reviewed.status_code == 200, reviewed.json
    body.update({field: reviewed.json[field] for field in ("definition", "intent", "dependency_revision")})
    return api, lambda: client.post(path + "activate", json=body)


def pin(**choice):
    def request(client):
        api = _observed_copies(uri(1), DATES)
        api.get_playlist_summary.return_value["name"] = "Two copies"
        body = {"track_uri": uri(1), "position": 1, "added_at": DATES[1], **choice}
        return api, lambda: client.post(f"/api/workshop/{TARGET}/locks/toggle", json=body)

    return request


def current_state(client):
    api = _observed_copies(uri(1), DATES)
    api.get_playlist_summary.return_value["name"] = "Two copies"
    return api, lambda: client.get(f"/api/workshop/{TARGET}/current-state")


REQUESTS = {
    "setup_save": setup_save, "activation": activation, "dated_pin": pin(create_only=True),
    "copy_pin": pin(), "revision_pin": pin(expected_snapshot_id="fresh"), "current_state": current_state,
}


def lose_access(api, reason):
    """The playlist is gone, belongs to someone else, or is collaborative without this account as an editor."""
    failure = {"gone": SpotifyNotFoundError("Not found")}.get(reason)
    shared = reason == "not_an_editor"
    if isinstance(api, SetupSpotify):
        if failure:
            del api.playlists[TARGET]
        else:
            api.playlists[TARGET].update(owner="someone", collaborative=shared)
        return
    for read in (api.get_playlist, api.get_playlist_summary):
        read.side_effect = failure
        read.return_value = {**read.return_value, "owner": {"id": "someone"}, "collaborative": shared}
    if shared:
        api.get_playlist_items_raw.side_effect = SpotifyForbiddenError("Not an editor")


GONE, NOT_YOURS = "Playlist not found or not accessible.", "You do not have permission to modify this playlist."
STALE = (409, "stale_pin_baseline", "This playlist changed. Reload from Spotify and try again.")
ANSWERS = {
    ("setup_save", "gone"): (404, "playlist_not_found", "That playlist doesn't exist or was deleted."),
    ("setup_save", "not_yours"): (403, "access_denied", "You can only set up your own or collaborative playlists."),
    ("setup_save", "not_an_editor"): (403, "access_denied", "You can only set up your own or collaborative playlists."),
    ("activation", "gone"): (404, "playlist_not_found", "That playlist doesn't exist or was deleted."),
    ("activation", "not_yours"): (403, "access_denied", "You can only set up routines on playlists you can edit."),
    ("current_state", "not_an_editor"): (403, "forbidden", "Spotify refused access to this playlist."),
    **{(name, reason): (403, "forbidden", message) for name in ("dated_pin", "copy_pin", "current_state")
       for reason, message in (("gone", GONE), ("not_yours", NOT_YOURS))},
    **{(name, "not_an_editor"): (403, "forbidden", "Spotify refused this request.")
       for name in ("dated_pin", "copy_pin")},
    **{("revision_pin", reason): STALE for reason in ("gone", "not_yours", "not_an_editor")},
}


@pytest.mark.parametrize("name, reason", ANSWERS)
def test_an_account_without_access_is_answered_without_taking_a_lock(auth_client, name, reason):
    api, send = REQUESTS[name](auth_client)
    lose_access(api, reason)
    locks = WatchedLocks(api)
    with patch("raccoon.routes.require_auth", return_value=api):
        response = send()
    answer = (response.status_code, response.json["error_code"], response.json["message"])
    assert answer == ANSWERS[name, reason]
    assert locks.free and all(locks.free)
    assert UpstreamSource.query.count() == TrackLock.query.count() == 0


@pytest.mark.parametrize("name", REQUESTS)
def test_an_editor_is_checked_again_under_the_locks(auth_client, name):
    api, send = REQUESTS[name](auth_client)
    locks = WatchedLocks(api)
    with patch("raccoon.routes.require_auth", return_value=api):
        response = send()
    assert response.status_code == 200, response.json
    assert locks.free[0] is True and locks.free[-1] is False


@pytest.mark.parametrize("still_editor", [True, False])
def test_shared_setup_rechecks_editor_access_under_the_locks(auth_client, still_editor):
    api, send = setup_save(auth_client)
    target = api.playlists[TARGET]
    target.update(owner="someone", collaborative=True, collaborators=(api.owner,))
    read = api.get_playlist_items_raw
    checks = []

    def check(*args, **kwargs):
        checks.append(locks.free[-1])
        result = read(*args, **kwargs)
        if not still_editor:
            target["collaborators"] = ()
        return result

    api.get_playlist_items_raw = check
    locks = WatchedLocks(api)
    with patch("raccoon.routes.require_auth", return_value=api):
        response = send()
    assert checks == [True, False]
    assert response.status_code == (200 if still_editor else 403), response.json
    assert UpstreamSource.query.count() == (1 if still_editor else 0)


def test_a_pin_that_needs_no_spotify_read_makes_none(auth_client):
    api = _observed_copies(uri(1), [None])
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.post(f"/api/workshop/{TARGET}/locks/toggle", json={"track_uri": uri(1), "position": 0})
    assert response.status_code == 200, response.json
    assert api.mock_calls == []
