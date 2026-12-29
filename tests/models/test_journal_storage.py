"""Compatibility corpus for ordinary, compact and unreadable execution journals."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, db
from raccoon.models.journal_storage import ARRAY_REF, ARRAY_TABLE, JournalStorageError, read_journal
from raccoon.services.operations.history import HistoryStore
from raccoon.services.operations.repository import OperationRepository, public_operation
from raccoon.services.operations.retention import cleanup_page, report_page
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import add_owners

SCOPE = "h" * 32
VECTORS = [["A", "B", "A"], ["2026-01-01", None, "2026-02-02"], [2, 1, 0]]


def fixture_document(*, compact):
    def vector(i):
        return {ARRAY_REF: i} if compact else VECTORS[i].copy()

    before = {"track_uris": vector(0), "track_added_at": vector(1)}
    doc = {
        "version": 2 if compact else 1, "status": "succeeded",
        "resources": {"target": {"baseline": deepcopy(before)}},
        "plans": [{"baseline": before, "intent": {"sources": vector(2)}, "batches": [{"state": "acknowledged"}]}],
        "boundaries": {"accepted": [{"result": {"lock_sources": vector(2)}}]},
        "runtime": {
            "terminal_finalization": {"done": True, "state": "succeeded"},
            "prepared": {"shuffle": {"before": {"target": {"track_uris": VECTORS[0]}}}},
            "local_steps": {"direct.activity.v1": {"id": 5}}, "restoration": {"operation_id": 8},
        },
        "history": {"version": 1, "confirmed": True, "workspace_id": 7, "state": "succeeded", "scope": SCOPE,
                    "entries": {"target": {"entry": None}}},
        "result": {"success": True, "triggered_by": "manual", "execution_id": 5}, "progress": {"batches_done": 1},
    }
    if compact:
        doc[ARRAY_TABLE] = deepcopy(VECTORS)
    return doc


def test_full_read_preserves_order_nulls_and_independently_mutable_copies():
    stored = fixture_document(compact=True)
    expanded = read_journal(stored)
    assert expanded == fixture_document(compact=False)
    expanded["resources"]["target"]["baseline"]["track_uris"].pop()
    assert expanded["plans"][0]["baseline"]["track_uris"] == VECTORS[0]
    assert stored == fixture_document(compact=True)


@pytest.mark.parametrize("document", [None, 0, [], {}, {"version": 2}, {"version": 3}, {"result": {ARRAY_REF: 0}}])
def test_unmarked_json_is_never_interpreted_as_an_envelope(document):
    assert read_journal(document) is document


@pytest.mark.parametrize("damage", [
    lambda doc: doc.update(version=3),
    lambda doc: doc.update(version=2.0),
    lambda doc: doc["runtime"]["terminal_finalization"].update(done=False),
    lambda doc: doc[ARRAY_TABLE].pop(),
    lambda doc: doc[ARRAY_TABLE].append(["unused"]),
    lambda doc: doc[ARRAY_TABLE][0].append({ARRAY_REF: 0}),
    lambda doc: doc[ARRAY_TABLE].__setitem__(0, [False]),
    lambda doc: doc[ARRAY_TABLE].__setitem__(0, ["A", None]),
    lambda doc: doc[ARRAY_TABLE].__setitem__(1, [0, 1]),
    lambda doc: doc[ARRAY_TABLE].__setitem__(2, ["A"]),
    lambda doc: doc["plans"].append({"baseline": {"nested": {"track_uris": {ARRAY_REF: 0}}}}),
    lambda doc: doc[ARRAY_TABLE].append(["x"] * 10_001),
    lambda doc: doc["resources"]["target"]["baseline"]["track_added_at"].update(extra=True),
    lambda doc: doc["plans"][0]["intent"]["sources"].update({ARRAY_REF: True}),
    lambda doc: doc["resources"]["target"]["baseline"]["track_added_at"].update({ARRAY_REF: -1}),
    lambda doc: doc["runtime"]["prepared"].update({"bad": {ARRAY_REF: 0}}),
    lambda doc: doc["history"].update({"bad": {ARRAY_REF: 0}}),
    lambda doc: doc["result"].update({"bad": {ARRAY_REF: 0}}),
    lambda doc: doc["plans"].append([{ARRAY_REF: 0}] * 4097),
    lambda doc: doc["plans"].append(doc),
])
def test_untrusted_references_fail_without_leaking_partial_evidence(damage):
    doc = fixture_document(compact=True)
    damage(doc)
    with pytest.raises(JournalStorageError, match="^Unsupported or damaged execution journal storage.$"):
        read_journal(doc)


@pytest.fixture(params=["sqlite", pytest.param("postgresql", marks=pytest.mark.integration)])
def repo(request):
    if request.param == "postgresql":
        repository = request.getfixturevalue("postgres_repository")
        add_owners(repository.engine, [7])
        yield repository
    else:
        engine = sa.create_engine("sqlite://")
        db.metadata.create_all(engine)
        add_owners(engine, [7])
        yield OperationRepository(engine)
        engine.dispose()


def test_no_migration_drift_or_new_write_encoding(repo):
    engine = repo.engine
    with engine.connect() as connection:
        schema = engine.get_execution_options().get("schema_translate_map", {}).get(None)
        columns = sa.inspect(connection).get_columns("job_executions", schema=schema)
        physical = next(col for col in columns if col["name"] == "journal")
        assert isinstance(physical["type"], sa.JSON)
        column = JobExecution.__table__.c.journal
        assert isinstance(column.type, sa.JSON)
        assert not MigrationContext.configure(connection).impl.compare_type(sa.Column("journal", sa.JSON()), column)
    row = repo.enqueue(workspace_id=7, kind="shuffle", targets=["target"], payload={"history": {"scope": SCOPE}})
    lease = repo.claim(operation_id=row.id)
    ordinary = fixture_document(compact=False)
    repo.checkpoint(lease, ordinary)
    repo.finish(lease, "succeeded")
    with Session(engine) as storage:
        assert storage.scalar(sa.select(sa.type_coerce(JobExecution.journal, sa.JSON()))) == ordinary


def test_replay_and_sql_projections_across_documents(repo):
    options = dict(workspace_id=7, kind="shuffle", request_key="one", targets=["target"],
                   payload={"version": 1, "history": {"scope": SCOPE}})
    ordinary = fixture_document(compact=False)
    compact = fixture_document(compact=True)
    row = repo.enqueue(**options)
    lease = repo.claim(operation_id=row.id)
    repo.checkpoint(lease, ordinary)
    before = public_operation(repo.finish(lease, "succeeded"))
    with Session(repo.engine) as storage, storage.begin():
        storage.execute(sa.update(JobExecution).where(JobExecution.id == row.id).values(journal=compact))
    assert repo.get(row.id).journal == ordinary
    assert public_operation(repo.enqueue(**options)) == before
    assert HistoryStore(repo.engine).capture(7, SCOPE, ["target"])["revisions"] == {"target": row.id}
    with Session(repo.engine) as storage:
        journal = JobExecution.journal
        assert storage.scalar(sa.select(journal)) == ordinary
        assert storage.scalar(sa.select(sa.case((JobExecution.id == 0, None), else_=journal))) == ordinary
        assert storage.scalar(sa.select(sa.type_coerce(journal, sa.JSON()))) == compact
        assert storage.scalar(sa.select(journal["history"])) == ordinary["history"]
        assert storage.scalar(sa.select(journal["result"]["triggered_by"].as_string())) == "manual"
        assert storage.scalar(sa.select(journal["runtime"]["restoration"]["operation_id"].as_integer())) == 8
        assert storage.scalar(sa.select(journal["runtime"]["local_steps"])) == ordinary["runtime"]["local_steps"]
        assert repo.prepared_before_observation(storage, row.id, "shuffle", "target") == {"track_uris": VECTORS[0]}
        assert storage.scalar(sa.select(journal[("runtime", "prepared", "shuffle", "before", "target",
                                                  "track_uris")][1].as_string())) == "B"


def test_mixed_maintenance_preserves_malformed_and_produces_standalone_summary(repo):
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=91)
    compact = fixture_document(compact=True)
    del compact["history"], compact["runtime"]["restoration"]
    damaged = deepcopy(compact)
    damaged[ARRAY_TABLE].clear()
    malformed = deepcopy(compact)
    del malformed[ARRAY_TABLE]
    malformed["version"] = True  # Equality with 1 is insufficient for a version.
    wrong_shape = {"version": 2, ARRAY_TABLE: [["A"]], "runtime": compact["runtime"],
                   "resources": {ARRAY_REF: 0}, "boundaries": {ARRAY_REF: 0}}
    wrong_items = deepcopy(compact)
    wrong_items[ARRAY_TABLE][0] = [None, 1]
    other = [damaged, {"version": 2}, malformed, wrong_shape, wrong_items, {"result": {"success": True}}]
    with Session(repo.engine) as storage, storage.begin():
        for i, document in enumerate([compact, *other], 1):
            storage.add(JobExecution(id=i, workspace_id=7, status="success", kind="shuffle", state="succeeded",
                                     completed_at=old, journal=document))
    with pytest.raises(JournalStorageError):
        repo.get(2)
    if repo.engine.dialect.name == "sqlite":
        with repo.engine.begin() as connection:
            report = report_page(connection, as_of=now)
    else:
        report = report_page(repo.engine, as_of=now)
    assert report["protected_by"] == {"unsupported_journal": 5}
    assert report["current"] == {"delete_legacy": 0, "compact": 1, "protected": 5, "already_compacted": 1}
    assert cleanup_page(repo.engine, now=now)["compacted"] == 1
    assert cleanup_page(repo.engine, now=now)["compacted"] == 0
    with Session(repo.engine) as storage:
        raw = sa.type_coerce(JobExecution.journal, sa.JSON())
        docs = storage.scalars(sa.select(raw).order_by(JobExecution.id)).all()
    assert docs[0] == {"result": compact["result"], "progress": compact["progress"]}
    assert docs[1:] == other
    with pytest.raises(JournalStorageError):
        repo.get(2)


def test_sql_projections_are_plain_json_even_with_reserved_keys(repo):
    nested = {ARRAY_TABLE: [{"any": True}], "version": 2}
    with Session(repo.engine) as storage, storage.begin():
        storage.add(JobExecution(workspace_id=7, journal={"result": nested}, status="success"))
    with Session(repo.engine) as storage:
        assert storage.scalar(sa.select(JobExecution.journal["result"])) == nested
        assert storage.scalar(sa.select(JobExecution.journal)) == {"result": nested}


def test_corruption_cannot_claim_or_replay_a_dispatch(repo):
    options = dict(workspace_id=7, kind="shuffle", request_key="one", targets=["target"], payload={"version": 1})
    row = repo.enqueue(**options)
    damaged = fixture_document(compact=True)
    damaged[ARRAY_TABLE].clear()
    with Session(repo.engine) as storage, storage.begin():
        storage.execute(sa.update(JobExecution).where(JobExecution.id == row.id).values(journal=damaged))
    with pytest.raises(JournalStorageError):
        repo.claim(operation_id=row.id)
    with pytest.raises(JournalStorageError):
        repo.enqueue(**options)
    with Session(repo.engine) as storage:
        assert storage.execute(sa.select(JobExecution.id, JobExecution.state, JobExecution.lease_owner)).one() == (
            row.id, "queued", None,
        )


def test_marked_rows_never_starve_other_workspaces_or_recover_from_an_expired_lease(repo, caplog):
    add_owners(repo.engine, [8])
    compact = fixture_document(compact=True)
    expired = datetime.now(timezone.utc) - timedelta(minutes=1)
    blocked = []
    for i, (state, document) in enumerate((("queued", {ARRAY_TABLE: None}), ("queued", compact),
                                           ("running", compact), ("compensating", {ARRAY_TABLE: []}))):
        row = repo.enqueue(workspace_id=7, kind="shuffle", targets=[f"target-{i}"], payload={})
        blocked.append(row.id)
        with Session(repo.engine) as storage, storage.begin():
            storage.execute(sa.update(JobExecution).where(JobExecution.id == row.id).values(
                state=state, journal=document, lease_expires_at=expired if state != "queued" else None,
            ))
    healthy = repo.enqueue(workspace_id=8, kind="shuffle", targets=["healthy"], payload={})
    assert repo.claim().operation_id == healthy.id
    assert "journal" in caplog.text.lower()
    for operation_id in blocked:
        with pytest.raises(JournalStorageError):
            repo.claim(operation_id=operation_id)
    assert repo.claim() is None
    assert repo.next_ready_at() == repo.get(healthy.id).lease_expires_at
    with Session(repo.engine) as storage:
        rows = storage.execute(sa.select(JobExecution.lease_owner, JobExecution.last_claimed_at).where(
            JobExecution.id.in_(blocked),
        )).all()
        assert rows == [(None, None)] * len(blocked)


def test_worker_dispatches_only_the_unrelated_healthy_command(db_app):
    from tests.services.operations.test_worker import worker
    from tests.workspaces import new_workspace

    first, second = new_workspace("damaged"), new_workspace("healthy")
    db.session.add_all([first, second])
    db.session.commit()
    repo = OperationRepository()
    invalid, valid = fixture_document(compact=True), fixture_document(compact=True)
    invalid[ARRAY_TABLE].clear()
    for i, stored in enumerate((invalid, valid)):
        queued = repo.enqueue(workspace_id=first.id, kind="example", targets=[f"private-{i}"], payload={})
        db.session.get(JobExecution, queued.id).journal = stored
        db.session.commit()
    ready = repo.enqueue(workspace_id=second.id, kind="example", targets=["healthy"], payload={})
    calls = []

    def execute(runtime):
        calls.append(runtime.operation.id)
        return {"success": True}

    runner = worker(db_app, repo, {"example": execute})
    assert runner.run_once() is True
    assert runner.run_once() is False
    assert calls == [ready.id] and repo.get(ready.id).state == "succeeded"
