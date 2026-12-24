"""Worker and web dispatch at real PostgreSQL and loopback Spotify boundaries."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from time import sleep

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from harness.fake_spotify import spotify_id
from raccoon.models.db import db
from raccoon.services import credential_refresher, workspace_control
from raccoon.services.operations import journal as journal_module
from raccoon.services.operations import repository as repository_module
from raccoon.services.operations.commands.asset_capture import capture_asset
from raccoon.services.operations.commands.assets import HANDLERS
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.operations.runtime import OperationRuntime
from raccoon.spotify.auth import SpotifyAuthManager
from raccoon.spotify.deadline import SpotifyDeadlineError, remaining_seconds, spotify_deadline
from raccoon.spotify.observation import current_observer
from raccoon.worker import OperationWorker
from tests.services.operations.test_read_deferral_budget import make_due
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_credential_refresher import EXPIRED_SESSION_TOKEN, add_workspace, wait_for
from tests.services.test_credential_refresher import fake_spotify as fake_spotify
from tests.services.test_credential_refresher import fake_spotify_server as fake_spotify_server
from tests.services.test_credential_refresher import make_postgres_app as make_postgres_app
from tests.services.test_credential_refresher import postgres_app as postgres_app


@pytest.mark.integration
@pytest.mark.parametrize("fault", ["disconnect before send", "deadline before send", "disconnect after send"])
def test_reservation_failure_records_whether_spotify_received_the_write(postgres_app, fake_spotify, monkeypatch, fault):
    owner = add_workspace()
    store = fake_spotify.config["STORE"]
    playlist_id = spotify_id("playlist", "alice-morning-mix")
    playlist = store.playlists[playlist_id]
    baseline = playlist.uris
    desired = list(reversed(baseline))
    repository = OperationRepository(db.engine)
    row = repository.enqueue(kind="example", workspace_id=owner.workspace, targets=[playlist_id], payload={})

    def handler(runtime):
        return {"success": runtime.api.update_playlist_tracks(playlist_id, desired)}

    worker = OperationWorker(postgres_app, repository=repository, handlers={"example": handler}, heartbeat_interval=0)
    locked_dispatch = workspace_control._locked_dispatch
    injected = False

    @contextmanager
    def fail_write_reservation(engine, workspace_id):
        nonlocal injected
        observer = current_observer()
        if injected or observer is None or observer.active_batch is None:
            with locked_dispatch(engine, workspace_id) as reservation:
                yield reservation
            return
        injected = True
        if fault == "deadline before send":
            locked = Barrier(2, timeout=10)

            def hold_past_deadline():
                with Session(engine) as holder, holder.begin():
                    workspace_control.lock_control(holder, workspace_id)
                    locked.wait()
                    sleep(0.1)

            with ThreadPoolExecutor(max_workers=1) as pool:
                holder = pool.submit(hold_past_deadline)
                with spotify_deadline(0.05):
                    locked.wait()
                    with locked_dispatch(engine, workspace_id) as reservation:
                        assert remaining_seconds() == 0
                        yield reservation
                holder.result()
            return
        with locked_dispatch(engine, workspace_id) as (session, current):
            if fault == "disconnect after send":
                yield session, current
                assert wait_for(lambda: playlist.uris == desired)
            # Disconnect only this reservation's PostgreSQL backend. The worker's
            # separate queue connection can still checkpoint the dispatch evidence.
            session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
            pytest.fail("PostgreSQL did not disconnect the reservation")

    def writes():
        return [call["operation"] for call in store.calls if call["operation"].startswith("PUT ")]

    monkeypatch.setattr(workspace_control, "_locked_dispatch", fail_write_reservation)
    completed = worker.run_once(row.id)
    assert injected
    operation = repository.get(row.id)
    batch = operation.journal["plans"][0]["batches"][0]
    if fault != "disconnect after send":
        assert not completed and operation.state == "running" and operation.lease_owner is None
        assert batch["state"] == "prepared" and batch["attempts"] == 0
        assert "dispatched_at" not in batch and "transport_error" not in batch
        assert operation.journal["read_retry"]["attempts"] == 1
        assert writes() == [] and playlist.uris == baseline
        make_due(worker, row.id)
        assert worker.run_once(row.id)
        assert repository.get(row.id).state == "succeeded"
        assert writes() == ["PUT /playlists/{playlist_id}/items"] and playlist.uris == desired
    else:
        assert batch["attempts"] == 1 and batch["transport_error"] == "OperationalError"
        assert "dispatched_at" in batch and "read_retry" not in operation.journal
        assert completed
        assert operation.state == "rolled_back"
        assert playlist.uris == baseline
        assert writes() == ["PUT /playlists/{playlist_id}/items"] * 2


@pytest.fixture
def queued_creation(postgres_app):
    owner = add_workspace()
    # These fault-injection workers disable heartbeats while exercising the full creation workflow.
    repository = OperationRepository(db.engine, lease_seconds=600)
    target = spotify_id("playlist", "alice-morning-mix")
    command = capture_asset(db.session, owner.workspace, target, kind="setup_playlist_create", name="New archive")
    row = repository.enqueue(kind=command.kind, workspace_id=owner.workspace, targets=command.reserved_targets,
                             payload={"version": 1, "command": command.model_dump(mode="json")})
    worker = OperationWorker(postgres_app, repository=repository, handlers=HANDLERS, heartbeat_interval=0)
    return owner, repository, row, worker


@pytest.mark.integration
@pytest.mark.parametrize("fault", [
    "busy metadata", "expired before token", "expired before metadata", "expired metadata", "disconnected rollback",
])
def test_queued_creation_retries_an_unsent_request(queued_creation, fake_spotify, monkeypatch, fault):
    owner, repository, row, worker = queued_creation
    read_metadata = OperationRuntime.read_metadata_resource

    def busy_metadata(runtime, resource):
        # Refresh credentials before taking the competing workspace lock, so it is
        # the playlist GET's reservation that times out.
        _ = runtime.api
        with Session(repository.engine) as holder, holder.begin():
            workspace_control.lock_control(holder, owner.workspace)
            return read_metadata(runtime, resource)

    locked_dispatch = workspace_control._locked_dispatch

    @contextmanager
    def expire_reservation(engine, workspace_id):
        with locked_dispatch(engine, workspace_id) as (storage, current):
            observer = current_observer()
            batch = getattr(observer, "active_batch", None)
            if fault == "expired metadata" or batch and batch[0]["kind"] == "create":
                with spotify_deadline(0):
                    try:
                        yield storage, current
                    except SpotifyDeadlineError:
                        if fault == "disconnected rollback":
                            pid = storage.scalar(text("SELECT pg_backend_pid()"))
                            with engine.connect() as admin:
                                assert admin.scalar(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
                        raise
            else:
                yield storage, current

    def expire_metadata(runtime, resource):
        if fault != "expired before token":
            _ = runtime.api
        if fault in {"expired before token", "expired before metadata"}:
            with spotify_deadline(0):
                return read_metadata(runtime, resource)
        with monkeypatch.context() as patch:
            patch.setattr(workspace_control, "_locked_dispatch", expire_reservation)
            return read_metadata(runtime, resource)

    with monkeypatch.context() as patch:
        if fault == "disconnected rollback":
            patch.setattr(workspace_control, "_locked_dispatch", expire_reservation)
        else:
            patch.setattr(workspace_control, "DISPATCH_LOCK_TIMEOUT_SECONDS", 0.2)
            patch.setattr(OperationRuntime, "read_metadata_resource",
                          busy_metadata if fault == "busy metadata" else expire_metadata)
        assert not worker.run_once(row.id)
    pending = repository.get(row.id)
    assert pending.state == "running" and pending.lease_owner is None and pending.completed_at is None
    if fault == "busy metadata":
        assert "read_retry" not in pending.journal
    else:
        assert pending.journal["read_retry"]["attempts"] == 1
    if fault in {"expired before token", "expired before metadata", "expired metadata"}:
        assert pending.journal["read_retry"]["deadline_expiries"] == 1
    if fault == "disconnected rollback":
        batch = pending.journal["plans"][0]["batches"][0]
        assert batch["state"] == "prepared" and batch["attempts"] == 0
        assert "transport_error" not in batch and "dispatched_at" not in batch
    assert all(call["operation"].startswith("GET ") for call in fake_spotify.config["STORE"].calls)

    make_due(worker, row.id)
    assert worker.run_once(row.id)
    assert repository.get(row.id).state == "succeeded"
    creates = [call for call in fake_spotify.config["STORE"].calls if call["operation"] == "POST /me/playlists"]
    assert len(creates) == 1


@pytest.mark.integration
@pytest.mark.parametrize("blocked", ["claim", "metadata dispatch"])
def test_contention_outlasting_an_open_retry_window_keeps_the_creation_retryable(
    queued_creation, fake_spotify, monkeypatch, blocked
):
    owner, repository, row, worker = queued_creation
    read_metadata = OperationRuntime.read_metadata_resource

    class Clock(datetime):
        instant = datetime.now(timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.instant.astimezone(tz)

    for module in (workspace_control, repository_module, journal_module):
        monkeypatch.setattr(module, "datetime", Clock)

    def expire_metadata(runtime, resource):
        _ = runtime.api
        with spotify_deadline(0):
            return read_metadata(runtime, resource)

    @contextmanager
    def held_workspace():
        locked, finished = Event(), Event()

        def hold():
            with Session(repository.engine) as holder, holder.begin():
                workspace_control.lock_control(holder, owner.workspace)
                locked.set()
                # A blocking SELECT can acquire this row before its database timeout. A NOWAIT
                # probe gets a confirmed busy answer without ever joining PostgreSQL's wait queue.
                has_waiter = text("""
                    SELECT EXISTS (
                        SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
                        AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
                    )
                """)
                while not finished.wait(0.01):
                    if holder.scalar(has_waiter):
                        Clock.instant += timedelta(seconds=2)
                        return

        with ThreadPoolExecutor(max_workers=1) as pool:
            holding = pool.submit(hold)
            try:
                assert locked.wait(10)
                yield
            finally:
                finished.set()
                holding.result()

    def blocked_metadata(runtime, resource):
        _ = runtime.api
        with held_workspace():
            return read_metadata(runtime, resource)

    with monkeypatch.context() as patch:
        patch.setattr(OperationRuntime, "read_metadata_resource", expire_metadata)
        assert not worker.run_once(row.id)
    calls = fake_spotify.config["STORE"].calls
    access_check = [call["operation"] for call in calls]
    assert access_check == ["GET /playlists/{playlist_id}"]
    Clock.instant += timedelta(minutes=15, seconds=-1)
    with monkeypatch.context() as patch, (held_workspace() if blocked == "claim" else nullcontext()):
        if blocked == "metadata dispatch":
            patch.setattr(OperationRuntime, "read_metadata_resource", blocked_metadata)
        for _ in range(2):
            make_due(worker, row.id)
            assert not worker.run_once(row.id)
            retry = repository.get(row.id).journal["read_retry"]
            assert retry["deadline_expiries"] == retry["attempts"] == 1
            assert "workspace_busy_since" in retry
            Clock.instant += timedelta(minutes=20)
    assert [call["operation"] for call in calls] == access_check
    make_due(worker, row.id)
    with monkeypatch.context() as patch:
        patch.setattr(OperationRuntime, "read_metadata_resource", expire_metadata)
        assert not worker.run_once(row.id)
    retry = repository.get(row.id).journal["read_retry"]
    assert retry["attempts"] == retry["deadline_expiries"] == 2
    assert datetime.fromisoformat(retry["next_attempt_at"]) == Clock.instant + timedelta(seconds=1)
    make_due(worker, row.id)
    assert worker.run_once(row.id) and repository.get(row.id).state == "succeeded"
    assert len([call for call in fake_spotify.config["STORE"].calls if call["operation"] == "POST /me/playlists"]) == 1


@pytest.mark.integration
@pytest.mark.parametrize("caller", ["worker", "web"])
@pytest.mark.parametrize("when", ["initial read", "token reservation"])
def test_a_busy_token_workspace_lock_is_contention(postgres_app, fake_spotify, monkeypatch, caller, when):
    owner = add_workspace()
    repository = OperationRepository(db.engine)
    refresh = SpotifyAuthManager.refresh_token
    lock = workspace_control.lock_dispatch_control
    token_posts = []
    app = fake_spotify.wsgi_app

    def record_token_posts(environ, start_response):
        if environ["PATH_INFO"] == "/api/token":
            token_posts.append(environ["REQUEST_METHOD"])
        return app(environ, start_response)

    def hold_workspace_until_post_returns(manager, token):
        with Session(db.engine) as holder, holder.begin():
            workspace_control.lock_control(holder, owner.workspace)
            return refresh(manager, token)

    monkeypatch.setattr(fake_spotify, "wsgi_app", record_token_posts)
    with monkeypatch.context() as patch:
        patch.setattr(credential_refresher, "LOCK_TIMEOUT_SECONDS", 0.2)
        if when == "token reservation":
            patch.setattr(SpotifyAuthManager, "refresh_token", hold_workspace_until_post_returns)
        else:
            def initial_lock(storage, workspace_id, **kwargs):
                with Session(db.engine) as holder, holder.begin():
                    workspace_control.lock_control(holder, workspace_id)
                    return lock(storage, workspace_id, **kwargs)
            patch.setattr(workspace_control, "lock_dispatch_control", initial_lock)
        if caller == "web":
            client = postgres_app.test_client()
            with client.session_transaction() as session:
                session.update(owner.session, spotify_token={**EXPIRED_SESSION_TOKEN, **owner.binding})
            response = client.get("/api/playlist/alicemix/operation-review")
            assert response.status_code == 503 and response.get_json()["error_code"] == "workspace_busy"
            assert response.headers["Retry-After"] == "1"
        else:
            row = repository.enqueue(kind="read", workspace_id=owner.workspace, targets=[], payload={})
            handlers = {"read": lambda runtime: {"success": bool(runtime.api)}}
            worker = OperationWorker(postgres_app, repository=repository, handlers=handlers, heartbeat_interval=0)
            assert not worker.run_once(row.id)
            pending = repository.get(row.id)
            assert "read_retry" not in (pending.journal or {})
            assert pending.state == "queued" and pending.lease_owner is None and pending.lease_expires_at is not None
        assert token_posts == []
    if caller == "worker":
        make_due(worker, row.id)
        assert worker.run_once(row.id) and repository.get(row.id).state == "succeeded"
        assert token_posts == ["POST"]
