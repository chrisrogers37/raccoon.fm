"""Routines selects the exact scheduled incarnation independently of manual work."""

from datetime import datetime, timedelta, timezone

from raccoon.models.db import DeferredScheduleFire, JobExecution, Schedule, db
from raccoon.services.routine_starter_eligibility import starter_grant
from raccoon.services.routine_starter_progress import starter_card_progress
from raccoon.services.starter_provenance import starter_incarnation
from tests.workspaces import saved_workspace

NOW = datetime(2026, 10, 16, 11, tzinfo=timezone.utc)


def make_starter(workspace):
    schedule = Schedule(
        workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target",
        schedule_type="cron", schedule_value="0 11 * * *", algorithm_name="BasicShuffle",
        created_at=NOW, timezone="UTC", starter_policy_version=1, starter_first_due_at=NOW + timedelta(days=1),
    )
    db.session.add(schedule)
    db.session.flush()
    return schedule


def read_progress(workspace, rows, *, preferred_id=None, grant=None, timing=None):
    registrations = {row.id: {"starter_timing": timing or {"state": "future"}} for row in rows}
    return starter_card_progress(
        db.session, workspace.id, rows, registrations,
        grant=starter_grant(workspace) if grant is None else grant, preferred_id=preferred_id,
    )


def test_first_card_compares_skips_deferred_and_manual_runs(db_app):
    workspace = saved_workspace()
    schedule = make_starter(workspace)
    db.session.commit()
    assert read_progress(workspace, [schedule])[schedule.id] == {
        "state": "waiting", "execution_id": None, "changed_positions": None,
    }
    incarnation = starter_incarnation(schedule.id, schedule.created_at)
    first_slot = schedule.starter_first_due_at
    skipped = JobExecution(
        workspace_id=workspace.id, schedule_id=schedule.id, started_at=first_slot, completed_at=first_slot,
        status="skipped", starter_incarnation=incarnation, starter_outcome_version=1, starter_outcome="skipped",
    )
    manual = JobExecution(
        workspace_id=workspace.id, schedule_id=schedule.id, kind="schedule_run",
        started_at=first_slot + timedelta(days=1), state="succeeded", status="success",
        result_json={"metadata": {"triggered_by": "manual"}},
    )
    db.session.add_all([skipped, manual])
    db.session.commit()
    assert read_progress(workspace, [schedule])[schedule.id] == {
        "state": "skipped", "execution_id": skipped.id, "changed_positions": None,
    }
    due = {"state": "due", "scheduled_for": (first_slot + timedelta(days=1)).isoformat()}
    assert read_progress(workspace, [schedule], timing=due)[schedule.id] == {
        "state": "delayed", "execution_id": skipped.id, "changed_positions": None,
    }
    assert read_progress(workspace, [schedule], timing={
        "state": "due", "scheduled_for": first_slot.isoformat(),
    })[schedule.id]["state"] == "skipped"
    db.session.add(DeferredScheduleFire(
        schedule_id=schedule.id, scheduled_for=first_slot + timedelta(days=2),
        cadence="deferred", blocking_operation_id=manual.id,
    ))
    db.session.commit()
    assert read_progress(workspace, [schedule])[schedule.id] == {
        "state": "delayed", "execution_id": skipped.id, "changed_positions": None,
    }

    proof = JobExecution(
        workspace_id=workspace.id, schedule_id=schedule.id, kind="schedule_run",
        started_at=first_slot + timedelta(days=1), scheduled_for=first_slot + timedelta(days=1),
        completed_at=first_slot + timedelta(days=1, seconds=3), state="succeeded", status="success",
        starter_incarnation=incarnation, starter_outcome_version=1, starter_outcome="verified",
        starter_changed_positions=12,
    )
    db.session.add(proof)
    db.session.commit()
    assert read_progress(workspace, [schedule])[schedule.id] == {
        "state": "verified", "execution_id": proof.id, "changed_positions": 12,
    }
    identity, credential, control = starter_grant(workspace)
    assert read_progress(workspace, [schedule], grant=(identity, credential + 1, control))[schedule.id] == {
        "state": "unavailable", "execution_id": None, "changed_positions": None,
    }


def test_card_lookup_prioritizes_deep_link_within_the_probe_budget(db_app):
    workspace = saved_workspace()
    schedules = [make_starter(workspace) for _ in range(11)]
    db.session.commit()
    progress = read_progress(workspace, schedules, preferred_id=schedules[-1].id)
    assert len(progress) == 10
    assert progress[schedules[-1].id]["state"] == "waiting"
    assert schedules[-2].id not in progress
    assert read_progress(workspace, schedules).get(schedules[-1].id) is None
