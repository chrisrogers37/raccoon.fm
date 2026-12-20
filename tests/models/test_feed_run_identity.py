"""An erased SQLite run link stays unavailable after the next run is inserted."""

from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import JobExecution, Schedule, db
from raccoon.services.activity_feed import lookup_entry
from raccoon.services.scheduler_service import SchedulerService
from tests.workspaces import make_workspace


@pytest.mark.parametrize("enforce_fk", [False, True])
def test_sqlite_upgrade_keeps_snapshots_feed_and_foreign_key_setting(tmp_path, enforce_fk):
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'activity.db'}")
    migration = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations")).get_revision(
        "302000000002",
    ).module
    with engine.begin() as conn:
        conn.exec_driver_sql(f"PRAGMA foreign_keys = {int(enforce_fk)}")
        conn.exec_driver_sql("CREATE TABLE job_executions(id INTEGER PRIMARY KEY, status TEXT NOT NULL)")
        conn.exec_driver_sql("CREATE INDEX ix_jobs_status ON job_executions(status)")
        conn.exec_driver_sql("CREATE INDEX ix_expression ON job_executions(lower(status)) WHERE id > 0")
        conn.exec_driver_sql("CREATE TABLE playlist_snapshots(id INTEGER PRIMARY KEY, "
                             "job_execution_id INTEGER REFERENCES job_executions(id))")
        conn.exec_driver_sql("CREATE TABLE workspace_feed_events(id INTEGER PRIMARY KEY, "
                             "execution_id INTEGER REFERENCES job_executions(id) ON DELETE CASCADE)")
        conn.exec_driver_sql("INSERT INTO job_executions VALUES (41, 'completed')")
        conn.exec_driver_sql("INSERT INTO playlist_snapshots VALUES (11, 41), (12, NULL)")
        conn.exec_driver_sql("INSERT INTO workspace_feed_events VALUES (21, 41), (22, NULL)")
        with Operations.context(MigrationContext.configure(conn)):
            migration.upgrade()
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == int(enforce_fk)
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert conn.exec_driver_sql("SELECT * FROM playlist_snapshots ORDER BY id").all() == [(11, 41), (12, None)]
            feed_rows = conn.exec_driver_sql("SELECT * FROM workspace_feed_events ORDER BY id").all()
            assert feed_rows == [(21, 41), (22, None)]
            assert conn.exec_driver_sql("SELECT * FROM job_executions").one() == (41, "completed")
            assert set(conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type = 'index'").scalars()) == {
                "ix_jobs_status", "ix_expression",
            }
            for table in ("playlist_snapshots", "workspace_feed_events", "job_executions"):
                conn.exec_driver_sql(f"DELETE FROM {table}")
            assert conn.exec_driver_sql("INSERT INTO job_executions(status) VALUES('running')").lastrowid > 41
            migration.downgrade()
            assert conn.exec_driver_sql("SELECT status FROM job_executions").scalar_one() == "running"
    engine.dispose()


def test_schedule_deletion_retires_entry_and_legacy_run_bookmarks_with_sqlite_fks_off(db_app):
    with db_app.app_context():
        assert db.session.execute(sa.text("PRAGMA foreign_keys")).scalar_one() == 0
        workspace = make_workspace()
        schedule = Schedule(workspace_id=workspace.id, job_type="shuffle", target_playlist_id="one")
        db.session.add(schedule)
        db.session.flush()
        old = JobExecution(workspace_id=workspace.id, schedule_id=schedule.id, status="success")
        db.session.add(old)
        db.session.commit()
        owner_id, run_id = workspace.id, old.id
        link_id = lookup_entry(db.session, owner_id, show_spotify=True, run_id=run_id)["id"]
        SchedulerService.delete_schedule(schedule.id, owner_id)
        assert db.session.get(WorkspaceFeedEvent, link_id) is None

        replacement = Schedule(workspace_id=owner_id, job_type="shuffle", target_playlist_id="two")
        db.session.add(replacement)
        db.session.flush()
        fresh = JobExecution(workspace_id=owner_id, schedule_id=replacement.id, status="success")
        db.session.add(fresh)
        db.session.commit()
        assert fresh.id > run_id
        assert lookup_entry(db.session, owner_id, show_spotify=True, run_id=run_id) is None
        assert lookup_entry(db.session, owner_id, show_spotify=True, entry_id=link_id) is None
        assert lookup_entry(db.session, owner_id, show_spotify=True, run_id=fresh.id)["id"] != link_id
