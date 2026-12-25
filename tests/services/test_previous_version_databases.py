"""The choice of a saved version reads a run's JSON records. SQLite and PostgreSQL look them up differently."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from raccoon.enums import SnapshotType
from raccoon.models.db import JobExecution, PlaylistSnapshot, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.playlist_snapshot_service import PlaylistSnapshotService
from tests.routes.test_spotify_app import backend_app as backend_app
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import new_workspace

COLLECT, DRIP, SHUFFLE, ROTATE = (f"routine.{step}.snapshots.v1" for step in ("raid", "drip", "shuffle", "rotate"))


@pytest.fixture
def workspace(backend_app):
    with backend_app.app_context():
        row = new_workspace(spotify_id="owner", display_name="Owner")
        db.session.add(row)
        db.session.commit()
        yield row


def saved(workspace, playlist, kind, *, run=None, age=0):
    row = PlaylistSnapshot(
        workspace_id=workspace.id, playlist_id=playlist, playlist_name=playlist, snapshot_type=kind,
        job_execution_id=run and run.id, created_at=datetime.now(timezone.utc) - timedelta(days=age),
    )
    row.track_uris = ["spotify:track:one"]
    db.session.add(row)
    db.session.commit()
    return row


def ran(workspace, *steps, kind="schedule_run"):
    """A finished run. Each step names the playlist it wrote, its receipt and what that says was stored."""
    row = JobExecution(
        workspace_id=workspace.id, kind=kind, targets=["inbox", "target"], state="succeeded", status="success",
        completed_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        payload={"command": {"playlist_id": "target"}},
        journal={
            "plans": [{"kind": "add", "resource": playlist, "batches": [{"state": "acknowledged"}]}
                      for playlist, _, _ in steps],
            "boundaries": {"accepted": [{"start": number, "end": number + 1, "local_steps": [name]}
                                        for number, (_, name, _) in enumerate(steps)]},
            "runtime": {"local_steps": {name: receipt for _, name, receipt in steps}},
        },
    )
    db.session.add(row)
    db.session.commit()
    return row


def unsaved_change_since(snapshot):
    return OperationRepository().changed_without_snapshot(snapshot, storage=db.session)


def test_a_runs_records_decide_what_is_offered_and_what_is_said(workspace):
    """Collect filled an empty Inbox, which is not saved, and Drip then took from it."""
    inbox, target = (saved(workspace, name, SnapshotType.AUTO_PRE_DRIP, age=1) for name in ("inbox", "target"))
    run = ran(workspace, ("inbox", COLLECT, [{"playlist_id": "target"}, None]),
              ("inbox", DRIP, [{"playlist_id": "inbox"}]))
    # Collect saved the playlist it collects for as well, which it leaves as it is.
    saved(workspace, "target", SnapshotType.AUTO_PRE_RAID, run=run)
    saved(workspace, "inbox", SnapshotType.AUTO_PRE_DRIP, run=run)
    assert PlaylistSnapshotService.previous_versions(workspace.id) == {"target": target.id}
    assert unsaved_change_since(inbox) and not unsaved_change_since(target)


@pytest.mark.parametrize("later", [False, True])
def test_only_steps_after_the_one_that_saved_the_version_count(workspace, later):
    """Drip filled an empty playlist, which is not saved. Shuffle then saved it."""
    version = saved(workspace, "target", SnapshotType.AUTO_PRE_SHUFFLE)
    steps = [("target", DRIP, [None]), ("target", SHUFFLE, [{"id": version.id, "playlist_id": "target"}])]
    ran(workspace, *steps, *[("target", ROTATE, [{"status": "failed"}])] * later)
    assert unsaved_change_since(version) is later


@pytest.mark.parametrize("quiet, expected, read", [(0, True, 1), (9, True, 10), (10, False, 10)])
def test_the_newest_records_are_read_one_at_a_time_until_one_proves_the_change(workspace, quiet, expected, read):
    version = saved(workspace, "target", SnapshotType.AUTO_PRE_SHUFFLE)
    ran(workspace, ("target", DRIP, [None]))
    for _ in range(quiet):
        ran(workspace)
    ran(workspace, kind="visibility")
    reads = []

    def record(_connection, _cursor, statement, *_):
        if "job_executions.journal" in statement:
            reads.append(statement)

    event.listen(db.engine, "before_cursor_execute", record)
    try:
        assert unsaved_change_since(version) is expected
    finally:
        event.remove(db.engine, "before_cursor_execute", record)
    assert len(reads) == read
