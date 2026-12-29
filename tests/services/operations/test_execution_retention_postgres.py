"""Exercise JSON reference lookups and the exact UTC cutoff against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from sqlalchemy import String, cast, event, func, select
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, PlaylistSnapshot
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.retention import cleanup_page, report_page
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import add_owners


@pytest.mark.integration
def test_stale_pinned_revisions_and_restore_parents_survive_expiry(postgres_repository):
    add_owners(postgres_repository.engine, [7])

    engine = postgres_repository.engine
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=90)
    old = cutoff - timedelta(microseconds=1)
    scope = "a" * 32

    def terminal(document, completed_at=old):
        marker = {"state": "succeeded", "done": True}
        journal = {"version": 1, "runtime": {"terminal_finalization": marker}, **document}
        return JobExecution(workspace_id=7, kind="visibility", state="succeeded", status="success",
                            completed_at=completed_at, journal=journal,
                            payload={"history": {"scope": scope}} if "history" in document else None)

    def history(playlist):
        return {"history": {"version": 1, "confirmed": True, "state": "succeeded", "workspace_id": 7, "scope": scope,
                            "entries": {playlist: {"entry": None}}}}

    with Session(engine) as storage, storage.begin():
        captured, staged, parent, at_cutoff = terminal(history("a")), terminal(history("b")), terminal({}), terminal({})
        at_cutoff.completed_at = cutoff
        storage.add_all([captured, staged, parent, at_cutoff])
        storage.flush()
        # A newer valid clear supersedes both old revisions. A pending worker still owns the old IDs.
        storage.add_all([terminal(history("a"), cutoff), terminal(history("b"), cutoff)])
        undo = JobExecution(workspace_id=7, kind="undo", state="running",
                            payload={"history": {"revisions": {"a": captured.id}}},
                            journal={"history": {"entries": {"b": {"parent_revision": staged.id}}}})
        child = JobExecution(workspace_id=7, kind="operation_restore", state="failed", completed_at=old,
                             payload={"command": {"capture": {"operation_id": parent.id}}})
        storage.add_all([undo, child])
        storage.flush()
        undo_id, parent_id, cutoff_id = undo.id, parent.id, at_cutoff.id
        revisions = [captured.id, staged.id]

    before = report_page(engine, as_of=now)
    assert before["protected_by"]["current_or_pending_undo"] >= 2
    assert before["protected_by"]["restoration_parent"] == before["protected_by"]["restoration_child"] == 1
    assert before["current"]["compact"] == 0
    assert cleanup_page(engine, now=now)["compacted"] == 0
    with Session(engine) as storage, storage.begin():
        storage.get(JobExecution, undo_id).state = "failed"
    assert report_page(engine, as_of=now)["current"]["compact"] == 2
    assert cleanup_page(engine, now=now)["compacted"] == 2
    before = report_page(engine, as_of=now)
    assert before["protected_by"]["current_or_pending_undo"] >= 2
    assert before["protected_by"]["restoration_parent"] == before["protected_by"]["restoration_child"] == 1
    assert before["current"]["compact"] == 0
    assert cleanup_page(engine, now=now)["compacted"] == 0
    with Session(engine) as storage:
        assert all(storage.get(JobExecution, revision).journal == {} for revision in revisions)
        assert "runtime" in storage.get(JobExecution, parent_id).journal
        assert "runtime" in storage.get(JobExecution, cutoff_id).journal


@pytest.mark.integration
def test_cleanup_preserves_a_captured_revision_before_admission_insert(postgres_repository):
    add_owners(postgres_repository.engine, [7])

    repo, scope = postgres_repository, "b" * 32
    entry = {"entry": {"states": [["before"], ["after"]], "current_index": 1}}
    journal = {"version": 1, "runtime": {"terminal_finalization": {"state": "succeeded", "done": True}},
               "history": {"version": 1, "confirmed": True, "state": "succeeded", "workspace_id": 7,
                           "scope": scope, "entries": {"target": entry}}}
    with Session(repo.engine) as storage, storage.begin():
        old = JobExecution(workspace_id=7, kind="shuffle", state="succeeded", status="success", journal=journal,
                           payload={"history": {"scope": scope}},
                           completed_at=datetime.now(timezone.utc) - timedelta(days=91))
        storage.add(old)
        storage.flush()
        old_id = old.id
    newer = repo.enqueue(kind="shuffle", workspace_id=7, targets=["target"], payload={"history": {"scope": scope}})
    lease = repo.claim(operation_id=newer.id)
    repo.checkpoint(lease, journal)

    captured, resume = Event(), Event()

    def capture(storage):
        binding = HistoryStore(repo.engine, session=storage).capture(7, scope, ["target"])
        assert binding["revisions"] == {"target": old_id}
        captured.set()
        assert resume.wait(30)
        return ["target"], {"history": binding}

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            repo.enqueue, kind="undo", workspace_id=7, command_factory=capture, intent={"undo": "target"},
        )
        try:
            assert captured.wait(10)
            repo.finish(lease, "succeeded")
            # The successor is visible, but the pending Undo's INSERT has not happened yet.
            during_admission = cleanup_page(repo.engine)
        finally:
            resume.set()
        undo = future.result()
    assert during_admission["compacted"] == 0 and repo.get(old_id).journal == journal
    assert cleanup_page(repo.engine)["compacted"] == 0  # Now the queued reference is visible.
    repo.finish(repo.claim(operation_id=undo.id), "failed")
    assert cleanup_page(repo.engine)["compacted"] == 1


@pytest.mark.integration
def test_report_measures_stored_values_without_locks_or_writes_and_cleanup_rechecks(postgres_repository):
    engine = postgres_repository.engine
    add_owners(engine, [7])
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=90)
    old = cutoff - timedelta(microseconds=1)
    journal = {"version": 1, "runtime": {"terminal_finalization": {"state": "succeeded", "done": True}},
               "plans": [{"batches": [{"state": "acknowledged"}], "before": ["repeated track"] * 1000}]}

    with Session(engine) as storage, storage.begin():
        candidate = JobExecution(workspace_id=7, kind="shuffle", state="succeeded",
                                 status="success", journal=journal, completed_at=old)
        storage.add(candidate)
        for at in (old, cutoff, cutoff + timedelta(microseconds=1)):
            storage.add(JobExecution(workspace_id=7, status="success", completed_at=at))
        storage.flush()
        candidate_id = candidate.id
        length, stored = storage.execute(select(func.octet_length(cast(JobExecution.journal, String)),
                                                 func.pg_column_size(JobExecution.journal))
                                         .where(JobExecution.id == candidate_id)).one()

    def check_read_only(_connection, cursor, statement, *_args):
        assert statement.lstrip().upper().startswith("SELECT")
        assert "FOR UPDATE" not in statement.upper() and "advisory" not in statement
        with cursor.connection.cursor() as probe:
            probe.execute("SHOW transaction_read_only")
            assert probe.fetchone() == ("on",)

    event.listen(engine, "before_cursor_execute", check_read_only)
    try:
        report = report_page(engine, as_of=now)
    finally:
        event.remove(engine, "before_cursor_execute", check_read_only)
    assert report["journal_text_bytes"] == length and report["journal_stored_bytes"] == stored < length
    assert report["current"] == {"compact": 1, "delete_legacy": 1, "protected": 2, "already_compacted": 0}
    assert report["protected_by"] == {"within_retention": 2}

    # The report does not reserve a decision. A new snapshot must prevent compaction.
    with Session(engine) as storage, storage.begin():
        storage.add(PlaylistSnapshot(workspace_id=7, playlist_id="target", playlist_name="Example",
                                     track_count=0, track_uris_json="[]", job_execution_id=candidate_id))
    linked = report_page(engine, as_of=now)
    assert linked["snapshot_linked_durable"]["would_compact"] == 1 and linked["current"]["compact"] == 0
    assert cleanup_page(engine, now=now) == {"examined": 4, "deleted": 1, "compacted": 0, "next_after_id": None}
    assert postgres_repository.get(candidate_id).journal == journal
