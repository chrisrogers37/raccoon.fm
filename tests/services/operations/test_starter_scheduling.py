"""The reviewed starter slot has the same identity through preview, refresh and admission."""

from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest
from apscheduler.events import EVENT_JOB_EXECUTED
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models.db import DeferredScheduleFire, Schedule, db
from raccoon.scheduler import get_schedule_registration
from raccoon.services.operations.commands.routine_capture import capture_schedule, recapture
from raccoon.services.operations.commands.routine_schemas import ScheduleRunCommand
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.schedule_utils import schedule_revision, stored_definition
from raccoon.services.scheduled_admission import (
    GRACE_SECONDS,
    AdmissionResult,
    build_cadence,
    starter_first_outcomes,
    starter_next_due,
)
from raccoon.services.scheduler_service import SchedulerService
from raccoon.services.worker_control import WorkerControlClient
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.operations.test_scheduled_admission import NOW
from tests.services.operations.test_scheduled_admission import schedule as schedule
from tests.services.operations.test_scheduler_recovery import executions, runtime
from tests.services.operations.test_scheduler_recovery import scheduler_clock as scheduler_clock
from tests.services.operations.test_scheduler_recovery import scheduler_database as scheduler_database
from tests.services.operations.test_worker_scheduler_postgres import make_schedule


@pytest.mark.parametrize(
    "zone, expression, after, expected",
    [
        ("America/New_York", "30 1 * * *", "2026-11-01T05:00", "2026-11-01T05:30"),
        ("America/New_York", "30 1 * * *", "2026-11-01T05:30", "2026-11-02T06:30"),
        ("America/New_York", "30 1 * * sun", "2026-11-01T06:00", "2026-11-08T06:30"),
        ("America/New_York", "30 2 * * *", "2026-03-08T06:00", "2026-03-09T06:30"),
        ("America/New_York", "30 2 * * sun", "2026-03-08T06:00", "2026-03-15T06:30"),
        ("Australia/Lord_Howe", "45 1 * * *", "2026-04-04T14:00", "2026-04-04T14:45"),
        ("Australia/Lord_Howe", "45 1 * * *", "2026-04-04T14:45", "2026-04-05T15:15"),
        ("Australia/Lord_Howe", "15 2 * * *", "2026-10-03T14:00", "2026-10-04T15:15"),
    ],
)
def test_preview_and_cadence_share_daily_and_weekly_gap_and_fold_policy(zone, expression, after, expected):
    now = datetime.fromisoformat(after + "+00:00")
    expected = datetime.fromisoformat(expected + "+00:00")
    row = SimpleNamespace(
        schedule_type="cron", schedule_value=expression, timezone=zone, starter_policy_version=1,
    )
    assert starter_next_due(row, now) == expected
    row.created_at, row.starter_first_due_at = now, expected
    trigger = build_cadence(row).trigger
    assert trigger.get_next_fire_time(None, now + timedelta(microseconds=1)) == expected
    assert trigger.get_next_fire_time(expected, expected) == starter_next_due(row, expected)


def _save_starter(schedule, due=NOW):
    schedule.schedule_type = "cron"
    schedule.schedule_value = f"{due.minute} {due.hour} * * *"
    schedule.starter_policy_version = 1
    schedule.starter_first_due_at = due
    schedule.definition_changed_at = due - timedelta(seconds=1)
    schedule.target_playlist_name = "The reviewed playlist"
    db.session.commit()


def _registration(snapshot, schedule_id):
    return snapshot["registrations"][str(schedule_id)]


def test_starter_changes_fingerprint_and_worker_revision_without_changing_public_definition(schedule, db_app):
    _save_starter(schedule)
    original_definition = stored_definition(schedule)
    original = build_cadence(schedule).fingerprint, schedule_revision(schedule)
    schedule.starter_first_due_at += timedelta(days=1)
    successor = build_cadence(schedule).fingerprint, schedule_revision(schedule)
    assert all(before != after for before, after in zip(original, successor))
    schedule.starter_policy_version = None
    schedule.starter_first_due_at = None
    legacy = build_cadence(schedule).fingerprint, schedule_revision(schedule)
    assert all(before != after for before, after in zip(successor, legacy))
    assert stored_definition(schedule) == original_definition


def test_crossing_due_between_scan_and_install_keeps_first_slot(schedule, db_app, scheduler_clock, monkeypatch):
    _save_starter(schedule)
    repository = OperationRepository()
    scanned, install, firing, finish, admitted = (Event() for _ in range(5))

    def admit(*args, **kwargs):
        firing.set()
        assert finish.wait(30)
        return process_scheduled_fire(*args, **kwargs)

    worker = runtime(db_app, repository, scheduler_clock, admitted=admitted, admission_callback=admit)
    ensure_scheduler = worker._ensure_scheduler

    def barrier():
        scanned.set()
        assert install.wait(30)
        ensure_scheduler()

    monkeypatch.setattr(worker, "_ensure_scheduler", barrier)
    monkeypatch.setattr(
        WorkerControlClient, "registrations", lambda _client, ids: worker.registration_snapshot(ids),
    )
    try:
        assert get_schedule_registration(schedule, include_starter_timing=True)["starter_timing"] == {
            "state": "pending", "scheduled_for": None,
        }
        worker.start()
        assert scanned.wait(10)
        scheduler_clock[0] = NOW + timedelta(seconds=1)
        install.set()
        assert worker.ready.wait(10) and firing.wait(10)
        registration = get_schedule_registration(schedule, include_starter_timing=True)
        assert registration["status"] == "registered"
        assert registration["next_run_at"] is None
        assert registration["starter_timing"] == {"state": "due", "scheduled_for": NOW.isoformat()}
        assert "starter_timing" not in get_schedule_registration(schedule)
        finish.set()
        assert admitted.wait(10)
        assert worker.wait_applied(worker.request_refresh(), 10)
        (row,) = executions(repository)
        assert row.scheduled_for == NOW
        assert row.payload["command"]["starter_attribution"]["timezone"] == "UTC"
        after = get_schedule_registration(schedule, include_starter_timing=True)
        assert after["starter_timing"]["state"] == "future"
        assert after["next_run_at"] == (NOW + timedelta(days=1)).isoformat()
    finally:
        install.set()
        finish.set()
        worker.close()


def test_startup_recovers_first_at_inclusive_grace_after_delayed_commit_once(schedule, db_app, scheduler_clock):
    scheduler_clock[0] = NOW + timedelta(seconds=1)
    _save_starter(schedule)
    assert schedule.definition_changed_at < NOW
    scheduler_clock[0] = NOW + timedelta(hours=1)
    repository = OperationRepository()
    admitted = Event()
    schedule_id = schedule.id
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as worker:
        assert worker.ready.wait(10) and admitted.wait(10)
        (row,) = executions(repository)
        assert row.scheduled_for == NOW
    with runtime(db_app, repository, scheduler_clock) as worker:
        assert worker.ready.wait(10)
        assert worker._scheduler.get_job(worker._first_job_id(schedule_id, worker._generation)) is None
        assert [row.scheduled_for for row in executions(repository)] == [NOW]


def test_pool_checkout_timeout_retries_the_exact_first_slot(schedule, db_app, scheduler_clock):
    _save_starter(schedule)
    repository = OperationRepository()
    admitted = Event()
    calls = []

    def admit(repository, schedule_id, cadence, due, **kwargs):
        calls.append(due)
        if len(calls) == 1:
            raise PoolTimeoutError("test checkout timeout")
        return process_scheduled_fire(repository, schedule_id, cadence, due, **kwargs)

    with runtime(db_app, repository, scheduler_clock, admitted=admitted, admission_callback=admit) as worker:
        assert worker.ready.wait(10)
        scheduler_clock[0] = NOW
        worker._scheduler.wakeup()
        assert admitted.wait(10)
        assert calls == [NOW, NOW]
        assert [row.scheduled_for for row in executions(repository)] == [NOW]
        assert worker.metrics["admission_retries"] == 1


def test_expired_first_slots_and_history_retry_leave_live_capacity(schedule, db_app, scheduler_clock, monkeypatch):
    db_app.config.update(SCHEDULER_THREAD_POOL_SIZE=1)
    _save_starter(schedule)
    expired_due = NOW - timedelta(days=30, hours=2)
    expired = {}
    for index in range(3):
        row = Schedule(
            workspace_id=schedule.workspace_id, job_type="shuffle", target_playlist_id=f"expired-{index}",
            algorithm_name="BasicShuffle", timezone="UTC", created_at=expired_due - timedelta(days=1),
        )
        db.session.add(row)
        _save_starter(row, expired_due)
        expired[row.id] = build_cadence(row).fingerprint
    legacy = Schedule(
        workspace_id=schedule.workspace_id, job_type="shuffle", target_playlist_id="legacy",
        algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily",
        timezone="UTC", created_at=NOW - timedelta(days=2), definition_changed_at=NOW - timedelta(days=1),
    )
    db.session.add(legacy)
    db.session.commit()
    fresh_id, legacy_id = schedule.id, legacy.id
    repository = OperationRepository()
    history_started, release, live_finished, retry_armed, history_retried = (Event() for _ in range(5))
    history_calls, live_calls = [], []

    def admit(_repository, schedule_id, _cadence, due, **kwargs):
        live_calls.append((schedule_id, due))
        if len(live_calls) == 2:
            live_finished.set()
        return AdmissionResult("skipped", due, code="retry_finished")

    def history(_repository, schedule_id, _cadence, due, **kwargs):
        assert kwargs["history_only"]
        history_calls.append((schedule_id, due))
        if len(history_calls) == 1:
            history_started.set()
            assert release.wait(30)
            raise PoolTimeoutError("test checkout timeout")
        if history_calls[-1] == history_calls[0]:
            history_retried.set()
        return AdmissionResult("skipped", due, code="retry_finished")

    def observe(name, _):
        if name == "history_retries":
            retry_armed.set()

    monkeypatch.setattr("raccoon.services.worker_scheduler.process_scheduled_fire", history)
    scheduler_clock[0] = NOW
    with runtime(db_app, repository, scheduler_clock, admission_callback=admit, event_callback=observe) as worker:
        try:
            assert worker.ready.wait(10) and history_started.wait(10)
            assert live_finished.wait(10)
            assert set(live_calls) == {(fresh_id, NOW), (legacy_id, NOW)}
            (first_history,) = history_calls
            assert first_history[0] in expired and first_history[1] == expired_due
        finally:
            release.set()
        assert retry_armed.wait(10)
        first_id, first_due = first_history
        retry_id = worker._retry_id(first_id, expired[first_id], worker._generation, first_due)
        retry_job = worker._scheduler.get_job(retry_id)
        assert retry_job.executor == "history" and retry_job.kwargs["history_only"]
        scheduler_clock[0] = retry_job.next_run_time
        worker._scheduler.wakeup()
        assert history_retried.wait(10)
    assert set(history_calls) == {(schedule_id, expired_due) for schedule_id in expired}


def test_recurring_slot_is_due_while_submitted_and_deferred(schedule, db_app, scheduler_clock):
    _save_starter(schedule)
    repository = OperationRepository()
    schedule_id = schedule.id
    first = process_scheduled_fire(
        repository, schedule_id, build_cadence(schedule).fingerprint, NOW,
        clock=lambda: NOW, is_leader=lambda: True, default_timezone="UTC",
    )
    repository.finish(repository.claim(operation_id=first.operation_id), "succeeded")
    blocker = repository.enqueue(
        kind="shuffle", workspace_id=schedule.workspace_id, targets=[schedule.target_playlist_id], payload={},
    )
    due = NOW + timedelta(days=1)
    scheduler_clock[0] = due - timedelta(seconds=1)
    started, release, deferred, admitted = (Event() for _ in range(4))

    def admit(*args, **kwargs):
        started.set()
        assert release.wait(30)
        return process_scheduled_fire(*args, **kwargs)

    def observe(event):
        if event.job_id.startswith(f"schedule_{schedule_id}_") and event.retval.state == "deferred":
            deferred.set()

    def registration(worker):
        return _registration(worker.registration_snapshot([schedule_id]), schedule_id)

    with runtime(db_app, repository, scheduler_clock, admitted=admitted, admission_callback=admit) as worker:
        try:
            assert worker.ready.wait(10)
            worker._scheduler.add_listener(observe, EVENT_JOB_EXECUTED)
            scheduler_clock[0] = due
            worker._scheduler.wakeup()
            assert started.wait(10)
            job_id = worker._recurring_job_id(schedule_id, worker._generation, starter=True)
            assert worker._scheduler.get_job(job_id).next_run_time == due + timedelta(days=1)
            assert registration(worker)["starter_timing"] == {"state": "due", "scheduled_for": due.isoformat()}
            assert registration(worker)["next_run_at"] is None
        finally:
            release.set()
        assert deferred.wait(10)
        assert registration(worker)["starter_timing"] == {"state": "due", "scheduled_for": due.isoformat()}
        assert registration(worker)["next_run_at"] is None
        repository.finish(repository.claim(operation_id=blocker.id), "succeeded")
        assert admitted.wait(10)
        assert registration(worker)["starter_timing"]["state"] == "future"
        assert registration(worker)["next_run_at"] == (due + timedelta(days=1)).isoformat()
    assert [row.scheduled_for for row in executions(repository) if row.kind == "schedule_run"] == [NOW, due]


def test_long_outage_records_one_history_skip_and_exposes_next_future(schedule, db_app, scheduler_clock, monkeypatch):
    _save_starter(schedule)
    scheduler_clock[0] = NOW + timedelta(days=30, hours=2)
    repository = OperationRepository()
    missed = Event()
    schedule_id = schedule.id

    def on_event(name, _value):
        if name == "missed":
            missed.set()

    def forbidden(*args, **kwargs):
        pytest.fail("The expired first occurrence must remain history-only")

    monkeypatch.setattr("raccoon.services.scheduled_admission.capture_schedule", forbidden)
    monkeypatch.setattr("raccoon.spotify.api.SpotifyAPI.__init__", forbidden)
    with runtime(db_app, repository, scheduler_clock, event_callback=on_event) as worker:
        assert worker.ready.wait(10) and missed.wait(10)
        assert worker.wait_applied(worker.request_refresh(), 10)
        registration = _registration(worker.registration_snapshot([schedule_id]), schedule_id)
        assert registration["starter_timing"] == {"state": "missed", "scheduled_for": NOW.isoformat()}
        assert registration["next_run_at"] == (NOW + timedelta(days=31)).isoformat()
    with runtime(db_app, repository, scheduler_clock) as worker:
        assert worker.ready.wait(10)
        assert worker._scheduler.get_job(worker._first_job_id(schedule_id, worker._generation)) is None
        (row,) = executions(repository)
        assert row.kind is None and row.scheduled_for is None
        assert row.started_at == NOW and row.result_json["schedule_skip_code"] == "misfire"


@pytest.mark.parametrize("change", ["pause_resume", "timing_edit", "definition_edit"])
def test_superseded_first_slot_never_enters_queue_or_history(schedule, db_app, scheduler_clock, change):
    _save_starter(schedule)
    cadence = build_cadence(schedule)
    scheduler_clock[0] = NOW + timedelta(hours=2)
    if change == "pause_resume":
        schedule.is_enabled = False
        db.session.commit()
        schedule.is_enabled = True
    elif change == "timing_edit":
        revised = NOW + timedelta(minutes=1)
        schedule.schedule_value = f"{revised.minute} {revised.hour} * * *"
        schedule.starter_first_due_at = starter_next_due(schedule, scheduler_clock[0])
    else:
        schedule.target_playlist_name = "A later name"
    db.session.commit()
    repository = OperationRepository()
    old = process_scheduled_fire(
        repository, schedule.id, cadence.fingerprint, NOW,
        clock=lambda: scheduler_clock[0], is_leader=lambda: True, default_timezone="UTC",
    )
    assert old.code == ("cadence_changed" if change == "timing_edit" else "eligibility_changed")
    with runtime(db_app, repository, scheduler_clock) as worker:
        assert worker.ready.wait(10)
        registration = _registration(worker.registration_snapshot([schedule.id]), schedule.id)
        assert registration["starter_timing"]["state"] == "future"
        assert datetime.fromisoformat(registration["next_run_at"]) > scheduler_clock[0]
        assert executions(repository) == []


def test_manual_replay_keeps_accepted_intent_and_keeps_original_attribution(schedule, db_app):
    _save_starter(schedule)
    repository = OperationRepository()
    owner, schedule_id = schedule.workspace_id, schedule.id

    def factory(storage):
        command = capture_schedule(storage, owner, schedule_id)
        return command.reserved_targets, {"version": 1, "command": command.model_dump(mode="json")}

    def enqueue(key):
        return repository.enqueue(
            kind="schedule_run", workspace_id=owner, schedule_id=schedule_id, request_key=key,
            intent={"schedule_id": schedule_id}, command_factory=factory,
        )

    accepted = enqueue("accepted")
    command = ScheduleRunCommand.model_validate(accepted.payload["command"])
    assert command.triggered_by == "manual"
    assert command.starter_attribution.model_dump() == {
        "policy_version": 1, "schedule_id": schedule_id, "schedule_created_at": schedule.created_at.isoformat(),
        "target_label": "The reviewed playlist", "timezone": "UTC",
    }
    assert enqueue("accepted").id == accepted.id
    with Session(db.engine) as storage:
        assert recapture(storage, owner, command).starter_attribution == command.starter_attribution
    schedule.target_playlist_name = "Renamed"
    schedule.timezone = "America/New_York"
    schedule.starter_policy_version = None
    schedule.starter_first_due_at = None
    db.session.commit()
    with Session(db.engine) as storage:
        assert recapture(storage, owner, command).starter_attribution == command.starter_attribution
        legacy = capture_schedule(storage, owner, schedule_id)
        assert "starter_attribution" not in legacy.model_dump(mode="json")
        assert ScheduleRunCommand.model_validate(legacy.model_dump(mode="json")) == legacy


@pytest.mark.integration
def test_postgres_persists_exact_first_slot_history_and_keeps_it_settled(postgres_repository, db_app):
    schedule_id = make_schedule(postgres_repository).id
    with Session(postgres_repository.engine) as storage, storage.begin():
        schedule = storage.get(Schedule, schedule_id)
        schedule.schedule_type = "cron"
        schedule.schedule_value = f"{NOW.minute} {NOW.hour} * * *"
        schedule.starter_policy_version = 1
        schedule.starter_first_due_at = NOW
        schedule.definition_changed_at = NOW - timedelta(seconds=1)
        cadence = build_cadence(schedule).fingerprint

    def fire(when):
        return process_scheduled_fire(
            postgres_repository, schedule_id, cadence, NOW,
            clock=lambda: when, is_leader=lambda: True, default_timezone="UTC",
        )

    assert fire(NOW + timedelta(days=30)).code == "misfire"
    assert fire(NOW).code == "first_already_settled"
    with Session(postgres_repository.engine) as storage:
        schedule = storage.get(Schedule, schedule_id)
        assert starter_first_outcomes(storage, [schedule]) == {schedule_id: "misfire"}
    (row,) = executions(postgres_repository)
    assert row.kind is None and row.scheduled_for is None
    assert row.starter_outcome == "skipped" and row.starter_outcome_version == 1
    assert row.payload["command"]["starter_attribution"]["schedule_id"] == schedule_id


def test_broken_connection_settles_exact_first_slot_but_not_an_ordinary_slot(schedule, db_app):
    _save_starter(schedule)
    connection = schedule.workspace.spotify_connection
    connection.status = ConnectionStatus.BROKEN
    connection.broken_reason = BrokenReason.APP_REJECTED
    db.session.commit()
    repository = OperationRepository()
    fingerprint = build_cadence(schedule).fingerprint
    for due in (NOW, NOW, NOW + timedelta(days=1)):
        result = process_scheduled_fire(
            repository, schedule.id, fingerprint, due, clock=lambda: due,
            is_leader=lambda: True, default_timezone="UTC",
        )
        assert result.code in {"app_broken", "first_already_settled"}
    row, = executions(repository)
    assert row.started_at == NOW and row.status == "skipped" and row.kind is None
    assert row.result_json["schedule_skip_code"] == "app_broken"
    assert row.starter_outcome == "skipped" and row.starter_incarnation


def test_deleting_a_starter_detaches_its_versioned_missed_slot(schedule, db_app):
    _save_starter(schedule)
    repository = OperationRepository()
    outcome = process_scheduled_fire(
        repository, schedule.id, build_cadence(schedule).fingerprint, NOW,
        clock=lambda: NOW + timedelta(hours=2), is_leader=lambda: True, default_timezone="UTC",
    )
    assert outcome.code == "misfire"
    (skip,) = executions(repository)
    SchedulerService.delete_schedule(schedule.id, schedule.workspace_id)
    retained = repository.get(skip.id)
    assert retained.schedule_id is None
    assert retained.starter_outcome == "skipped"
    assert retained.payload["command"]["starter_attribution"]["target_label"] == "The reviewed playlist"


@pytest.mark.parametrize("deferred", [False, True])
def test_same_worker_reacquires_before_fenced_first_callback_returns(schedule, db_app, scheduler_clock, deferred):
    db_app.config.update(SCHEDULER_THREAD_POOL_SIZE=2)
    _save_starter(schedule)
    repository = OperationRepository()
    if deferred:
        blocker = repository.enqueue(kind="shuffle", workspace_id=schedule.workspace_id, targets=["target"], payload={})
        repository.finish(repository.claim(operation_id=blocker.id), "failed")
        db.session.add(DeferredScheduleFire(
            schedule_id=schedule.id, scheduled_for=NOW,
            cadence=build_cadence(schedule).fingerprint, blocking_operation_id=blocker.id,
        ))
        db.session.commit()
        scheduler_clock[0] = NOW + timedelta(seconds=GRACE_SECONDS - 1)
    old_entered, release_old, admitted = Event(), Event(), Event()

    def admit(repository, schedule_id, cadence, due, *, is_leader, **options):
        if not old_entered.is_set():
            old_entered.set()
            assert release_old.wait(30)
        result = process_scheduled_fire(repository, schedule_id, cadence, due, is_leader=is_leader, **options)
        return result

    with runtime(db_app, repository, scheduler_clock, admission_callback=admit, admitted=admitted) as worker:
        try:
            assert worker.ready.wait(10)
            old_generation = worker._generation
            if not deferred:
                scheduler_clock[0] = NOW
                worker._scheduler.wakeup()
            assert old_entered.wait(10)
            worker._lose_leadership()
            assert admitted.wait(10), "The current leader lost its attempt while the old callback was still open"
            assert worker._generation != old_generation
        finally:
            release_old.set()
    scheduled = [row.scheduled_for for row in executions(repository) if row.kind == "schedule_run"]
    assert scheduled == [NOW]
