"""Batched latest execution reads for exact routine management cards."""

from datetime import datetime, timedelta, timezone

from raccoon.models.db import JobExecution, Schedule, db
from raccoon.services.scheduler_service import SchedulerService
from tests.workspaces import new_workspace


def test_latest_executions_are_owned_scoped_and_tiebroken_by_id(db_app):
    owner, other = new_workspace(spotify_id="results-owner"), new_workspace(spotify_id="results-other")
    db.session.add_all([owner, other])
    db.session.flush()

    def routine(workspace, target):
        row = Schedule(
            workspace_id=workspace.id, job_type="shuffle", target_playlist_id=target,
            target_playlist_name=target, schedule_type="interval", schedule_value="daily",
        )
        db.session.add(row)
        db.session.flush()
        return row

    a, no_run, elsewhere, foreign = (
        routine(owner, "target"), routine(owner, "target"),
        routine(owner, "elsewhere"), routine(other, "target"),
    )
    now = datetime.now(timezone.utc)
    old = JobExecution(workspace_id=owner.id, schedule_id=a.id, started_at=now - timedelta(days=1), status="success")
    tie_one = JobExecution(workspace_id=owner.id, schedule_id=a.id, started_at=now, status="failed")
    tie_two = JobExecution(workspace_id=owner.id, schedule_id=a.id, started_at=now, status="success")
    db.session.add_all([
        old, tie_one, tie_two,
        JobExecution(workspace_id=owner.id, schedule_id=elsewhere.id, started_at=now, status="success"),
        JobExecution(workspace_id=other.id, schedule_id=foreign.id, started_at=now, status="success"),
    ])
    db.session.commit()

    scoped = SchedulerService.get_latest_executions(owner.id, "target")
    assert set(scoped) == {a.id, no_run.id}
    assert scoped[a.id]["id"] == tie_two.id
    assert scoped[no_run.id] is None
    assert set(SchedulerService.get_latest_executions(owner.id)) == {a.id, no_run.id, elsewhere.id}
