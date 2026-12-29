"""Large libraries load only scoped receipts in one bounded query."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, db
from raccoon.services.operations.history import HistoryStore, get_history_scope
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import add_owners, new_workspace


def test_library_history_batches_targets_and_selects_no_full_payload_or_journal(db_app):
    workspace = new_workspace(spotify_id="history-batch-owner")
    db.session.add(workspace)
    db.session.commit()
    workspace_id = workspace.id
    scope = get_history_scope({})
    now = datetime.now(timezone.utc)
    for offset, entries in enumerate((
        {"first": {"entry": {"states": [["old"], ["new"]], "current_index": 1}}},
        {"first": {"entry": None}, "second": {"entry": {"states": [["a"], ["b"]], "current_index": 1}}},
    )):
        db.session.add(JobExecution(kind="shuffle", workspace_id=workspace_id, targets=list(entries), state="succeeded",
                                    status="success", completed_at=now + timedelta(seconds=offset),
                                    payload={"private_large_command": ["private"] * 1000,
                                             "history": {"scope": scope}},
                                    journal={"private_large_baseline": ["private"] * 1000, "history": {
                                        "version": 1, "workspace_id": workspace_id,
                                        "scope": scope, "state": "succeeded",
                                        "confirmed": True, "entries": entries,
                                    }}))
    db.session.commit()
    statements = []
    selected = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)
        selected.extend(_context.compiled.statement.selected_columns.keys())

    event.listen(db.engine, "before_cursor_execute", capture)
    try:
        mapping = HistoryStore().session_for(workspace_id, scope, ["first", "second"] + [f"p-{i}" for i in range(98)],
                                             legacy={"first": {"states": [["stale"]], "current_index": 0}})
    finally:
        event.remove(db.engine, "before_cursor_execute", capture)
    assert len(statements) == 1
    projection = statements[0].split("FROM", 1)[0].lower()
    assert "payload" not in projection
    assert "journal" not in selected and "payload" not in selected
    assert "json_extract" in projection or " -> " in projection
    assert "first" not in mapping["playlist_states"]
    assert mapping["playlist_states"]["second"]["states"] == [["a"], ["b"]]
    assert mapping.revisions["first"] is not None
    assert mapping.revisions["second"] is not None
    assert mapping.revisions["p-0"] is None


def test_the_history_of_a_scope_opens_no_other_journal(db_app):
    """An account's runs pile up. Their journals hold whole playlists, and none of them can hold this receipt."""
    workspace = new_workspace(spotify_id="history-own-journals")
    db.session.add(workspace)
    db.session.commit()
    scope, now = get_history_scope({}), datetime.now(timezone.utc)
    entry = {"states": [["a"], ["b"]], "current_index": 1}
    rows = [JobExecution(kind=kind, workspace_id=workspace.id, targets=["target"], state="succeeded", status="success",
                         completed_at=now + timedelta(minutes=minute), payload=payload, journal=journal)
            for minute, (kind, payload, journal) in enumerate((
                ("shuffle", {"history": {"scope": scope}}, {"history": {
                    "version": 1, "workspace_id": workspace.id, "scope": scope, "state": "succeeded",
                    "confirmed": True, "entries": {"target": {"entry": entry}}}}),
                ("schedule_run", {"command": {}}, {}),
                ("shuffle", {"history": {"scope": get_history_scope({})}}, {}),
            ))]
    db.session.add_all(rows)
    db.session.commit()
    own, *others = [row.id for row in rows]
    # SQLite refuses to read a value out of this. The read passes only if it leaves these journals closed.
    db.session.execute(text("UPDATE job_executions SET journal = '{' WHERE id != :own"), {"own": own})
    db.session.commit()
    mapping = HistoryStore().session_for(workspace.id, scope, ["target"])
    assert (mapping.before["target"], mapping.revisions["target"], len(others)) == (entry, own, 2)


@pytest.mark.integration
def test_postgres_projects_scoped_receipts_without_decoding_full_journals(postgres_repository):
    add_owners(postgres_repository.engine, [1])
    repository = postgres_repository
    store, scope = HistoryStore(repository.engine), get_history_scope({})
    with Session(repository.engine) as session, session.begin():
        row = JobExecution(kind="shuffle", workspace_id=1, targets=["target"], state="succeeded", status="success",
                           completed_at=datetime.now(timezone.utc),
                           payload={"private": "command", "history": {"scope": scope}}, journal={
                               "private": "baseline", "history": {
                                   "version": 1, "workspace_id": 1, "scope": scope,
                                   "state": "succeeded", "confirmed": True,
                                   "entries": {"target": {"entry": {"states": [["a"], ["b"]], "current_index": 1}}},
                               },
                           })
        session.add(row)
        session.flush()
        operation_id = row.id
    mapping = store.session_for(1, scope, ["target"] + [f"p-{index}" for index in range(99)])
    assert mapping["playlist_states"]["target"]["states"] == [["a"], ["b"]]
    assert mapping.revisions["target"] == operation_id
    assert store.session_for(1, get_history_scope({}), ["target"])["playlist_states"] == {}
