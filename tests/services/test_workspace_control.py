"""Account controls with a real database fence and synthetic HTTP only."""

import threading
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from sqlalchemy import delete, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from raccoon.models.db import Schedule, SpotifyConnection, db
from raccoon.services import workspace_control
from raccoon.services.auth_service import AuthService, bound_session_token
from raccoon.services.credential_refresher import CredentialRefresher
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.user_service import UserService
from raccoon.services.workspace_control import (
    WorkspaceAdmissionBlocked,
    _locked_dispatch,
    disconnect_workspace,
    lock_claim_control,
    lock_control,
    read_control,
    reopen_workspace,
    reserve_attempt_dispatch,
    reserve_grant_dispatch,
    reserve_operation_dispatch,
    set_workspace_paused,
    withdraw_workspace,
    withdrawal_is_settled,
)
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.credentials import SpotifyCredentials
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked, SpotifyDispatchBusy, guard_spotify_wire
from raccoon.spotify.exceptions import SpotifyRefreshUnavailable
from raccoon.spotify.http_client import SpotifyHTTPClient
from raccoon.spotify.transport import request_with_deadline
from raccoon.worker import OperationWorker
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import add_workspace
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app
from tests.workspaces import add_owners, saved_workspace, session_values


def test_withdrawal_cancels_queue_and_fresh_bind_requires_manual_resume(db_app):
    workspace = saved_workspace("owner")
    workspace_id = workspace.id
    connection = workspace.spotify_connection
    connection.credential_generation = 1
    db.session.commit()
    old_app = connection.client_id
    old_token = session_values(workspace)["spotify_token"]
    old_refresher = CredentialRefresher(
        None, connection.id, client_id=old_app, credential_generation=1, control_generation=0,
    )
    repository = OperationRepository()
    accepted = repository.enqueue(kind="example", workspace_id=workspace_id, targets=["a"], payload={})

    with Session(db.engine) as storage, storage.begin():
        status = withdraw_workspace(storage, workspace_id)
        assert withdraw_workspace(storage, workspace_id) == status
        assert withdrawal_is_settled(storage, workspace_id)
    assert repository.get(accepted.id).journal["result"]["target_status"] == "not_written"
    assert repository.claim() is None

    with Session(db.engine) as storage, storage.begin():
        with pytest.raises(WorkspaceAdmissionBlocked):
            reopen_workspace(storage, workspace_id)
        storage.execute(delete(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id))
        reopened = reopen_workspace(storage, workspace_id)
    db.session.expire_all()
    version = (None, None)
    with pytest.raises(SpotifyDispatchBlocked):
        UserService.connect_spotify(
            workspace, {"id": "owner"}, "fresh-grant", client_id=old_app,
            expected_version=version, control_generation=status.generation,
        )
    UserService.connect_spotify(
        workspace, {"id": "owner"}, "fresh-grant", client_id=old_app,
        expected_version=version, control_generation=reopened.generation,
    )
    assert read_control(db.session, workspace_id).state == "paused"
    connection = db.session.scalar(select(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id))
    assert connection.id == old_token["connection_id"]
    assert connection.credential_generation == old_token["credential_generation"]
    assert bound_session_token(old_token, connection) is None
    with pytest.raises(SpotifyRefreshUnavailable):
        old_refresher.refresh_token()
    with Session(db.engine) as storage, storage.begin():
        assert set_workspace_paused(storage, workspace_id, False).state == "active"


@pytest.mark.integration
@pytest.mark.parametrize("channel", ["resource", "token_without_deadline", "logout", "refresh"])
def test_withdrawal_can_commit_after_socket_write_before_response(postgres_app, channel, monkeypatch):
    ids = add_workspace()
    engine = db.engine
    sent, release = threading.Event(), threading.Event()
    outcomes, calls = [], []
    token_response = b'{"access_token":"new-access","token_type":"Bearer","expires_in":3600,"refresh_token":"rotated"}'

    class Spotify(BaseHTTPRequestHandler):
        def do_PUT(self):
            self._answer(204)

        def do_POST(self):
            self._answer(200)

        def _answer(self, status):
            calls.append(self.rfile.read(int(self.headers["Content-Length"])))
            sent.set()
            if release.wait(30):
                self.send_response(status)
                self.end_headers()
                if status == 200:
                    self.wfile.write(token_response)

    reserve = partial(reserve_grant_dispatch, ids.workspace, ids.connection, ids.binding["credential_generation"])
    api = SpotifyHTTPClient("synthetic", reserve_dispatch=reserve)

    def dispatch(url):
        if channel == "resource":
            return api._request_url("PUT", url, json={"example": True})
        if channel == "token_without_deadline":
            with guard_spotify_wire(reserve):
                return request_with_deadline(requests.post, "POST", url, data={"code": "fake"}, timeout=10).status_code
        connection = db.session.get(SpotifyConnection, ids.connection)
        if channel == "logout":
            monkeypatch.setattr(SpotifyAuthManager, "_REVOKE_URL", url)
            with guard_spotify_wire(reserve):
                return AuthService.revoke_access_token(SpotifyCredentials(connection.client_id), "fake-access")
        manager = SpotifyAuthManager(SpotifyCredentials(connection.client_id))
        manager._TOKEN_URL = url
        return CredentialRefresher(
            manager, connection.id, client_id=connection.client_id,
            credential_generation=connection.credential_generation, control_generation=connection.control_generation,
        ).refresh_token()

    def write(url):
        with postgres_app.app_context():
            try:
                outcomes.append(dispatch(url))
            except Exception as error:
                outcomes.append(error)

    with ThreadingHTTPServer(("127.0.0.1", 0), Spotify) as server:
        url = f"http://127.0.0.1:{server.server_port}/v1/playlists/test"
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        writing = threading.Thread(target=write, args=(url,), daemon=True)
        writing.start()
        try:
            assert sent.wait(10)
            with Session(engine) as storage, storage.begin():
                storage.execute(text("SET LOCAL lock_timeout = '1s'"))
                withdraw_workspace(storage, ids.workspace)
            assert writing.is_alive()
            with pytest.raises(SpotifyDispatchBlocked):
                api._request_url("PUT", url, json={"example": False})
        finally:
            release.set()
            writing.join(10)
            server.shutdown()
            server_thread.join(10)
            api.close()
    assert len(calls) == 1
    if channel == "refresh":
        assert len(outcomes) == 1 and isinstance(outcomes[0], SpotifyRefreshUnavailable)
        with Session(engine) as storage:
            assert storage.get(SpotifyConnection, ids.connection).encrypted_refresh_token is None
    else:
        expected = {"resource": None, "token_without_deadline": 200, "logout": True}
        assert outcomes == [expected[channel]]


def test_paused_schedule_cannot_fire_and_resume_does_not_make_up_missed_slots(db_app):
    from datetime import timedelta

    from raccoon.services.scheduled_admission import ineligible_fire

    workspace_id = saved_workspace("routine-owner").id
    schedule = Schedule(
        workspace_id=workspace_id, job_type="shuffle", target_playlist_id="target",
        algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", timezone="UTC",
    )
    db.session.add(schedule)
    db.session.commit()
    schedule_id = schedule.id
    with Session(db.engine) as storage, storage.begin():
        paused = set_workspace_paused(storage, workspace_id, True)
        current = storage.get(Schedule, schedule_id)
        assert ineligible_fire(storage, current, "", paused.changed_at, "UTC", True) == "workspace_paused"
        resumed = set_workspace_paused(storage, workspace_id, False)
        missed = resumed.changed_at - timedelta(milliseconds=1)
        assert ineligible_fire(storage, current, "", missed, "UTC", True) == "eligibility_changed"


@pytest.mark.integration
def test_pause_cutoff_survives_resume_when_another_transaction_locks_queued_row(postgres_app):
    from raccoon.models.db import JobExecution

    ids = add_workspace()
    repository = OperationRepository()
    accepted = repository.enqueue(kind="example", workspace_id=ids.workspace, targets=["a"], payload={})
    with Session(db.engine) as blocker, blocker.begin():
        blocker.scalar(select(JobExecution).where(JobExecution.id == accepted.id).with_for_update())
        with Session(db.engine) as control, control.begin():
            paused = set_workspace_paused(control, ids.workspace, True)
        with Session(db.engine) as control, control.begin():
            resumed = set_workspace_paused(control, ids.workspace, False)
        assert resumed.cancel_queued_before == paused.cancel_queued_before
        assert repository.get(accepted.id).state == "queued"

    assert repository.claim(operation_id=accepted.id) is None
    canceled = repository.get(accepted.id)
    assert canceled.state == "failed"
    assert canceled.journal["result"]["error_code"] == "workspace_paused"
    fresh = repository.enqueue(kind="example", workspace_id=ids.workspace, targets=["b"], payload={})
    assert repository.claim().operation_id == fresh.id


@pytest.mark.integration
def test_postgres_workspace_row_locks_bound_their_wait_inside_their_transaction(postgres_repository):
    engine = postgres_repository.engine
    add_owners(engine, [1])
    with _locked_dispatch(engine, 1) as (storage, _control):
        assert storage.scalar(text("SHOW lock_timeout")) == "10s"
    with Session(engine) as storage, storage.begin():
        lock_claim_control(storage, 1)
        assert storage.scalar(text("SHOW lock_timeout")) == "2s"
    with engine.connect() as connection:
        assert connection.scalar(text("SHOW lock_timeout")) == "0"


@pytest.mark.integration
def test_postgres_dispatch_gives_up_on_a_workspace_row_another_transaction_holds(postgres_repository, monkeypatch):
    monkeypatch.setattr(workspace_control, "DISPATCH_LOCK_TIMEOUT_SECONDS", 0.2)
    engine = postgres_repository.engine
    add_owners(engine, [1])
    with Session(engine) as holder, holder.begin():
        lock_control(holder, 1)
        with pytest.raises(SpotifyDispatchBusy) as busy, reserve_operation_dispatch(engine, 1):
            pytest.fail("The dispatch went ahead while another transaction kept its workspace row locked")
    assert busy.value.retry_after == 0.2
    assert isinstance(busy.value.__cause__, OperationalError) and busy.value.__cause__.orig.pgcode == "55P03"


def test_reservation_requires_its_workspace_and_both_grant_generations(db_app):
    first = saved_workspace("first-grant")
    second = saved_workspace("second-grant")
    connection = second.spotify_connection

    for workspace_id, credential_generation, control_generation in [
        (first.id, connection.credential_generation, connection.control_generation),
        (second.id, connection.credential_generation + 1, connection.control_generation),
        (second.id, connection.credential_generation, connection.control_generation + 1),
        (second.id + 100, connection.credential_generation, connection.control_generation),
    ]:
        with pytest.raises(SpotifyDispatchBlocked), reserve_grant_dispatch(
            workspace_id, connection.id, credential_generation, control_generation,
        ):
            pytest.fail("An unrelated or stale grant was authorized")

    with reserve_grant_dispatch(
        second.id, connection.id, connection.credential_generation, connection.control_generation,
    ):
        pass


def test_disconnect_invalidates_a_waiting_reconnect_even_when_already_disconnected(db_app):
    workspace_id = saved_workspace("reconnect-owner").id
    with Session(db.engine) as storage, storage.begin():
        withdraw_workspace(storage, workspace_id)
        storage.execute(delete(SpotifyConnection).where(SpotifyConnection.workspace_id == workspace_id))
        reconnect_ready = reopen_workspace(storage, workspace_id)
    with reserve_attempt_dispatch(workspace_id, reconnect_ready.generation):
        pass

    with Session(db.engine) as storage, storage.begin():
        disconnected = disconnect_workspace(storage, workspace_id)
    assert disconnected.state == "disconnected"
    with pytest.raises(SpotifyDispatchBlocked), reserve_attempt_dispatch(workspace_id, reconnect_ready.generation):
        pytest.fail("The older reconnect can no longer exchange its code.")
    with reserve_attempt_dispatch(workspace_id, disconnected.generation):
        pass


@pytest.mark.integration
def test_one_drain_finishes_another_workspaces_job_while_the_first_is_locked(postgres_app, monkeypatch):
    first, second = saved_workspace("alice"), saved_workspace("bob")
    repository = OperationRepository(db.engine)
    busy = repository.enqueue(kind="ready", workspace_id=first.id, targets=["first"], payload={})
    ready = repository.enqueue(kind="ready", workspace_id=second.id, targets=["other"], payload={})
    handlers = {"ready": lambda runtime: {"success": True}}
    worker = OperationWorker(postgres_app, repository=repository, handlers=handlers, heartbeat_interval=0)
    monkeypatch.setattr(workspace_control, "CLAIM_LOCK_TIMEOUT_SECONDS", 0.2)
    with Session(db.engine) as holder, holder.begin():
        workspace_control.lock_control(holder, first.id)
        assert worker.drain() == 1
        assert repository.get(ready.id).state == "succeeded"
        assert repository.get(busy.id).state == "queued"
    make_due(worker, busy.id)
    assert worker.drain() == 1 and repository.get(busy.id).state == "succeeded"
