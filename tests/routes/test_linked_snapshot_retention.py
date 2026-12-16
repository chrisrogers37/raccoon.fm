"""Linked Workshop snapshots stay independently restorable after bounded maintenance."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from shuffify.models.db import JobExecution, PlaylistSnapshot, db
from shuffify.models.journal_storage import ARRAY_REF, ARRAY_TABLE
from shuffify.services.operations.retention import cleanup_page, report_page
from tests.routes import test_owner_draft_commit as drafts
from tests.routes.test_agent_routine_run import _dispatch
from tests.routes.test_execution_retention import age, cleanup
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_owner_draft_commit import _confirm, _stage
from tests.routes.test_owner_routines import browser as browser
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_agent_reorder import agent as agent
from tests.services.test_agent_reorder import queued as queued


@pytest.fixture
def db_app(db_app, request):
    if getattr(request, "param", "sqlite") == "postgres":
        app = request.getfixturevalue("postgres_app")
        with app.app_context():
            yield app
    else:
        yield db_app


@pytest.fixture
def one_grant(agent, monkeypatch):
    # Every edit must use the same grant to supersede the same Undo scope.
    access = drafts.target(agent)
    monkeypatch.setattr(drafts, "target", lambda _: access)
    monkeypatch.setattr("shuffify.routes.require_auth", lambda: agent.queued.api)


def moved(agent, position):
    app, token, _, args = _stage(agent, [{"op": "move", "position": position, "to": 1}])
    review, approval = _confirm(app, token, args)
    assert review["move_count"] and not review["resets_add_dates"]
    receipt = call(app, token, "apply_preview", approval)
    assert receipt["ok"], receipt
    operation_id = JobExecution.query.filter_by(state="queued").one().id
    assert _dispatch(agent, operation_id).state == "succeeded"
    return operation_id, receipt, approval, token


@pytest.mark.parametrize("db_app", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)], indirect=True)
def test_linked_verified_move_keeps_dates_replay_and_independent_restore(agent, browser, worker, db_app, one_grant):
    world = agent.queued.world
    original = world.rows()
    key, receipt, approval, token = moved(agent, 5)
    snapshot = PlaylistSnapshot.query.filter_by(job_execution_id=key).one()
    snapshot_id, captured = snapshot.id, snapshot.to_dict()
    age(key)
    assert cleanup(db_app)["compacted"] == 0  # Current Undo is still owned by this entry.
    moved(agent, 3)  # A newer confirmed receipt supersedes it.
    run = {"run_ref": receipt["data"]["run_ref"]}
    before = call(db_app, token, "get_run", run)
    assert before["data"]["effect"] == "target_verified"
    writes = list(world.requests)
    original_run = agent.queued.repository.get(key)
    activity = call(db_app, token, "get_activity", run)
    assert activity["ok"]
    if db.engine.dialect.name == "sqlite":
        # Simulate the reader-compatible array format. Production still writes ordinary JSON.
        document = deepcopy(original_run.journal)
        baseline = document["plans"][0]["baseline"]
        document["version"] = 2
        document[ARRAY_TABLE] = [baseline["track_added_at"]]
        for vector in (baseline, document["resources"]["playlist"]["baseline"]):
            vector["track_added_at"] = {ARRAY_REF: 0}
        db.session.get(JobExecution, key).journal = document
        db.session.commit()
    report = cleanup(db_app, "--report")
    assert report["current"]["compact"] == 1, report["protected_by"]
    assert report["snapshot_move_candidates"]["count"] == 1
    assert 0 < report["snapshot_move_candidates"]["journal_text_bytes"] < report["journal_text_bytes"]
    if db.engine.dialect.name == "postgresql":
        assert report["snapshot_move_candidates"]["journal_stored_bytes"] > 0
        with Session(db.engine) as concurrent, concurrent.begin():
            concurrent.scalar(select(PlaylistSnapshot).where(PlaylistSnapshot.id == snapshot_id).with_for_update())
            assert cleanup_page(db.engine)["compacted"] == 0  # Cannot treat a busy snapshot as absent.
    assert cleanup(db_app)["compacted"] == 1
    assert cleanup(db_app)["compacted"] == 0
    compacted = agent.queued.repository.get(key)
    assert compacted.payload == original_run.payload
    command = compacted.payload["command"]
    assert list(zip(command["baseline_track_uris"], command["baseline_added_at"])) == original
    assert compacted.journal == {k: original_run.journal[k] for k in ("result", "progress", "recovery")}
    assert snapshot.job_execution_id == key and snapshot.to_dict() == captured
    assert call(db_app, token, "get_run", run) == before
    assert call(db_app, token, "get_activity", run) == activity
    assert call(db_app, token, "apply_preview", approval) == receipt
    # The preview receipt is shorter lived. Verify independent durable replay after compaction.
    replayed = agent.queued.repository.enqueue(
        kind=compacted.kind, workspace_id=compacted.workspace_id, request_key=compacted.request_key,
        intent=original_run.payload["intent"], command_factory=lambda _: pytest.fail("recaptured old command"),
    )
    assert replayed.id == key
    assert world.requests == writes

    # Admission captures the snapshot itself. Deleting it afterwards cannot change the queued restore.
    path = f"/api/snapshots/{snapshot_id}/restore"
    headers = {"Idempotency-Key": "restore-independent-snapshot"}
    admitted = browser.post(path, headers=headers)
    assert admitted.status_code == 202, admitted.json
    assert browser.delete(f"/api/snapshots/{snapshot_id}").status_code == 200
    assert _dispatch(agent, admitted.json["operation_id"]).state == "succeeded"
    assert world.uris == [uri for uri, _ in original]
    assert len(world.requests) == len(writes) + 1
    assert browser.post(path, headers=headers).json["operation_id"] == admitted.json["operation_id"]


def test_any_unproven_transfer_or_other_hold_keeps_linked_execution(agent, worker, db_app, one_grant):
    key, _, _, _ = moved(agent, 5)
    moved(agent, 3)
    old = datetime.now(timezone.utc) - timedelta(days=90)
    row = db.session.get(JobExecution, key)
    row.completed_at = old
    snapshot = PlaylistSnapshot.query.filter_by(job_execution_id=key).one()
    snapshot_id = snapshot.id
    before = deepcopy(row.journal)
    payload = deepcopy(row.payload)
    db.session.commit()
    now = old + timedelta(days=90)
    assert cleanup_page(db.engine, now=now)["compacted"] == 0
    after = now + timedelta(microseconds=1)
    assert report_page(db.session.connection(), as_of=after)["current"]["compact"] == 1
    db.session.rollback()

    for path, invalid in (
        (("runtime", "terminal_finalization", "done"), False),
        (("plans", 0, "batches", 0, "state"), "dispatched"),
        (("plans", 0, "kind"), "replace"),
        (("plans", 0, "baseline", "track_added_at"), None),
        (("result", "current_tracks", 0, "added_at"), None),
        (("recovery", "available"), True),
        (("version",), 99),
    ):
        journal = deepcopy(before)
        target = journal
        for field in path[:-1]:
            target = target[field]
        target[path[-1]] = invalid
        row.journal = journal
        db.session.commit()
        assert cleanup_page(db.engine, now=after)["compacted"] == 0, path
        db.session.expire_all()
        assert row.journal == journal
    row.journal = before
    for field, invalid in (("version", True), ("version", 1.0), ("intent", None), ("intent", {}), ("intent", [])):
        row.payload = {**payload, field: invalid}
        # JSON true, 1.0 and 1 compare equal in Python. Force the distinct stored value for this fixture.
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(row, "payload")
        db.session.commit()
        assert cleanup_page(db.engine, now=after)["compacted"] == 0, (field, invalid)
    row.payload = {**payload, "command": {**payload["command"], "baseline_added_at": None}}
    db.session.commit()
    assert cleanup_page(db.engine, now=after)["compacted"] == 0
    row.payload = payload
    snapshot.track_uris_json = "[]"
    db.session.commit()
    assert cleanup_page(db.engine, now=after)["compacted"] == 0
    snapshot.track_uris = payload["command"]["baseline_track_uris"]
    db.session.add(PlaylistSnapshot(workspace_id=row.workspace_id, playlist_id=snapshot.playlist_id,
                                    playlist_name="Other", track_count=0, track_uris_json="[]", job_execution_id=key))
    db.session.commit()
    assert cleanup_page(db.engine, now=after)["compacted"] == 0
    assert db.session.get(PlaylistSnapshot, snapshot_id).job_execution_id == key
    assert agent.queued.repository.get(key).journal == before
