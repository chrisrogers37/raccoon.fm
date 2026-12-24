"""Legacy routine state changes remain available during an execution."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from raccoon.models.db import Schedule, db
from raccoon.services.playlist_lock import playlist_lock
from raccoon.services.scheduler_service import ScheduleBusyError, ScheduleError, SchedulerService
from tests.workspaces import new_workspace


@pytest.fixture
def threaded_app(tmp_path, monkeypatch):
    from config import TestConfig
    from raccoon import create_app

    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'state-lock.db'}")
    app = create_app("testing")
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.engine.dispose()


def test_state_only_update_proceeds_during_execution_but_definition_edit_waits(threaded_app):
    workspace = new_workspace(spotify_id="state-lock-owner")
    db.session.add(workspace)
    db.session.commit()
    schedule = Schedule(
        workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target",
        target_playlist_name="Target", schedule_type="interval", schedule_value="daily",
        algorithm_name="BasicShuffle", is_enabled=True,
    )
    db.session.add(schedule)
    db.session.commit()
    schedule_id, workspace_id = schedule.id, workspace.id

    def mutate(**values):
        with threaded_app.app_context():
            return SchedulerService.update_schedule(schedule_id, workspace_id, **values).is_enabled

    with (
        patch.object(SchedulerService, "_sync_apscheduler_job"),
        patch("raccoon.services.scheduler_service.LOCK_WAIT_S", 0.01),
        playlist_lock("target") as acquired,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        assert acquired
        assert pool.submit(mutate, is_enabled=False).result(timeout=10) is False
        with pytest.raises(ScheduleBusyError) as busy:
            pool.submit(mutate, is_enabled=True, schedule_value="weekly").result(timeout=10)

    db.session.expire_all()
    assert schedule.is_enabled is False
    assert schedule.schedule_value == "daily"
    assert busy.value.public_message == "A routine is using this playlist. Try again."


def test_a_routine_moved_while_its_lock_was_taken_keeps_its_message(threaded_app):
    rows = [SimpleNamespace(target_playlist_id="before"), SimpleNamespace(target_playlist_id="after")]

    with (
        patch.object(SchedulerService, "get_schedule", autospec=True, side_effect=rows),
        pytest.raises(ScheduleError) as moved,
    ):
        SchedulerService.delete_schedule(1, 1)

    assert moved.value.public_message == "Schedule changed while it was being updated. Try again."
