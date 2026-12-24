"""Only serving operation workers own the scheduler/control listener lifecycle."""

import threading
import time

from raccoon.services.worker_control import WorkerControlClient
from raccoon.worker import OperationWorker
from tests.services.operations.test_scheduled_admission import schedule as schedule
from tests.services.operations.test_scheduler_recovery import scheduler_database as scheduler_database


def test_serve_owns_memory_scheduler_control_and_stops_admissions(schedule, db_app, monkeypatch):
    # The idle poll would end the loop too, so it must come later than this test waits.
    monkeypatch.setattr("raccoon.worker.IDLE_POLL_SECONDS", 60)
    db_app.config.update(SCHEDULER_ENABLED=True, WORKER_CONTROL_TOKEN="test-secret", WORKER_CONTROL_PORT=0)
    runner = OperationWorker(db_app, heartbeat_interval=0)
    thread = threading.Thread(target=runner.serve)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            server = getattr(runner, "_control_server", None)
            # Past its first look at the queue, the loop ends only if the stop wakes it.
            if (server is not None and server.running and runner._scheduler_controller.ready.is_set()
                    and runner._queue_checked):
                break
            time.sleep(0.005)
        assert server is not None and server.running
        # Five seconds is the most the client accepts.
        client = WorkerControlClient(url=server.url, token="test-secret", timeout=5)
        value = client.registrations([schedule.id])
        assert value["scheduler_running"] and value["registrations"][str(schedule.id)]["next_run_at"]
        controller = runner._scheduler_controller
        runner.request_stop()
        assert not controller.registration_snapshot([schedule.id])["leader"]
        thread.join(10)
        assert not thread.is_alive() and not server.running
        assert not controller._thread.is_alive()
    finally:
        runner.request_stop()
        thread.join(10)


def test_drain_once_never_starts_scheduler_or_private_server(schedule, db_app, monkeypatch):
    db_app.config["SCHEDULER_ENABLED"] = True

    def forbidden(*args, **kwargs):
        raise AssertionError("One-shot drain must not schedule new work")

    monkeypatch.setattr("raccoon.services.worker_scheduler.WorkerScheduler.start", forbidden)
    monkeypatch.setattr("raccoon.services.worker_control.WorkerControlServer.start", forbidden)
    assert OperationWorker(db_app).drain() == 0
