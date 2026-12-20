"""A queued run whose workspace's Spotify connection can't act is refused when it is claimed, before Spotify is called.

It ends failed with app_broken. A database error reading the connection
defers it instead, and a run already under way recovers as before.
"""

import pytest
from sqlalchemy.exc import OperationalError

from raccoon.enums import ConnectionStatus
from raccoon.models.db import db
from raccoon.worker import OperationWorker
from tests.services.operations.test_routine_commands import _expire, handlers
from tests.services.operations.test_routine_commands import routine as routine
from tests.workspaces import break_connection


def no_spotify(_workspace):
    raise AssertionError("A refused run builds no Spotify client")


def worker(routine, api_factory=no_spotify):
    return OperationWorker(
        routine.app, repository=routine.repository, handlers=handlers(), api_factory=api_factory, heartbeat_interval=0
    )


def set_state(routine, state):
    connection = routine.workspace.spotify_connection
    if state == "unchecked":
        connection.client_id = None
        connection.status = ConnectionStatus.UNCHECKED
        connection.encrypted_refresh_token = None
        db.session.commit()
    else:
        break_connection(connection, state)


@pytest.mark.parametrize("state", ["app_rejected", "access_revoked", "user_not_allowed", "unchecked"])
def test_a_queued_run_fails_with_app_broken_before_its_handler(routine, shuffify_logs, state):
    row, _ = routine.enqueue("shuffle")
    set_state(routine, state)

    assert worker(routine).run_once(row.id) is True

    finished = routine.repository.get(row.id)
    assert finished.state == "failed"
    assert (finished.journal["result"]["error_code"], finished.journal["result"]["retryable"]) == ("app_broken", False)
    assert routine.world.writes == []
    assert f"Operation {row.id} for workspace {routine.workspace.id} did not run" in shuffify_logs.text


def test_a_database_error_reading_the_connection_defers_the_run(routine, monkeypatch):
    row, _ = routine.enqueue("shuffle")

    def unavailable(workspace_id):
        raise OperationalError("SELECT spotify_connections.status", {}, Exception("connection dropped"))

    monkeypatch.setattr(routine.repository, "connection", unavailable)
    with pytest.raises(OperationalError):
        worker(routine).run_once(row.id)

    deferred = routine.repository.get(row.id)
    assert (deferred.state, deferred.journal) == ("queued", {})


def test_a_run_already_under_way_recovers_as_before(routine):
    row, _ = routine.enqueue("shuffle")
    lease = routine.repository.claim(operation_id=row.id)
    routine.repository.begin_execution(lease, routine.repository.get(row.id))
    _expire(routine, row.id)
    set_state(routine, "access_revoked")

    assert worker(routine, routine.factory).run_once(row.id) is True

    assert routine.repository.get(row.id).state == "succeeded"
