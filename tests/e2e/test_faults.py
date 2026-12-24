"""A scheduled job when Spotify is busy, out of quota or refusing, against the fake.

The fake answers as Spotify documents for a rate limit and for a spent quota,
and as it answers a refused app, a refused grant and a user who isn't on the
app's list (harness/fake_spotify/faults.py); the app's client and job runner
have to do the rest. Each test runs the schedule through the app
(/schedules/<id>/run, as the Schedules page's Run now does) and checks
Spotify's side in the fake's playlist.
"""

import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from tests.e2e.conftest import pid
from tests.paths import api_path
from tests.routine_flow import create_routine

LONG_HAUL = pid("alice-long-haul")  # 250 tracks: a PUT of 100, then two POSTs


def _daily_shuffle(alice) -> int:
    return create_routine(alice, LONG_HAUL)["id"]


def _last_run(alice, schedule_id) -> dict:
    return alice.ok("get", f"/schedules/{schedule_id}/history")["history"][0]


@pytest.mark.parametrize(
    "fault, broken_reason",
    [
        ({"operation": "POST /api/token", "kind": "app_rejected"}, "app_rejected"),
        ({"operation": "POST /api/token", "kind": "grant_revoked"}, None),
        ({"operation": "PUT /playlists/{playlist_id}/items", "kind": "user_not_allowed", "playlist_id": LONG_HAUL},
         "user_not_allowed"),
    ],
    ids=["app-rejected", "grant-revoked", "user-not-allowed"],
)
def test_a_scheduled_shuffle_that_spotify_refuses_says_why_and_breaks_the_app(alice, fake, fault, broken_reason):
    """A refused run has a local receipt, and only an actual revocation withdraws the grant."""
    before = fake.uris(LONG_HAUL)
    schedule_id = _daily_shuffle(alice)
    review = alice.routine_review(schedule_id)
    calls_before = len(fake.calls())
    fake.arm(**fault)

    accepted = alice.post(api_path(f"/schedules/{schedule_id}/run"), json=review)
    assert accepted.status_code == 202, accepted.text
    operation_id = accepted.json()["operation_id"]
    location = accepted.headers["Location"]
    assert location.endswith(api_path(f"/operations/{operation_id}"))
    deadline = time.monotonic() + 45
    while True:
        receipt = alice.get(location)
        if receipt.status_code == 404 and broken_reason is None:
            # The maintenance worker can erase the settled run before this poll sees it.
            assert alice.ok("get", "/account/status")["reconnect_ready"] is True
            break
        if (receipt.status_code == 409 and receipt.json().get("error_code") == "session_changed"
                and time.monotonic() < deadline):
            # The worker recorded the refusal during this read. The app discards such a read and asks for a new one.
            time.sleep(.05)
            continue
        assert receipt.status_code == 200, receipt.text
        operation = receipt.json()["operation"]
        assert operation["id"] == operation_id
        if operation["state"] == "failed":
            assert operation["targets"] == []
            assert operation["result"] is None
            assert operation["recovery"]["available"] is False
            break
        assert operation["state"] in {"queued", "running", "compensating"}, operation
        assert time.monotonic() < deadline, operation
        time.sleep(.05)

    session = alice.ok("get", "/session")
    assert session["signed_in"] is True
    setup = session["setup"]
    assert setup["spotify_connected"] is False
    assert setup["broken_reason"] == broken_reason
    if broken_reason is None:
        assert (setup["spotify_app"], setup["enabled_schedule_count"]) == ("none", 0)
        error_code = "spotify_not_connected"
    else:
        assert (setup["spotify_app"], setup["enabled_schedule_count"]) == ("broken", 1)
        error_code = "spotify_app_broken"
    refused = alice.get(api_path("/library"))
    assert (refused.status_code, refused.json()["error_code"], refused.json()["retryable"]) == (
        401, error_code, False,
    )
    activity = alice.ok("get", "/activity")
    assert activity["activities"] == activity["executions"] == []
    assert alice.ok("get", "/activity/withdrawal")["withdrawal_status"] == "none"

    writes = [call["operation"] for call in fake.calls()[calls_before:] if not call["operation"].startswith("GET ")]
    assert writes == ([fault["operation"]] if broken_reason == "user_not_allowed" else [])
    assert fake.uris(LONG_HAUL) == before
    assert [f["fired"] for f in fake.faults()] == [1]


def test_a_scheduled_shuffle_rides_out_a_rate_limit(alice, fake):
    before = fake.uris(LONG_HAUL)
    schedule_id = _daily_shuffle(alice)
    fake.arm(operation="PUT /playlists/{playlist_id}/items", kind="rate_limit", retry_after=1,
             playlist_id=LONG_HAUL)

    alice.write(f"/schedules/{schedule_id}/run", json=alice.routine_review(schedule_id))

    after = fake.uris(LONG_HAUL)
    assert sorted(after) == sorted(before) and after != before
    assert [f["fired"] for f in fake.faults()] == [1]
    assert _last_run(alice, schedule_id)["status"] == "success"


def test_a_scheduled_shuffle_refused_partway_is_rolled_back(alice, fake):
    """Spotify takes the first 100 tracks, then refuses the next batch for
    quota. The job must put the playlist back as it was, not leave it at 100."""
    before = fake.uris(LONG_HAUL)
    schedule_id = _daily_shuffle(alice)
    fake.arm(operation="POST /playlists/{playlist_id}/items", kind="quota", playlist_id=LONG_HAUL)

    operation = alice.queued(f"/schedules/{schedule_id}/run", json=alice.routine_review(schedule_id))
    assert operation["state"] == "rolled_back", operation
    outcome = operation["result"]
    assert outcome["success"] is False
    assert outcome["operation"]["aggregate_status"] == "partial"
    assert outcome["operation"]["retryable"] is False
    effect = outcome["operation"]["resources"][0]
    assert effect["status"] == "restored"
    assert effect["current_track_uris"] == before
    assert outcome["result"]["execution_id"] == _last_run(alice, schedule_id)["id"]
    assert fake.uris(LONG_HAUL) == before, "the half-written playlist was not restored"
    assert [f["fired"] for f in fake.faults()] == [1]
    assert _last_run(alice, schedule_id)["status"] == "failed_rolled_back"


def test_a_late_write_requires_review_without_guessing_a_restore(alice, fake):
    """A timed-out write can still land; no settled outcome authorizes a guessed rollback."""
    before = fake.uris(LONG_HAUL)
    schedule_id = _daily_shuffle(alice)
    fake.arm(operation="PUT /playlists/{playlist_id}/items", kind="slow",
             playlist_id=LONG_HAUL, delay=33)
    operation = alice.queued(f"/schedules/{schedule_id}/run", json=alice.routine_review(schedule_id))
    assert operation["state"] == "needs_attention", operation
    effect = operation["result"]["operation"]["resources"][0]
    assert effect["status"] == "unknown"
    assert effect["affected_count"] is None
    assert "current_track_uris" not in effect
    expected_prefix = effect["desired_track_uris"][:100]
    deadline = time.monotonic() + 15
    while fake.uris(LONG_HAUL) != expected_prefix and time.monotonic() < deadline:
        time.sleep(.05)
    assert fake.uris(LONG_HAUL) == expected_prefix
    assert fake.uris(LONG_HAUL) != before
    assert _last_run(alice, schedule_id)["status"] == "failed"
    HarnessConfig.assert_safe()
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            journal = connection.execute(text("SELECT journal FROM job_executions WHERE id = :id"),
                                         {"id": operation["id"]}).scalar_one()
        assert [batch["attempts"] for plan in journal["plans"] for batch in plan["batches"]] == [1, 0, 0]
        assert journal["compensation"] == []
    finally:
        engine.dispose()
