"""PostgreSQL freezes volatile admission facts once behind the request-key lock."""

from threading import Lock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from shuffify.models.db import JobExecution, SpotifyConnection
from shuffify.services.operations.repository import RequestKeyConflict
from tests.services.operations.test_repository import (
    postgres_repository as postgres_repository,
)
from tests.services.operations.test_repository import (
    race,
)
from tests.workspaces import make_workspace


def seed_workspace(repository):
    with Session(repository.engine) as session, session.begin():
        return make_workspace(spotify_id='factory-owner', session=session).id


def counted_factory(repository, workspace_id):
    calls, lock = [], Lock()

    def build(session):
        assert isinstance(session, Session)
        assert session.in_transaction()
        owner = session.scalar(
            select(SpotifyConnection.spotify_id).where(SpotifyConnection.workspace_id == workspace_id)
        )
        assert owner == 'factory-owner'
        with lock:
            calls.append(len(calls) + 1)
            revision = calls[-1]
        return ['target'], {'version': 1, 'command': {'captured_revision': revision},
                            'history': {'scope': f'volatile-scope-{revision}'}}
    return build, calls


@pytest.mark.integration
def test_concurrent_replay_captures_volatile_facts_once_and_returns_the_same_operation(postgres_repository):
    repository = postgres_repository
    workspace_id = seed_workspace(repository)
    factory, calls = counted_factory(repository, workspace_id)
    intent = {'version': 1, 'playlist_id': 'target', 'algorithm': 'BasicShuffle'}
    outcomes = race(lambda _: repository.enqueue(kind='shuffle', workspace_id=workspace_id, request_key='same-request',
                                                 intent=intent, command_factory=factory))
    assert outcomes[0].id == outcomes[1].id
    assert calls == [1]
    assert outcomes[0].payload['command']['captured_revision'] == 1
    # The closure has changed; matching visible intent still replays before looking at current history.
    calls.append(99)
    replayed = repository.enqueue(kind='shuffle', workspace_id=workspace_id, request_key='same-request',
                                  intent=intent, command_factory=factory)
    assert replayed.id == outcomes[0].id
    assert calls == [1, 99]
    assert replayed.payload == outcomes[0].payload
    with Session(repository.engine) as session:
        assert len(session.scalars(select(JobExecution)).all()) == 1


@pytest.mark.integration
def test_conflicting_concurrent_intent_never_calls_the_losing_factory(postgres_repository):
    repository = postgres_repository
    workspace_id = seed_workspace(repository)
    factory, calls = counted_factory(repository, workspace_id)
    outcomes = race(lambda index: repository.enqueue(
        kind='shuffle', workspace_id=workspace_id, request_key='same-request', intent={'version': 1, 'choice': index},
        command_factory=factory,
    ))
    assert sum(isinstance(result, RequestKeyConflict) for result in outcomes) == 1
    assert calls == [1]
    accepted = next(result for result in outcomes if not isinstance(result, RequestKeyConflict))
    before = list(calls)
    with pytest.raises(RequestKeyConflict):
        repository.enqueue(kind='shuffle', workspace_id=workspace_id, request_key='same-request',
                           intent={'version': 1, 'choice': 'changed'}, command_factory=factory)
    assert calls == before
    assert repository.get(accepted.id).payload['command']['captured_revision'] == 1


@pytest.mark.integration
def test_workshop_status_is_unresolved_until_the_original_admission_commits(postgres_repository):
    from hashlib import sha256

    from shuffify.models.db import Workspace
    from shuffify.services.workshop_request_status import (
        REQUEST_PROOF_FIELD,
        build_request_proof,
        lookup_request_status,
    )
    from shuffify.services.workspace_control import require_current_grant

    repository = postgres_repository
    workspace_id = seed_workspace(repository)
    digest = sha256(b'{"track_uris":[]}').hexdigest()
    key = "before-reply"

    def build(storage):
        owner = storage.get(Workspace, workspace_id)
        connection = owner.spotify_connection
        grant = (connection.id, connection.credential_generation, connection.control_generation)
        require_current_grant(*grant, storage=storage, workspace_id=workspace_id)
        return ["target"], {"version": 1, "command": {"playlist_id": "target"},
                            REQUEST_PROOF_FIELD: build_request_proof(digest, grant)}

    def read():
        with Session(repository.engine) as reader:
            reader.connection().exec_driver_sql("SET LOCAL statement_timeout = '2s'")
            owner = reader.get(Workspace, workspace_id)
            return lookup_request_status(reader, owner, "target", key, digest)

    with Session(repository.engine) as writer, writer.begin():
        admitted = repository.enqueue(
            kind="workshop_commit", workspace_id=workspace_id, request_key=key,
            intent={"version": 1, "playlist_id": "target"}, command_factory=build, storage=writer,
        )
        assert read() == {"success": True, "status": "unresolved"}

    assert read() == {"success": True, "status": "accepted", "operation_id": admitted.id, "state": "queued"}
