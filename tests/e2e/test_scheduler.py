"""The worker's memory scheduler admits a durable routine at its due minute.

The real API creates the definition, PostgreSQL notifies the worker, and the
worker refreshes the stored login credentials before changing the local fake.
"""

import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.e2e.conftest import pid
from tests.routine_flow import create_routine

LONG_HAUL = pid("alice-long-haul")
# Allow time to register the hourly slot and finish the isolated shuffle.
FIRE_WITHIN = 120


@pytest.mark.parametrize("target,exact", [(LONG_HAUL, False), (pid("alice-morning-mix"), True)])
def test_a_scheduled_shuffle_fires_and_reorders_the_playlist(alice, fake, target, exact):
    def dated_rows():
        state = alice.ok("get", f"/api/workshop/{target}/current-state")
        return list(zip(state["current_track_uris"], (t["added_at"] for t in state["current_tracks"]), strict=True))

    before = fake.uris(target)
    if exact:
        original = dated_rows()
        assert len(original) == 40 and all(date for _, date in original)
    options = {"algorithm_name": "NewestFirstShuffle", "algorithm_params": {"jitter": 1}} if exact else {}
    minute = (datetime.now(timezone.utc) + timedelta(seconds=90)).minute
    schedule = create_routine(alice, target, **options, timing={
        "kind": "advanced", "expression": f"{minute} * * * *", "timezone": "UTC",
    })
    try:
        deadline = time.monotonic() + FIRE_WITHIN
        history = []
        while not (history and history[0]["completed_at"]) and time.monotonic() < deadline:
            time.sleep(2)
            history = alice.ok("get", f"/schedules/{schedule['id']}/history")["history"]
        assert history and history[0]["completed_at"], f"the schedule did not fire and finish within {FIRE_WITHIN}s"
        assert history[0]["status"] == "success", history[0]
        operation = alice.ok("get", f"/operations/{history[0]['id']}")["operation"]
        assert operation["kind"] == "schedule_run" and operation["state"] == "succeeded"
        assert operation["result"]["execution_id"] == history[0]["id"]
        assert operation["result"]["triggered_by"] == "scheduler"
    finally:
        # The committed deletion notifies the worker before the next harness reset.
        alice.delete_routine(schedule['id'])

    after = fake.uris(target)
    if exact:
        assert len(history) == 1 and after == before[::-1]
        assert dated_rows() == original[::-1]
    assert sorted(after) == sorted(before) and after != before
