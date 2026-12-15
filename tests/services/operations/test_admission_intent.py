"""Keyed retries reuse frozen commands before local source or history reads."""

from datetime import datetime, timezone
from hashlib import sha256

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session, joinedload

from shuffify.enums import ConnectionStatus
from shuffify.models.db import JobExecution, SpotifyConnection, User, Workspace, db
from shuffify.models.workspace_control import WorkspaceControl
from shuffify.services.operations.repository import OperationRepository, RequestKeyConflict
from shuffify.services.workshop_request_status import (
    REQUEST_PROOF_FIELD,
    build_request_proof,
    lookup_request_status,
)
from tests.workspaces import add_owners, make_workspace


@pytest.fixture
def repository(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'intent.sqlite'}")
    db.metadata.create_all(engine)
    add_owners(engine, [1])
    yield OperationRepository(engine)
    engine.dispose()


def test_intent_replay_does_not_recapture_volatile_command_facts(repository):
    calls = []

    def capture(_session):
        calls.append(True)
        return ["target"], {"version": 1, "command": {"saved": "original"}, "history": {"revision": None}}

    accepted = repository.enqueue(kind="snapshot_restore", workspace_id=1, intent={"snapshot_id": 7},
                                  command_factory=capture, request_key="retry")
    lease = repository.claim(operation_id=accepted.id)
    repository.finish(lease, "succeeded")
    replayed = repository.enqueue(kind="snapshot_restore", workspace_id=1, intent={"snapshot_id": 7},
                                  command_factory=lambda _session: pytest.fail("The source could have been deleted"),
                                  request_key="retry")
    assert replayed.id == accepted.id
    assert replayed.payload["command"] == {"saved": "original"}
    assert calls == [True]


@pytest.mark.parametrize("intent", [{"snapshot_id": 8}, {"snapshot_id": True}, {"snapshot_id": 7.0}])
def test_intent_key_rejects_changed_request_before_factory(repository, intent):
    repository.enqueue(kind="snapshot_restore", workspace_id=1, intent={"snapshot_id": 7},
                       command_factory=lambda _session: (["target"], {"version": 1}), request_key="retry")
    with pytest.raises(RequestKeyConflict):
        repository.enqueue(kind="snapshot_restore", workspace_id=1, intent=intent,
                           command_factory=lambda _session: pytest.fail("Changed requests are refused before capture"),
                           request_key="retry")


def test_failed_capture_does_not_reserve_a_target_or_consume_the_key(repository):
    def unavailable(_session):
        raise ValueError("The saved source is unavailable")

    with pytest.raises(ValueError):
        repository.enqueue(kind="example", workspace_id=1, intent={}, command_factory=unavailable, request_key="retry")
    accepted = repository.enqueue(kind="example", workspace_id=1, intent={},
                                  command_factory=lambda _session: (["target"], {"version": 1}), request_key="retry")
    assert accepted.state == "queued"


def test_replay_does_not_backfill_missing_workshop_request_proof(repository):
    intent = {"version": 1, "playlist_id": "target"}

    def original_factory(_session):
        return ["target"], {"version": 1, "command": {"playlist_id": "target"}}

    def proof_factory(_session):
        pytest.fail("A pre-proof admission must not acquire proof from a replay")

    accepted = repository.enqueue(kind="workshop_commit", workspace_id=1, intent=intent,
                                  command_factory=original_factory, request_key="original")
    replayed = repository.enqueue(kind="workshop_commit", workspace_id=1, intent=intent,
                                  command_factory=proof_factory, request_key="original")
    assert replayed.id == accepted.id
    assert replayed.payload == accepted.payload
    assert replayed.payload["intent"] == intent
    assert "workshop_request_proof" not in replayed.payload


REQUEST_KEY = "original"
PLAYLIST_ID = "target"
DIGEST = sha256(b'{"reviewed":"original"}').hexdigest()
UNRESOLVED = {"success": True, "status": "unresolved"}


@pytest.fixture
def storage(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'status.sqlite'}")
    db.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            make_workspace(session=session, id=1)
            make_workspace("other-user", session=session, id=2)
            session.commit()
            yield session
    finally:
        engine.dispose()


def _workspace(storage, workspace_id=1):
    return storage.get(Workspace, workspace_id, options=[
        joinedload(Workspace.user), joinedload(Workspace.spotify_connection),
    ])


def _proof(workspace):
    connection = workspace.spotify_connection
    return build_request_proof(
        DIGEST, (connection.id, connection.credential_generation, connection.control_generation),
    )


def _admission(storage, workspace, *, proof=None, kind="workshop_commit", target=PLAYLIST_ID,
               journal=None, state="queued"):
    payload = {"version": 1, "command": {"playlist_id": target, "track_uris": ["private-track"]}}
    if proof is not None:
        payload[REQUEST_PROOF_FIELD] = proof
    row = JobExecution(
        workspace_id=workspace.id, kind=kind, state=state, request_key=REQUEST_KEY,
        targets=[target, "private-related-target"], payload=payload, journal=journal,
    )
    storage.add(row)
    storage.flush()
    return row.id


def _lookup(storage, workspace, *, playlist=PLAYLIST_ID, key=REQUEST_KEY, digest=DIGEST):
    return lookup_request_status(storage, workspace, playlist, key, digest)


def test_request_becomes_visible_after_admission_commit(storage):
    workspace = _workspace(storage)
    with Session(storage.get_bind()) as writer:
        operation_id = _admission(writer, workspace, proof=_proof(workspace))
        assert _lookup(storage, workspace) == UNRESOLVED
        writer.commit()

    assert _lookup(storage, workspace) == {
        "success": True, "status": "accepted", "operation_id": operation_id, "state": "queued",
    }
    assert _lookup(storage, workspace, key="missing") == UNRESOLVED
    assert _lookup(storage, workspace, playlist="private-related-target") == UNRESOLVED
    assert _lookup(storage, workspace, digest=sha256(b'{"reviewed": "original"}').hexdigest()) == UNRESOLVED
    assert _lookup(storage, _workspace(storage, 2)) == UNRESOLVED


@pytest.mark.parametrize(
    ("proof_changes", "kind", "target"),
    [
        (None, "workshop_commit", PLAYLIST_ID),
        ({"version": 2}, "workshop_commit", PLAYLIST_ID),
        ({"version": True}, "workshop_commit", PLAYLIST_ID),
        ({"digest": "é"}, "workshop_commit", PLAYLIST_ID),
        ({"connection_id": 99}, "workshop_commit", PLAYLIST_ID),
        ({"credential_generation": 99}, "workshop_commit", PLAYLIST_ID),
        ({"control_generation": 99}, "workshop_commit", PLAYLIST_ID),
        ({}, "something_else", PLAYLIST_ID),
        ({}, "workshop_commit", "different"),
    ],
)
def test_unproven_admission_is_unresolved(storage, proof_changes, kind, target):
    workspace = _workspace(storage)
    proof = None if proof_changes is None else {**_proof(workspace), **proof_changes}
    _admission(storage, workspace, proof=proof, kind=kind, target=target)
    assert _lookup(storage, workspace) == UNRESOLVED


@pytest.mark.parametrize(
    "change", ["credential_generation", "control_generation", "withdrawn", "broken", "identity", "inactive"],
)
def test_read_checks_fresh_grant_and_identity(storage, change):
    workspace = _workspace(storage)
    _admission(storage, workspace, proof=_proof(workspace))
    storage.commit()
    workspace = _workspace(storage)
    connection = workspace.spotify_connection
    with Session(storage.get_bind()) as writer, writer.begin():
        if change == "withdrawn":
            writer.add(WorkspaceControl(
                workspace_id=workspace.id, state="withdrawn", generation=0,
                changed_at=datetime.now(timezone.utc),
            ))
        elif change in ("identity", "inactive"):
            fields = {"google_sub": "new-subject"} if change == "identity" else {"is_active": False}
            writer.execute(update(User).where(User.id == workspace.user_id).values(**fields))
        elif change == "broken":
            writer.execute(update(SpotifyConnection).where(SpotifyConnection.id == connection.id).values(
                status=ConnectionStatus.BROKEN, broken_reason="app_rejected",
            ))
        else:
            writer.execute(update(SpotifyConnection).where(SpotifyConnection.id == connection.id).values(
                {change: getattr(connection, change) + 1},
            ))

    assert _lookup(storage, workspace) == UNRESOLVED


@pytest.mark.parametrize("valid_effect", [True, False])
def test_public_status_allowlists_persisted_result_and_progress(storage, valid_effect):
    workspace = _workspace(storage)
    operation_id = _admission(
        storage, workspace, proof=_proof(workspace), state="succeeded",
        journal={
            "result": {"target_status": "saved" if valid_effect else {"unsafe": "status"}, "message": "private"},
            "progress": {"batches_done": 1 if valid_effect else True, "total_batches": 1 if valid_effect else -1,
                         "phase": "forward" if valid_effect else ["unexpected"], "secret": "private"},
            "runtime": {"raw": "private"},
        },
    )

    expected = {"success": True, "status": "accepted", "operation_id": operation_id, "state": "succeeded"}
    if valid_effect:
        expected.update(target_status="saved", progress={"batches_done": 1, "total_batches": 1, "phase": "forward"})
    assert _lookup(storage, workspace) == expected
