"""Exercise maintenance through Flask CLI, followed by the normal restore, Undo and replay paths."""

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event

from raccoon.models.db import JobExecution, PlaylistSnapshot, Schedule, WorkspaceSettings, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from tests.mutable_spotify import uri
from tests.queued_operations import post_and_run, run_operation
from tests.routes.test_operation_restore_routes import client
from tests.routes.test_storage_limits import accounts as accounts
from tests.services.operations.test_restore_command import restoration as restoration
from tests.services.operations.test_routine_commands import routine as routine
from tests.services.operations.test_scheduler_recovery import runtime
from tests.services.operations.test_scheduler_recovery import scheduler_clock as scheduler_clock

OLD = datetime.now(timezone.utc) - timedelta(days=91)
RECENT = OLD + timedelta(days=2)


@pytest.fixture
def file_database(tmp_path, monkeypatch):
    # Only for the test that runs the scheduler, whose threads need separate transactions.
    # The others stay in memory, where a second connection could roll back the caller's transaction.
    from config import TestConfig

    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'scheduler.db'}")


def cleanup(app, *args):
    result = app.test_cli_runner().invoke(args=["prune-executions", *args])
    assert result.exit_code == 0, result.output or repr(result.exception)
    db.session.expire_all()
    return json.loads(result.output)


def age(*ids):
    JobExecution.query.filter(JobExecution.id.in_(ids)).update({"completed_at": OLD}, synchronize_session=False)
    db.session.commit()


def test_bounded_cleanup_cutoff_cursor_snapshot_and_unsettled_evidence(accounts):
    owner, alice, _, _ = accounts
    app = alice.application
    original = {"runtime": {"terminal_finalization": {"state": "succeeded", "done": True}},
                "plans": [{"batches": [{"state": "acknowledged"}]}], "result": {"success": True}}

    def execution(**values):
        defaults = {"workspace_id": owner, "kind": "visibility", "state": "succeeded", "status": "success",
                    "completed_at": OLD, "journal": deepcopy(original), "payload": {"command": {}}}
        return JobExecution(**(defaults | values))

    old = execution()
    recent = execution(completed_at=RECENT)
    legacy = JobExecution(workspace_id=owner, status="success", completed_at=OLD)
    linked = execution()
    running = execution(state="compensating")
    attention = execution(state="needs_attention")
    unknown = execution(journal={"plans": [{"batches": [{"state": "dispatched"}]}]})
    pending = execution(journal={"runtime": {"terminal_finalization": {"state": "succeeded", "done": False}}})
    malformed = execution(journal={**original, "plans": [{"batches": [{"state": {}}]}]})
    unfinished = execution(completed_at=None)
    legacy_pending = JobExecution(workspace_id=owner, status="running", completed_at=OLD)
    fixtures = [old, recent, legacy, linked, running, attention, unknown, pending,
                unfinished, legacy_pending, malformed]
    db.session.add_all(fixtures)
    db.session.flush()
    old_id, recent_id, legacy_id = (row.id for row in fixtures[:3])
    snapshot = PlaylistSnapshot(workspace_id=owner, playlist_id="linked", playlist_name="Linked", track_count=0,
                                track_uris_json="[]", job_execution_id=linked.id)
    db.session.add(snapshot)
    db.session.commit()

    report = cleanup(app, "--report")
    assert report["current"] == {"compact": 1, "delete_legacy": 1, "protected": 9, "already_compacted": 0}
    assert report["protected_by"]["ambiguous_dispatch"] == 2
    # Unknown dispatch has no decision, pending is unfinished and two markers disagree with the stored state.
    assert report["protected_by"]["incomplete_finalization"] == 4
    assert report["protected_by"]["needs_attention"] == 1
    assert report["protected_by"]["unfinished"] == report["protected_by"]["within_retention"] == 1
    assert report["snapshot_linked_durable"]["would_compact"] == 1
    first = cleanup(app, "--limit", "2")
    assert first == {"examined": 2, "compacted": 1, "deleted": 0, "next_after_id": recent_id}
    assert db.session.get(JobExecution, legacy_id) is not None
    assert cleanup(app, "--after-id", str(recent_id)) == {
        "examined": 9, "compacted": 0, "deleted": 1, "next_after_id": None,
    }
    assert db.session.get(JobExecution, legacy_id) is None
    assert db.session.get(JobExecution, old_id).journal == {"result": {"success": True}}
    assert old.payload == {}
    for row in (recent, linked, running, attention, unfinished):
        assert row.journal == original
    assert snapshot.job_execution_id == linked.id
    assert unknown.journal["plans"][0]["batches"][0]["state"] == "dispatched"
    assert pending.journal["runtime"]["terminal_finalization"]["done"] is False
    assert legacy_pending.status == "running" and malformed.journal["plans"][0]["batches"] == [{"state": {}}]
    assert cleanup(app) == {"examined": 10, "compacted": 0, "deleted": 0, "next_after_id": None}


def test_pending_undo_and_snapshot_restore_replay_survive_compaction(accounts):
    owner, alice, _, spotify = accounts
    settings = WorkspaceSettings.query.filter_by(workspace_id=owner).one()
    settings.auto_snapshot_enabled = False
    snapshot = PlaylistSnapshot(workspace_id=owner, playlist_id="target", playlist_name="Target", track_count=1)
    snapshot.track_uris = [uri(3)]
    db.session.add(snapshot)
    db.session.commit()
    path = f"/api/snapshots/{snapshot.id}/restore"
    headers = {"Idempotency-Key": "restore-snapshot"}
    restored = post_and_run(alice, spotify, path, headers=headers)
    assert restored.operation["state"] == "succeeded"
    op_id = restored.operation["id"]
    age(op_id)
    before = OperationRepository().get(op_id)
    assert alice.delete(f"/api/snapshots/{snapshot.id}").status_code == 200
    assert cleanup(alice.application)["compacted"] == 0  # latest confirmed history for this browser scope
    assert cleanup(alice.application, "--report")["protected_by"]["current_or_pending_undo"] == 1
    undo = alice.post("/api/undo/target")
    assert undo.status_code == 202
    assert cleanup(alice.application)["compacted"] == 0
    assert OperationRepository().get(op_id).journal == before.journal
    assert run_operation(alice, spotify, undo.json["operation_id"], undo).operation["state"] == "succeeded"
    assert cleanup(alice.application)["compacted"] == 1  # Undo now owns the confirmed entry
    assert "plans" not in OperationRepository().get(op_id).journal
    assert cleanup(alice.application)["compacted"] == 0
    replay = post_and_run(alice, spotify, path, headers=headers)
    assert replay.operation == alice.get(restored.accepted.headers["Location"]).json["operation"]
    assert replay.operation["id"] == op_id and replay.get_json() == restored.get_json()
    changed = alice.post("/api/snapshots/999/restore", headers=headers)
    assert changed.status_code == 409 and changed.json["error_code"] == "request_key_conflict"
    assert spotify.writes == [("update", "target", [uri(3)]), ("update", "target", [uri(2)])]


def test_review_restore_and_child_replay_after_cleanup(restoration, sample_token, monkeypatch):
    browser = client(restoration, sample_token)
    base = f"/api/operations/{restoration.parent_id}"
    age(restoration.parent_id)
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: restoration.factory(restoration.workspace))
    assert cleanup(restoration.app)["compacted"] == 0
    reviewed = browser.get(base + "/restore-context").json["context"]["reviewed"]
    options = {"json": {"reviewed": reviewed}, "headers": {"Idempotency-Key": "reviewed-child"}}
    accepted = browser.post(base + "/restore", **options)
    assert accepted.status_code == 202
    assert cleanup(restoration.app)["compacted"] == 0
    child_id = accepted.json["operation_id"]
    report = cleanup(restoration.app, "--report")
    assert report["protected_by"]["restoration_parent"] == report["protected_by"]["restoration_child"] == 1
    done, row = restoration.run_restore(restoration.repository.get(child_id))
    assert done and row.state == "succeeded"
    age(child_id)
    parent = restoration.repository.get(restoration.parent_id)
    assert cleanup(restoration.app)["compacted"] == 0
    assert restoration.repository.get(child_id).journal == row.journal
    assert restoration.repository.get(parent.id).journal == parent.journal
    assert browser.get(base).json["operation"]["recovery"]["resolved_operation_id"] == child_id
    replay = browser.post(base + "/restore", **options)
    assert replay.status_code == 202 and replay.json["operation_id"] == child_id
    assert len(restoration.world.writes) == 1


def test_compacted_scheduled_fire_replays_after_pause(routine):
    schedule = Schedule(workspace_id=routine.workspace.id, job_type="shuffle", target_playlist_id="target",
                        algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", timezone="UTC")
    db.session.add_all([schedule, WorkspaceSettings(workspace_id=routine.workspace.id, auto_snapshot_enabled=False)])
    db.session.commit()
    args = (routine.repository, schedule.id, build_cadence(schedule).fingerprint, OLD)
    fire = admit_scheduled(*args)
    row = routine.run(routine.repository.get(fire.operation_id))
    assert row.state == "succeeded" and "plans" in row.journal
    schedule.is_enabled = False
    db.session.commit()
    age(row.id)
    assert cleanup(routine.app)["compacted"] == 1
    assert "plans" not in routine.repository.get(row.id).journal
    assert admit_scheduled(*args).operation_id == row.id
    assert JobExecution.query.count() == len(routine.world.writes) == 1


def test_cleanup_keeps_exact_first_skip_for_cold_starter_registration(file_database, accounts, scheduler_clock):
    owner, alice, _, _ = accounts
    app = alice.application
    due = OLD.replace(second=0, microsecond=0)
    schedule = Schedule(
        workspace_id=owner, job_type="shuffle", algorithm_name="BasicShuffle", target_playlist_id="target",
        schedule_type="cron", schedule_value=f"{due.minute} {due.hour} * * *", timezone="UTC",
        starter_policy_version=1, starter_first_due_at=due,
        created_at=due - timedelta(hours=1), definition_changed_at=due - timedelta(hours=1),
    )
    db.session.add(schedule)
    db.session.flush()
    skip = JobExecution(
        workspace_id=owner, schedule_id=schedule.id, started_at=due, completed_at=OLD,
        status="skipped", result_json={"schedule_skip_code": "busy"},
    )
    db.session.add(skip)
    db.session.commit()
    schedule_id, skip_id = schedule.id, skip.id
    assert cleanup(app, "--report")["protected_by"] == {"starter_proof": 1}
    assert cleanup(app)["deleted"] == 0
    with runtime(app, OperationRepository(), scheduler_clock) as worker:
        assert worker.ready.wait(10)
        registration = worker.registration_snapshot([schedule_id])["registrations"][str(schedule_id)]
        assert registration["starter_timing"] == {"state": "missed", "scheduled_for": due.isoformat()}
    assert JobExecution.query.one().id == skip_id
    assert JobExecution.query.one().result_json["schedule_skip_code"] == "busy"
    schedule.starter_policy_version = schedule.starter_first_due_at = None
    db.session.commit()
    assert cleanup(app)["deleted"] == 1


def test_report_is_read_only_and_counts_overlapping_holds_without_identifiers(accounts):
    owner, alice, _, spotify = accounts
    app = alice.application
    marker = {"state": "succeeded", "done": True}
    journal = {"version": 1, "runtime": {"terminal_finalization": marker}, "result": {"private": "track-secret"}}

    def settled(**changes):
        defaults = {"workspace_id": owner, "kind": "visibility", "state": "succeeded", "status": "success",
                    "completed_at": OLD, "journal": journal, "payload": {"command": "payload-secret"}}
        return JobExecution(**(defaults | changes))

    legacy = JobExecution(workspace_id=owner, status="success", completed_at=OLD)
    linked = settled()
    recovery = settled(journal={**journal, "recovery": {"available": True}})
    unknown = settled(journal={**journal, "version": 9})
    compacted = settled(journal={"result": {}}, payload={})
    leased = settled(lease_owner="worker-secret")
    held = settled()
    db.session.add_all([legacy, linked, recovery, unknown, compacted, leased, held])
    db.session.flush()
    for row in (legacy, linked, recovery, held):
        db.session.add(PlaylistSnapshot(workspace_id=owner, playlist_id="playlist-secret", playlist_name="Secret",
                                        track_count=0, track_uris_json="[]", job_execution_id=row.id))
    child = settled(kind="operation_restore", state="running", completed_at=None,
                    payload={"command": {"capture": {"operation_id": held.id}}})
    db.session.add(child)
    db.session.commit()

    statements = []

    def observe(_connection, _cursor, statement, *_args):
        statements.append(statement.strip().upper())

    event.listen(db.engine, "before_cursor_execute", observe)
    try:
        report = cleanup(app, "--report")
    finally:
        event.remove(db.engine, "before_cursor_execute", observe)
    assert statements[0].startswith("SAVEPOINT ") and statements[-1].startswith("RELEASE SAVEPOINT ")
    assert all(statement.startswith("SELECT") for statement in statements[1:-1])
    assert all("FOR UPDATE" not in statement for statement in statements)
    # IDs, snapshot references, restore references and streamed rows. No per-execution reference round trips.
    assert sum(statement.startswith("SELECT") for statement in statements) == 4
    assert "secret" not in json.dumps(report).lower()
    assert report["examined"] == sum(report["current"].values()) == 8
    assert report["legacy"] == report["current"]["already_compacted"] == 1
    assert report["current"]["protected"] == 7
    assert report["protected_by"]["snapshot"] == 4
    for reason in ("open_recovery", "restoration_parent", "restoration_child", "unsupported_journal", "leased"):
        assert report["protected_by"][reason] == 1
    assert report["snapshot_linked_durable"] == {"would_compact": 1, "other_holds": 2, "already_compacted": 0}
    assert report["journal_text_bytes"] > 0 and report["journal_stored_bytes"] is None
    assert report["locks_checked"] is report["date_transfer_checked"] is False
    assert cleanup(app) == {"examined": 8, "compacted": 0, "deleted": 0, "next_after_id": None}
    assert unknown.journal["version"] == 9 and linked.journal == journal
    assert spotify.writes == []


def test_snapshot_link_short_circuits_restore_queries_in_writer(accounts):
    owner, alice, _, _ = accounts
    for index in range(3):
        row = JobExecution(workspace_id=owner, status="success", completed_at=OLD)
        db.session.add(row)
        db.session.flush()
        db.session.add(PlaylistSnapshot(workspace_id=owner, playlist_id=f"p{index}", playlist_name="Linked",
                                        track_count=0, track_uris_json="[]", job_execution_id=row.id))
    db.session.commit()
    reads = []

    def observe(_connection, _cursor, statement, *_args):
        if "SELECT" in statement:
            reads.append(statement.lower())

    event.listen(db.engine, "before_cursor_execute", observe)
    try:
        assert cleanup(alice.application)["deleted"] == 0
    finally:
        event.remove(db.engine, "before_cursor_execute", observe)
    assert sum("from playlist_snapshots" in query for query in reads) == 3
    assert all("json_extract" not in query for query in reads)


def test_report_never_rolls_back_an_open_workspace_transaction(accounts):
    owner, alice, _, _ = accounts
    row = JobExecution(workspace_id=owner, status="success", completed_at=OLD)
    db.session.add(row)
    db.session.flush()
    key = row.id
    connection = db.session.connection().connection.driver_connection
    assert connection.in_transaction
    assert cleanup(alice.application, "--report")["current"]["delete_legacy"] == 1
    assert connection.in_transaction
    assert db.session.get(JobExecution, key) is not None
    db.session.rollback()
    assert db.session.get(JobExecution, key) is None


def test_report_freezes_age_only_and_rejects_bad_options_before_cleanup(accounts):
    owner, alice, _, _ = accounts
    app = alice.application
    cutoff = OLD.replace(microsecond=1000)
    as_of = cutoff + timedelta(days=90)
    rows = [JobExecution(workspace_id=owner, status="success", completed_at=cutoff + timedelta(microseconds=offset))
            for offset in (-1, 0, 1)]
    db.session.add_all(rows)
    db.session.commit()

    invalid = app.test_cli_runner().invoke(args=["prune-executions", "--report", "--after-id", str(2**63)])
    assert invalid.exit_code == 2 and "--after-id" in invalid.output
    for options in (["--as-of", as_of.isoformat()], ["--report", "--as-of", "2026-12-14T01:00:00"],
                    ["--report", "--as-of", "0001-01-01T00:00:00Z"], ["--report", "--limit", "101"]):
        result = app.test_cli_runner().invoke(args=["prune-executions", *options])
        assert result.exit_code == 2, result.output
    first = cleanup(app, "--report", "--limit", "2", "--as-of",
                    as_of.astimezone(timezone(timedelta(hours=-5))).isoformat())
    assert first["as_of"] == as_of.isoformat()
    assert first["cutoff"] == cutoff.isoformat()
    assert first["current"]["delete_legacy"] == first["protected_by"]["within_retention"] == 1
    assert first["examined"] == 2 and first["next_after_id"] == rows[1].id
    last = cleanup(app, "--report", "--as-of", first["as_of"], "--after-id", str(first["next_after_id"]))
    assert last["examined"] == last["protected_by"]["within_retention"] == 1
    assert last["next_after_id"] is None
    assert JobExecution.query.count() == 3
