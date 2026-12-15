"""Exercise the hosted HTTP boundary against the harness's fake-only Spotify and worker."""

import time
from datetime import timedelta

from harness.fake_spotify.store import _ADDED_AT_EPOCH
from tests.e2e.conftest import pid
from tests.e2e.test_live_operation_outcomes import _registration

TARGET = pid("alice-morning-mix")


def test_owner_grant_preview_and_confirm_registers_one_routine_that_survives_revocation(alice, fake, connection):
    call, path = connection
    before = fake.playlist(TARGET)
    ref = call("resolve_playlist", url=f"https://open.spotify.com/playlist/{TARGET}")["playlist_ref"]
    preview = call("preview_playlist_setup", playlist_ref=ref, routine={
        "trigger": {"kind": "weekly", "weekday": "fri", "time": "18:00", "timezone": "America/New_York"},
        "steps": [{"action": "shuffle", "method": "newest_first"}],
    })
    context = f"/playlist/{TARGET}/routines/context"
    assert not alice.ok("get", context)["routines"]
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = call("apply_preview", **decision)
    assert receipt["status"] == "activated"
    assert call("apply_preview", **decision) == receipt
    alice.ok("post", path + "/revoke", json={})
    row, = alice.ok("get", context)["routines"]
    assert row["definition"]["algorithm_name"] == "NewestFirstShuffle"
    assert _registration(row["schedule_id"]) is not None
    assert fake.playlist(TARGET) == before


def test_confirmed_newest_first_moves_real_occurrences_through_worker(alice, fake, connection):
    call, _ = connection
    target = pid("alice-on-repeat")
    before = fake.uris(target)
    assert before[1] == before[6]
    alice.ok("post", f"/workshop/{target}/locks/toggle", json={
        "track_uri": before[1], "position": 1, "added_at": (_ADDED_AT_EPOCH + timedelta(days=1, minutes=1)).isoformat(),
    })
    ref = call("resolve_playlist", url=f"https://open.spotify.com/playlist/{target}")["playlist_ref"]
    preview = call("preview_reorder", playlist_ref=ref)
    assert preview["pinned_positions"] == [2]
    assert preview["position_mapping"] == [10, 2, 9, 8, 7, 6, 5, 4, 3, 1]
    assert fake.uris(target) == before
    decision = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = call("apply_preview", **decision)
    assert receipt["status"] == "accepted"
    assert call("apply_preview", **decision) == receipt
    for _ in range(30):
        status = call("get_operation_status", run_ref=receipt["run_ref"])
        if status["state"] not in ("queued", "running", "compensating"):
            break
        time.sleep(1)
    assert (status["state"], status["effect"]) == ("succeeded", "target_verified")
    assert fake.uris(target) == [before[slot - 1] for slot in preview["position_mapping"]]
    assert call("get_playlist_setup", playlist_ref=ref, pin_position=2)["pin_check"] == "verified"
