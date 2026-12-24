"""A worker owns one accepted execution and leaves interruptions recoverable."""

import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update
from sqlalchemy.exc import OperationalError

from raccoon.models.db import JobExecution, db
from tests.workspaces import new_workspace


@pytest.fixture(autouse=True)
def independent_worker_connections(tmp_path, monkeypatch):
    from config import TestConfig

    # The queue and account maintenance open independent transactions in
    # separate threads. In-memory SQLite would share one driver connection.
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'worker.sqlite'}")


@pytest.fixture
def queue(db_app):
    from raccoon.services.operations.repository import OperationRepository

    workspace = new_workspace(spotify_id="alice", display_name="Alice")
    db.session.add(workspace)
    db.session.commit()
    return OperationRepository(), workspace.id


def worker(db_app, repository, handlers, heartbeat_interval=0):
    from raccoon.worker import OperationWorker

    return OperationWorker(db_app, repository=repository, handlers=handlers, heartbeat_interval=heartbeat_interval)


def test_worker_finishes_the_accepted_row_and_preserves_the_result(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    calls = []

    def execute(runtime):
        calls.append(runtime.operation.id)
        return {"success": True, "message": "Example completed."}

    runner = worker(db_app, repository, {"example": execute})
    assert runner.run_once() is True
    assert runner.run_once() is False
    assert calls == [accepted.id]
    finished = repository.get(accepted.id)
    assert finished.state == "succeeded"
    assert finished.journal["result"]["success"] is True


def test_unknown_command_fails_without_creating_another_execution(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="unknown", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    runner = worker(db_app, repository, {})
    assert runner.run_once() is True
    row = repository.get(accepted.id)
    assert row.state == "failed"
    assert row.journal["result"]["error_code"] == "unsupported_operation"


def test_process_interruption_keeps_a_running_row_for_recovery(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )

    class ProcessStopped(BaseException):
        pass

    def interrupted(runtime):
        runtime.prepare("selection", lambda: {"desired": ["track-b", "track-a"]})
        raise ProcessStopped()

    runner = worker(db_app, repository, {"example": interrupted})
    with pytest.raises(ProcessStopped):
        runner.run_once()
    row = repository.get(accepted.id)
    assert row.state == "running"
    assert row.completed_at is None
    assert row.journal["runtime"]["prepared"]["selection"] == {"desired": ["track-b", "track-a"]}


def test_prepare_freezes_randomized_choices_before_the_first_effect(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )

    def execute(runtime):
        first = runtime.prepare("selection", lambda: ["track-b", "track-a"])
        second = runtime.prepare("selection", lambda: pytest.fail("A persisted choice cannot be recomputed"))
        assert first == second == ["track-b", "track-a"]
        first.append("local-mutation")
        assert runtime.prepare("selection", lambda: None) == ["track-b", "track-a"]
        return {"success": True}

    assert worker(db_app, repository, {"example": execute}).run_once() is True
    assert repository.get(accepted.id).state == "succeeded"


def test_stop_prevents_new_claims_and_does_not_interrupt_the_active_command(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    runner = worker(db_app, repository, {})
    runner.request_stop()
    assert runner.run_once() is False
    assert repository.get(accepted.id).state == "queued"

    def execute(runtime):
        running.request_stop()
        return {"success": True}

    running = worker(db_app, repository, {"example": execute})
    assert running.run_once() is True
    assert repository.get(accepted.id).state == "succeeded"
    assert running.run_once() is False


def test_worker_wakes_at_a_known_lease_expiry_without_an_external_poke(db_app, queue, monkeypatch):
    # The idle poll finds an expired lease too, so it must come later than this test waits.
    monkeypatch.setattr("raccoon.worker.IDLE_POLL_SECONDS", 60)
    repository, workspace_id = queue
    known_deadline, accepted, calls = repository.next_ready_at, [], []

    def next_ready_at():
        # The other worker's lease starts after the first look at the queue, so that look cannot find it expired.
        if not accepted:
            accepted.append(repository.enqueue(
                kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
            ).id)
            repository.claim(operation_id=accepted[0], lease_seconds=0.08)
        return known_deadline()

    def execute(runtime):
        calls.append(runtime.operation.id)
        runner.request_stop()
        return {"success": True}

    monkeypatch.setattr(repository, "next_ready_at", next_ready_at)
    runner = worker(db_app, repository, {"example": execute})
    thread = threading.Thread(target=runner.serve)
    thread.start()
    try:
        thread.join(timeout=10)
        assert not thread.is_alive(), "An observed lease deadline must arrange its own wake"
        assert calls == accepted
        assert repository.get(accepted[0]).state == "succeeded"
    finally:
        runner.request_stop()
        thread.join(timeout=10)


def test_recovered_compensation_never_restarts_the_original_command(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    lease = repository.claim(operation_id=accepted.id)
    repository.checkpoint(lease, {"phase": "compensating", "plans": [], "compensation": []}, state="compensating")
    with repository.engine.begin() as connection:
        connection.execute(update(JobExecution).where(JobExecution.id == accepted.id).values(
            lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
        ))

    def original_command(runtime):
        pytest.fail("Recovery must finish compensation without executing the original command")

    assert worker(db_app, repository, {"example": original_command}).run_once() is True
    assert repository.get(accepted.id).state == "rolled_back"


def test_unwritten_external_conflict_retains_needs_attention(db_app, queue):
    from raccoon.services.operations.journal import NeedsAttention

    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )

    def execute(runtime):
        runtime.checkpoint({"status": "needs_attention", "recovery": {
            "available": True, "action": "restore", "reason": "external_edit",
        }})
        raise NeedsAttention("external_edit")

    assert worker(db_app, repository, {"example": execute}).run_once() is True
    assert repository.get(accepted.id).state == "needs_attention"
    recovery = repository.get_owned(workspace_id, accepted.id)["recovery"]
    assert recovery["available"] is False
    assert recovery["reason"] == "operation_not_restorable"


def test_lease_loss_while_reporting_failure_never_completes_the_fenced_row(db_app, queue):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )

    def execute(runtime):
        repository.defer(runtime.lease)
        raise ValueError("Example failure after ownership changed")

    assert worker(db_app, repository, {"example": execute}).run_once() is False
    row = repository.get(accepted.id)
    assert row.state == "queued"
    assert row.completed_at is None


def test_idle_worker_claims_queued_work_on_timeout_without_a_notification(db_app, queue):
    from raccoon.worker import IDLE_POLL_SECONDS

    repository, workspace_id = queue
    runner = worker(db_app, repository, {"example": lambda runtime: {"success": True, "message": "Done."}})
    timeouts, accepted = [], []

    def idle_wait(timeout=None):
        timeouts.append(timeout)
        if len(timeouts) == 2:
            # The worker went idle; enqueue without a wake and let the wait expire.
            accepted.append(
                repository.enqueue(kind="example", workspace_id=workspace_id, targets=["a"], payload={"version": 1}),
            )
        elif len(timeouts) == 3:
            runner.request_stop()
        return False

    runner._wake.wait = idle_wait
    runner._serve_waiting()
    assert timeouts[1:] == [IDLE_POLL_SECONDS] * 2
    assert repository.get(accepted[0].id).state == "succeeded"


def test_queue_failures_shorter_than_the_window_keep_the_retry(db_app, queue, monkeypatch):
    import raccoon.worker as worker_module

    repository, workspace_id = queue
    window = worker_module.QUEUE_FAILURE_SECONDS
    # Two outages, each shorter than the window, with one good iteration between them.
    outages = [(6, window), (window + 6, 2 * window)]
    claim, clock, waits, accepted = repository.claim, [0.0], [], []

    def claim_outside_outages(**kwargs):
        if any(start <= clock[0] < end for start, end in outages):
            raise OperationalError("SELECT next operation", {}, Exception("database unavailable"))
        return claim(**kwargs)

    def elapse(timeout=None):
        waits.append((runner._control_status()["queue_errors"], timeout))
        clock[0] += timeout
        if clock[0] >= window / 2 and not accepted:
            accepted.append(
                repository.enqueue(kind="example", workspace_id=workspace_id, targets=["a"], payload={"version": 1}),
            )
        if clock[0] > 2 * window + 6:
            runner.request_stop()
        return False

    monkeypatch.setattr(repository, "claim", claim_outside_outages)
    monkeypatch.setattr(worker_module, "monotonic", lambda: clock[0])
    runner = worker(db_app, repository, {"example": lambda runtime: {"success": True}})
    runner._wake.wait = elapse
    runner._serve_waiting()
    starts = [index for index, (errors, _) in enumerate(waits) if errors == 1]
    assert len(starts) == 2 and max(errors for errors, _ in waits) > 100
    for start in starts:
        assert [timeout for _, timeout in waits[start:start + 8]] == [0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5, 5]
    assert waits[-1][0] == runner._control_status()["queue_errors"] == 0
    assert repository.get(accepted[0].id).state == "succeeded"


def test_database_error_after_the_claim_returns_the_operation_to_the_queue(db_app, queue, monkeypatch):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    get = repository.get

    def unavailable_once(operation_id):
        monkeypatch.setattr(repository, "get", get)
        raise OperationalError("SELECT operation", {}, Exception("database unavailable"))

    monkeypatch.setattr(repository, "get", unavailable_once)
    with pytest.raises(OperationalError):
        worker(db_app, repository, {}).run_once()
    assert repository.get(accepted.id).state == "queued"


def test_heartbeat_retries_a_failed_renewal_before_giving_up_the_lease(db_app, queue, monkeypatch):
    repository, workspace_id = queue
    accepted = repository.enqueue(
        kind="example", workspace_id=workspace_id, targets=["playlist-a"], payload={"version": 1},
    )
    renewals, renewed = [], threading.Event()

    def renew(lease):
        renewals.append(lease.operation_id)
        if len(renewals) <= 2:
            raise OperationalError("UPDATE lease", {}, Exception("database unavailable"))
        renewed.set()

    def execute(runtime):
        renewed.wait(timeout=10)
        return {"success": True}

    monkeypatch.setattr(repository, "renew", renew)
    assert worker(db_app, repository, {"example": execute}, heartbeat_interval=0.01).run_once() is True
    assert renewed.is_set()
    assert repository.get(accepted.id).state == "succeeded"


def test_queue_failures_past_the_window_end_the_worker_with_a_failure_status(db_app, queue, monkeypatch):
    from contextlib import nullcontext

    import raccoon.worker as worker_module

    # Isolate queue polling from a concurrent transaction on the fixture's one SQLite connection.
    monkeypatch.setattr("raccoon.services.account_maintenance.account_maintenance", lambda app: nullcontext())
    repository, _ = queue
    claim, clock, claims = repository.claim, [0.0], []

    def unavailable_after_one_iteration(**kwargs):
        claims.append(clock[0])
        if len(claims) == 1:
            return claim(**kwargs)
        raise OperationalError("SELECT next operation", {}, Exception("database unavailable"))

    def elapse(timeout=None):
        clock[0] += timeout
        if clock[0] > 2 * worker_module.QUEUE_FAILURE_SECONDS:
            runner.request_stop()
        return False

    monkeypatch.setattr(repository, "claim", unavailable_after_one_iteration)
    monkeypatch.setattr(worker_module, "monotonic", lambda: clock[0])
    runner = worker(db_app, repository, {})
    runner._wake.wait = elapse
    with pytest.raises(SystemExit) as ended:
        runner.serve()
    failures = claims[1:]
    assert ended.value.code == 1
    assert failures[-1] - failures[0] >= worker_module.QUEUE_FAILURE_SECONDS > failures[-2] - failures[0]


def test_a_worker_whose_first_claim_query_fails_ends_at_once(db_app, queue, monkeypatch, caplog):
    from raccoon.services.blocking_incidents import BlockingIncident

    repository, _ = queue
    claims, incidents = [], []
    monkeypatch.setattr("raccoon.worker.report_blocking_incident", incidents.append)

    def unavailable(**kwargs):
        claims.append(True)
        raise OperationalError("SELECT next operation", {}, Exception("fake-private-dsn"))

    def wait(timeout=None):
        if len(claims) > 1:
            runner.request_stop()
        return False

    monkeypatch.setattr(repository, "claim", unavailable)
    runner = worker(db_app, repository, {})
    runner._wake.wait = wait
    with pytest.raises(SystemExit) as ended:
        runner._serve_waiting()
    assert ended.value.code == 1 and len(claims) == 1
    assert incidents == [BlockingIncident.OPERATION_UNAVAILABLE]
    assert "fake-private-dsn" not in caplog.text


def test_health_is_ready_once_the_first_claim_query_returns(monkeypatch):
    import requests

    from raccoon import create_app
    from raccoon.services.operations.repository import OperationRepository

    db_app = create_app("testing")
    with db_app.app_context():
        db.create_all()
        workspace = new_workspace(spotify_id="alice", display_name="Alice")
        workspace.spotify_connection.grant_probe_at = datetime.now(timezone.utc) + timedelta(days=1)
        db.session.add(workspace)
        db.session.commit()
        repository = OperationRepository()
        repository.enqueue(kind="example", workspace_id=workspace.id, targets=["a"], payload={"version": 1})
    monkeypatch.setitem(db_app.config, "WORKER_CONTROL_TOKEN", "test-secret")
    monkeypatch.setitem(db_app.config, "WORKER_CONTROL_PORT", 0)
    claim, claiming, release = repository.claim, threading.Event(), threading.Event()
    running, finish = threading.Event(), threading.Event()

    def slow_claim(**kwargs):
        claiming.set()
        release.wait(timeout=30)
        return claim(**kwargs)

    def execute(runtime):
        running.set()
        finish.wait(timeout=30)
        return {"success": True}

    monkeypatch.setattr(repository, "claim", slow_claim)
    runner = worker(db_app, repository, {"example": execute})
    thread = threading.Thread(target=runner.serve)
    thread.start()
    try:
        assert claiming.wait(timeout=10)
        with requests.Session() as http:
            http.trust_env = False
            url = runner._control_server.url + "/health"
            assert http.get(url, timeout=10).status_code == 503
            release.set()
            # The operation that the first claim returned is still running.
            assert running.wait(timeout=10)
            assert http.get(url, timeout=10).status_code == 200
    finally:
        release.set()
        finish.set()
        runner.request_stop()
        thread.join(timeout=10)
        with db_app.app_context():
            db.engine.dispose()


def test_pause_allows_active_worker_to_finish_and_cancels_queued_work(db_app, queue):
    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import WorkspaceAdmissionBlocked, set_workspace_paused
    from raccoon.spotify.dispatch_guard import check_spotify_dispatch

    repository, workspace_id = queue

    def admit(target):
        return repository.enqueue(kind="example", workspace_id=workspace_id, targets=[target], payload={"version": 1})

    active, queued = admit("playlist-a"), admit("playlist-b")

    def execute(runtime):
        with Session(repository.engine) as storage, storage.begin():
            assert set_workspace_paused(storage, workspace_id, True).state == "paused"
        assert repository.claim() is None
        with pytest.raises(WorkspaceAdmissionBlocked, match="paused"):
            admit("playlist-c")
        check_spotify_dispatch()
        return {"success": True}

    assert worker(db_app, repository, {"example": execute}).run_once(operation_id=active.id)
    assert repository.get(active.id).state == "succeeded"
    canceled = repository.get(queued.id)
    assert canceled.state == "failed"
    assert canceled.journal["result"]["error_code"] == "workspace_paused"
    with Session(repository.engine) as storage, storage.begin():
        assert set_workspace_paused(storage, workspace_id, False).state == "active"
    assert repository.claim() is None
    fresh = admit("playlist-c")
    assert repository.claim().operation_id == fresh.id


def test_restart_can_complete_active_operation_while_workspace_is_paused(db_app, queue):
    from sqlalchemy.orm import Session

    from raccoon.services.workspace_control import set_workspace_paused
    from raccoon.spotify.dispatch_guard import check_spotify_dispatch

    repository, workspace_id = queue
    active = repository.enqueue(kind="example", workspace_id=workspace_id, targets=["a"], payload={})
    queued = repository.enqueue(kind="example", workspace_id=workspace_id, targets=["b"], payload={})

    class ProcessStopped(BaseException):
        pass

    def interrupt(runtime):
        runtime.prepare("proof", lambda: "started")
        raise ProcessStopped()

    with pytest.raises(ProcessStopped):
        worker(db_app, repository, {"example": interrupt}).run_once(active.id)
    with Session(repository.engine) as storage, storage.begin():
        set_workspace_paused(storage, workspace_id, True)
        storage.execute(update(JobExecution).where(JobExecution.id == active.id).values(
            lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        ))

    def recover(runtime):
        check_spotify_dispatch()
        assert runtime.operation.id == active.id
        proof = runtime.prepare("proof", lambda: pytest.fail("A restarted command must use its saved proof"))
        assert proof == "started"
        return {"success": True}

    assert worker(db_app, repository, {"example": recover}).run_once()
    assert repository.get(active.id).state == "succeeded"
    assert repository.get(queued.id).journal["result"]["error_code"] == "workspace_paused"


def test_worker_failure_logs_omit_provider_error_text(db_app, queue, caplog):
    repository, workspace_id = queue
    accepted = repository.enqueue(kind="example", workspace_id=workspace_id, targets=["a"], payload={})

    def fail(_runtime):
        raise RuntimeError("fake-private-playlist-content")

    assert worker(db_app, repository, {"example": fail}).run_once()
    assert repository.get(accepted.id).state == "failed"
    assert "did not complete (RuntimeError)" in caplog.text
    assert "fake-private-playlist-content" not in caplog.text
