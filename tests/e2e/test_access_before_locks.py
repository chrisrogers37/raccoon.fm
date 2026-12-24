"""An account's access check on a playlist it cannot edit keeps none of the playlist's editors waiting."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from raccoon.spotify.http_client import MAX_RETRY_AFTER
from tests.e2e.conftest import App, pid
from tests.paths import api_path
from tests.routine_flow import add_playlist_source, create_routine

SHARED = pid("bob-road-trip")  # Bob's collaborative playlist, which Alice edits and Dave cannot open.
DETAILS = "GET /playlists/{playlist_id}"


@pytest.fixture
def dave(fake):
    return App("dave", fake.display_name("dave"))


def _until_fired(fake, *, timeout=20):
    deadline = time.monotonic() + timeout
    while fake.faults()[0]["fired"] == 0:
        assert time.monotonic() < deadline, "No Spotify read reached the armed fault"
        time.sleep(0.05)


def _shuffle(app):
    accepted = app.post(api_path(f"/shuffle/{SHARED}"), data={"algorithm": "BasicShuffle"})
    assert accepted.status_code == 202, accepted.text
    return accepted.headers["Location"], accepted.json()["operation_id"]


def test_an_editors_requests_go_through_while_another_accounts_check_waits_for_spotify(alice, dave, fake):
    fake.arm(operation=DETAILS, kind="slow", delay=15, playlist_id=SHARED)
    with ThreadPoolExecutor(max_workers=1) as pool:
        waiting = pool.submit(dave.get, api_path(f"/workshop/{SHARED}/current-state"))
        try:
            _until_fired(fake)
            current = alice.get(api_path(f"/workshop/{SHARED}/current-state"))
            assert current.status_code == 200, current.text
            add_playlist_source(alice, SHARED, pid("bob-finds"))
            routine = create_routine(alice, SHARED)
            assert not waiting.done()
        finally:
            fake.release()
        refused = waiting.result(timeout=30)
    assert (refused.status_code, refused.json()["success"]) == (403, False), refused.text
    alice.delete_routine(routine["id"])


def test_an_editors_run_goes_through_while_spotify_delays_another_accounts_check(alice, dave, fake):
    before = fake.uris(SHARED)
    # A second longer than the worker's client waits out, so the run goes back to the queue at once.
    fake.arm(operation=DETAILS, kind="rate_limit", retry_after=MAX_RETRY_AFTER + 1, playlist_id=SHARED)
    waiting, waiting_id = _shuffle(dave)
    _until_fired(fake)
    location, operation_id = _shuffle(alice)
    assert alice.wait_operation(location, operation_id, timeout=20)["state"] == "succeeded"
    assert dave.get(waiting).json()["operation"]["state"] == "queued"
    after = fake.uris(SHARED)
    assert after != before and sorted(after) == sorted(before)
    # Dave's run then gets the refusal it always got, and writes nothing.
    assert dave.wait_operation(waiting, waiting_id, timeout=60)["state"] == "failed"
    assert fake.uris(SHARED) == after
