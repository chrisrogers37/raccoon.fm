"""A schedule runs only while its workspace's Spotify connection is ok, and from its next slot once a connect fixes it.

Pausing is derived, never stored: admission skips a fire with app_broken, and
the connect that fixes the connection moves each enabled schedule's
eligibility floor, so a slot missed while paused is never made up.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from raccoon.models.db import JobExecution, Schedule, Workspace, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.scheduled_admission import GRACE_SECONDS, admit_scheduled, build_cadence, recoverable_fire
from raccoon.services.user_service import UserService
from tests.workspaces import break_connection, make_workspace

REASONS = ["app_rejected", "access_revoked", "user_not_allowed"]


@pytest.fixture
def schedule(db_app):
    """A daily schedule saved days ago, whose last slot was twenty minutes ago: inside the grace a late fire has."""
    missed = (datetime.now(timezone.utc) - timedelta(minutes=20)).replace(second=0, microsecond=0)
    workspace = make_workspace("owner")
    row = Schedule(
        workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target", algorithm_name="BasicShuffle",
        schedule_type="interval", schedule_value="daily", timezone="UTC", created_at=missed - timedelta(days=2),
    )
    db.session.add(row)
    db.session.commit()
    # Saving stamps the definition as changed now; this one has not changed since it was saved.
    db.session.execute(update(Schedule).where(Schedule.id == row.id).values(definition_changed_at=row.created_at))
    db.session.commit()
    return SimpleNamespace(id=row.id, workspace_id=workspace.id, missed=missed, next=missed + timedelta(days=1))


def current(schedule):
    db.session.expire_all()
    return db.session.get(Schedule, schedule.id)


def connection_of(schedule):
    return db.session.get(Workspace, schedule.workspace_id).spotify_connection


def fire(schedule, due):
    """The scheduler's fire for ``due``, which rechecks the schedule and its floor as every fire does."""
    row = current(schedule)
    return admit_scheduled(OperationRepository(), row.id, build_cadence(row).fingerprint, due, revalidate_due=True)


def late_fire(schedule):
    """The slot a late fire would still run now, if any."""
    row = current(schedule)
    return recoverable_fire(row, build_cadence(row), datetime.now(timezone.utc), grace_seconds=GRACE_SECONDS)


def break_app(schedule, reason):
    break_connection(connection_of(schedule), reason)


def reconnect(schedule):
    """The write a successful connect makes, through the app the connection has."""
    db.session.expire_all()
    connection = connection_of(schedule)
    UserService.connect_spotify(
        db.session.get(Workspace, schedule.workspace_id), {"id": "owner"}, "new-refresh",
        client_id=connection.client_id, expected_version=(connection.client_id, connection.credential_generation),
    )


def set_enabled(schedule, enabled):
    current(schedule).is_enabled = enabled
    db.session.commit()


@pytest.mark.parametrize("state", [*REASONS, "unchecked"])
def test_a_fire_for_a_workspace_whose_app_isnt_ok_is_skipped_with_app_broken(schedule, state):
    if state == "unchecked":
        connection = connection_of(schedule)
        connection.client_id = None
        connection.encrypted_refresh_token = None
        connection.status = "unchecked"
        db.session.commit()
    else:
        break_app(schedule, state)

    result = fire(schedule, schedule.missed)

    assert (result.state, result.code) == ("skipped", "app_broken")
    assert JobExecution.query.count() == 0


@pytest.mark.parametrize("reason", REASONS)
def test_after_a_connect_the_next_slot_runs_and_the_slot_missed_while_paused_never_does(schedule, reason):
    break_app(schedule, reason)
    assert fire(schedule, schedule.missed).code == "app_broken"
    assert late_fire(schedule) == schedule.missed

    reconnect(schedule)

    assert late_fire(schedule) is None
    assert fire(schedule, schedule.missed).code == "eligibility_changed"
    assert fire(schedule, schedule.next).state == "admitted"


def test_a_schedule_disabled_before_the_break_stays_disabled_after_the_fix(schedule):
    set_enabled(schedule, False)
    break_app(schedule, "access_revoked")

    reconnect(schedule)

    assert current(schedule).is_enabled is False
    assert fire(schedule, schedule.next).code == "schedule_disabled"


def test_a_schedule_enabled_while_the_app_is_broken_does_not_run(schedule):
    set_enabled(schedule, False)
    break_app(schedule, "user_not_allowed")

    set_enabled(schedule, True)

    assert fire(schedule, schedule.next).code == "app_broken"
