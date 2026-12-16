"""A broken Spotify app, against the fake: the workspace pauses, and the fix for its reason resumes it.

Spotify refuses the app (the fake's deleted-app mode), the grant (a token
fault) or the account (the app's user list leaves it out), and the run's
client marks the workspace's connection broken. Then /api/session says why
and how many schedules are paused, an ordinary call gets the 401, and the fix
for the reason (a new app then a connect, a connect, or the account added to
the app's list then a connect) lets the workspace act again, its schedules
resumed from the connect.
"""

import pytest
import requests
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from tests.e2e.conftest import FAKE, person_app, pid, wait_for_queued_operations
from tests.paths import api_path
from tests.routine_flow import create_routine

LONG_HAUL = pid("alice-long-haul")


def register(client_id, redirect_url, **options):
    """Register, or register again, an app with the fake, as its owner would on Spotify's dashboard."""
    registered = requests.post(
        f"{FAKE}/_fake/apps", json={"client_id": client_id, "redirect_uris": [redirect_url], **options}, timeout=10
    )
    assert registered.status_code == 201, registered.text


def stored(schedule_id):
    """The schedule's workspace's connection status and when it took it, and the schedule's eligibility floor."""
    HarnessConfig.assert_safe()
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        with engine.connect() as connection:
            return connection.execute(text(
                "SELECT c.status, c.status_changed_at, s.definition_changed_at FROM schedules s"
                " JOIN spotify_connections c ON c.workspace_id = s.workspace_id WHERE s.id = :id"
            ), {"id": schedule_id}).one()
    finally:
        engine.dispose()


@pytest.mark.parametrize("reason", ["app_rejected", "access_revoked", "user_not_allowed"])
def test_a_broken_app_pauses_the_workspace_until_the_fix_for_its_reason(alice, fake, reason):
    schedule_id = create_routine(alice, LONG_HAUL)["id"]
    review = alice.routine_review(schedule_id)
    redirect_url = alice.ok("get", "/session")["setup"]["redirect_url"]
    if reason == "app_rejected":
        assert requests.delete(f"{FAKE}/_fake/apps/{alice.client_id}", timeout=10).status_code == 200
    elif reason == "access_revoked":
        fake.arm(operation="POST /api/token", kind="grant_revoked")
    else:
        register(alice.client_id, redirect_url, allowed_users=["bob"])

    before = fake.uris(LONG_HAUL)
    run = alice.post(api_path(f"/schedules/{schedule_id}/run"), json=review)
    assert run.status_code == 202, run.text
    wait_for_queued_operations()

    setup = alice.ok("get", "/session")["setup"]
    if reason == "access_revoked":
        assert setup["spotify_connected"] is False
        assert alice.ok("get", "/account/status")["connected"] is False
        assert alice.get(api_path("/library")).status_code == 401
        assert fake.uris(LONG_HAUL) == before
        return
    assert (setup["spotify_app"], setup["broken_reason"], setup["enabled_schedule_count"]) == ("broken", reason, 1)
    refused = alice.get(api_path("/library"))
    assert (refused.status_code, refused.json()["error_code"], refused.json()["retryable"]) == (
        401, "spotify_app_broken", False,
    )

    if reason == "app_rejected":
        alice.client_id = person_app("alice-second-app")
        assert alice.save_app(redirect_url).json()["status"] == "unchecked"
        setup = alice.ok("get", "/session")["setup"]
        assert setup["spotify_app_pending"] is True
        assert (setup["spotify_app"], setup["enabled_schedule_count"]) == ("broken", 1)
    elif reason == "user_not_allowed":
        register(alice.client_id, redirect_url)
    session = alice.connect()

    assert (session["setup"]["spotify_app"], session["setup"]["broken_reason"]) == ("ok", None)
    assert alice.get(api_path("/library")).status_code == 200
    status, fixed_at, floor = stored(schedule_id)
    assert (status, floor) == ("ok", fixed_at)
