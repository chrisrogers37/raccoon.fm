"""Recent missed slots retain their exact durable identity after scheduler loss."""

import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Event

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from raccoon.models.db import JobExecution, RoutineActivationReceipt, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.scheduled_admission import GRACE_SECONDS, admit_scheduled, build_cadence, recoverable_fire
from raccoon.services.worker_scheduler import WorkerScheduler
from tests.services.operations.test_scheduled_admission import NOW
from tests.services.operations.test_scheduled_admission import schedule as schedule


@pytest.fixture(autouse=True)
def scheduler_database(tmp_path, monkeypatch):
    # The scheduler, timer executor and test thread need separate transactions.
    # A shared in-memory SQLite connection lets a read roll back another thread's admission.
    from config import TestConfig

    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'scheduler.db'}")


@pytest.fixture
def scheduler_clock(monkeypatch):
    clock = [NOW - timedelta(seconds=1)]

    class ClockedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr("apscheduler.schedulers.base.datetime", ClockedDateTime)
    monkeypatch.setattr("raccoon.services.schedule_notifications.now_utc", lambda: clock[0])
    return clock


def executions(repository):
    with Session(repository.engine) as storage:
        return list(storage.scalars(select(JobExecution).order_by(JobExecution.id)))


def wait_for_fire(repository, admitted):
    # The event follows the commit, so one read is enough.
    assert admitted.wait(10), "Scheduler admission did not commit within the bounded wait"
    return executions(repository)


def runtime(app, repository, clock, *, admitted=None, **kwargs):
    assert not isinstance(repository.engine.pool, StaticPool), "Threads share a connection: import scheduler_database"
    app.config["SCHEDULER_ENABLED"] = True
    if admitted is not None:
        def on_event(name, _value):
            if name == "admitted":
                admitted.set()

        kwargs["event_callback"] = on_event
    return WorkerScheduler(app, repository, clock=lambda: clock[0], **kwargs)


@pytest.mark.parametrize("cadence", ["interval", "cron"])
def test_restart_recovers_one_daily_slot_inside_grace_and_deduplicates(
    schedule, db_app, scheduler_clock, monkeypatch, cadence
):
    schedule.schedule_type = cadence
    schedule.schedule_value = "daily" if cadence == "interval" else f"{NOW.minute} {NOW.hour} * * *"
    schedule.updated_at = schedule.created_at
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    repository = OperationRepository()

    def forbidden(*args, **kwargs):
        raise AssertionError("Schedule admission must remain local-only")

    monkeypatch.setattr("raccoon.spotify.api.SpotifyAPI.__init__", forbidden)
    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    with runtime(db_app, repository, scheduler_clock) as first:
        assert first.ready.wait(10)
        assert executions(repository) == []

    scheduler_clock[0] = NOW + timedelta(minutes=5)
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as replacement:
        assert replacement.ready.wait(10)
        rows = wait_for_fire(repository, admitted)
        assert len(rows) == 1
        assert rows[0].kind == "schedule_run"
        assert rows[0].scheduled_for == NOW
        operation_id = rows[0].id

    with runtime(db_app, repository, scheduler_clock) as restarted:
        assert restarted.ready.wait(10)
        time.sleep(0.03)
        rows = executions(repository)
        assert [(row.id, row.scheduled_for) for row in rows] == [(operation_id, NOW)]


def test_restart_does_not_admit_a_slot_outside_grace(schedule, db_app, scheduler_clock):
    schedule.updated_at = schedule.created_at
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    repository = OperationRepository()
    with runtime(db_app, repository, scheduler_clock) as first:
        assert first.ready.wait(10)
    scheduler_clock[0] = NOW + timedelta(seconds=3601)
    with runtime(db_app, repository, scheduler_clock) as replacement:
        assert replacement.ready.wait(10)
        time.sleep(0.03)
        assert executions(repository) == []
        registration = replacement.registration_snapshot([schedule.id])["registrations"][str(schedule.id)]
        assert datetime.fromisoformat(registration["next_run_at"]) == NOW + timedelta(days=1)


def test_latest_due_is_coalesced_without_changing_the_interval_phase(schedule, db_app, scheduler_clock):
    schedule.schedule_type = "cron"
    schedule.schedule_value = f"{NOW.minute} * * * *"
    schedule.updated_at = schedule.created_at
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(hours=1)
    repository = OperationRepository()
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as replacement:
        assert replacement.ready.wait(10)
        rows = wait_for_fire(repository, admitted)
        assert [row.scheduled_for for row in rows] == [NOW + timedelta(hours=1)]


@pytest.mark.parametrize("floor_kind", ["created", "edited", "activation"])
def test_restart_never_backfills_a_slot_before_current_definition_became_eligible(
    schedule, db_app, scheduler_clock, floor_kind
):
    schedule.schedule_type = "cron"
    schedule.schedule_value = f"{NOW.minute} {NOW.hour} * * *"
    schedule.updated_at = schedule.created_at
    schedule.definition_changed_at = schedule.created_at
    floor = NOW + timedelta(minutes=1)
    if floor_kind == "created":
        schedule.created_at = schedule.updated_at = floor
    elif floor_kind == "edited":
        schedule.definition_changed_at = floor
    else:
        db.session.add(RoutineActivationReceipt(
            workspace_id=schedule.workspace_id, request_key="activation", payload_hash="a" * 64,
            schedule_id=schedule.id, schedule_created_at=schedule.created_at, accepted_at=floor,
        ))
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(minutes=5)
    repository = OperationRepository()
    with runtime(db_app, repository, scheduler_clock) as replacement:
        assert replacement.ready.wait(10)
        time.sleep(0.03)
        assert executions(repository) == []


def test_manual_bookkeeping_during_downtime_does_not_hide_current_cadence_fire(
    schedule, db_app, scheduler_clock
):
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    repository = OperationRepository()
    prior = NOW - timedelta(days=1)
    first = admit_scheduled(repository, schedule.id, build_cadence(schedule).fingerprint, prior)
    repository.finish(repository.claim(operation_id=first.operation_id), "succeeded")
    scheduler_clock[0] = NOW + timedelta(minutes=1)
    schedule.last_run_at, schedule.last_status = scheduler_clock[0], "success"
    db.session.commit()
    assert schedule.updated_at > schedule.definition_changed_at
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as replacement:
        assert replacement.ready.wait(10)
        assert [row.scheduled_for for row in wait_for_fire(repository, admitted)] == [prior, NOW]


def test_pause_then_resume_after_due_does_not_backfill_even_with_prior_scheduled_history(
    schedule, db_app, scheduler_clock
):
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    repository = OperationRepository()
    first = admit_scheduled(repository, schedule.id, build_cadence(schedule).fingerprint, NOW - timedelta(days=1))
    repository.finish(repository.claim(operation_id=first.operation_id), "succeeded")
    scheduler_clock[0] = NOW + timedelta(minutes=1)
    schedule.is_enabled = False
    db.session.commit()
    scheduler_clock[0] += timedelta(minutes=1)
    schedule.is_enabled = True
    db.session.commit()
    with runtime(db_app, repository, scheduler_clock) as replacement:
        assert replacement.ready.wait(10)
        time.sleep(0.03)
        assert [row.id for row in executions(repository)] == [first.operation_id]


def test_legacy_null_floors_use_creation_instead_of_bookkeeping(schedule, db_app, scheduler_clock):
    schedule.definition_changed_at = schedule.recovery_start_at = None
    schedule.updated_at = NOW + timedelta(minutes=1)
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(minutes=5)
    repository = OperationRepository()
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as replacement:
        assert replacement.ready.wait(10)
        assert [row.scheduled_for for row in wait_for_fire(repository, admitted)] == [NOW]


def test_resume_after_registration_before_catchup_admission_refuses_old_slot(
    schedule, db_app, scheduler_clock
):
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(minutes=5)
    repository = OperationRepository()
    results = []

    def resume_before_admission(repository, schedule_id, cadence, due, **kwargs):
        with Session(repository.engine) as storage, storage.begin():
            current = storage.get(type(schedule), schedule_id)
            current.is_enabled = False
        with Session(repository.engine) as storage, storage.begin():
            current = storage.get(type(schedule), schedule_id)
            current.is_enabled = True
        result = process_scheduled_fire(repository, schedule_id, cadence, due, **kwargs)
        results.append(result)
        return result

    with runtime(db_app, repository, scheduler_clock, admission_callback=resume_before_admission) as replacement:
        assert replacement.ready.wait(10)
        deadline = time.monotonic() + 10
        while not results and time.monotonic() < deadline:
            time.sleep(0.005)
        assert len(results) == 1
        assert results[0].code == "eligibility_changed"
        assert executions(repository) == []


def test_recovery_at_exact_grace_boundary_admits_original_due(schedule, db_app, scheduler_clock):
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(seconds=3600)
    repository = OperationRepository()
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as replacement:
        assert replacement.ready.wait(10)
        assert [row.scheduled_for for row in wait_for_fire(repository, admitted)] == [NOW]


def test_recovery_across_dst_fold_advances_by_utc_instant(schedule):
    db.session.refresh(schedule)  # Load the saved definition before setting the historical test clock.
    schedule.schedule_type, schedule.schedule_value = "cron", "30 1 * * *"
    schedule.timezone = "America/New_York"
    # The fold below is a fixed date; the fixture's timestamps follow the clock.
    schedule.created_at = schedule.recovery_start_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    schedule.definition_changed_at = schedule.created_at
    cadence = build_cadence(schedule)

    class BoundedTrigger:
        calls = 0

        def get_next_fire_time(self, previous, now):
            self.calls += 1
            assert self.calls < 65, "A one-hour recovery window must not repeat a DST fold forever"
            return cadence.trigger.get_next_fire_time(previous, now)

    now = datetime(2026, 11, 1, 6, 45, tzinfo=timezone.utc)
    bounded = replace(cadence, trigger=BoundedTrigger())
    assert recoverable_fire(schedule, bounded, now, grace_seconds=GRACE_SECONDS) == datetime(
        2026, 11, 1, 6, 30, tzinfo=timezone.utc
    )


def test_new_interval_anchor_is_phase_origin_and_first_period_can_recover(schedule, db_app, scheduler_clock):
    schedule.created_at = schedule.updated_at = schedule.definition_changed_at = NOW
    db.session.commit()
    scheduler_clock[0] = NOW + timedelta(minutes=5)
    cadence = build_cadence(schedule)
    assert recoverable_fire(schedule, cadence, scheduler_clock[0], grace_seconds=GRACE_SECONDS) is None
    repository = OperationRepository()
    with runtime(db_app, repository, scheduler_clock) as replacement:
        assert replacement.ready.wait(10)
        time.sleep(0.03)
        assert executions(repository) == []
        registration = replacement.registration_snapshot([schedule.id])["registrations"][str(schedule.id)]
        assert datetime.fromisoformat(registration["next_run_at"]) == NOW + timedelta(days=1)
    scheduler_clock[0] = NOW + timedelta(days=1, minutes=5)
    admitted = Event()
    with runtime(db_app, repository, scheduler_clock, admitted=admitted) as restarted:
        assert restarted.ready.wait(10)
        assert [row.scheduled_for for row in wait_for_fire(repository, admitted)] == [NOW + timedelta(days=1)]


@pytest.mark.parametrize(("now", "registered"), [
    (datetime(2034, 2, 1, tzinfo=timezone.utc), False),
    (datetime(2034, 4, 1, tzinfo=timezone.utc), True),
    (datetime(2044, 2, 29, 9, 5, tzinfo=timezone.utc), True),  # Due five minutes ago, and next in 2072.
])
def test_a_stored_cron_needs_a_date_within_ten_years(schedule, db_app, scheduler_clock, now, registered):
    schedule.schedule_type = "cron"
    schedule.schedule_value = "0 9 29 2 mon"  # 29 February is a Monday in 2044.
    db.session.commit()
    scheduler_clock[0] = now
    with runtime(db_app, OperationRepository(), scheduler_clock) as worker:
        assert worker.ready.wait(10)
        job = worker._scheduler.get_job(f"schedule_{schedule.id}")
        assert (job is not None) is registered
        assert worker.metrics.get("invalid_schedules", 0) == (0 if registered else 1)
        # An end date would differ at the next refresh, which would then replace the job.
        assert job is None or job.trigger.end_date is None


def test_subhour_legacy_cron_is_unregistered_and_a_stale_callback_skips(schedule, db_app, scheduler_clock):
    schedule.schedule_type = "cron"
    schedule.schedule_value = "*/10 * * * *"
    db.session.commit()
    repository = OperationRepository()
    with runtime(db_app, repository, scheduler_clock) as worker:
        assert worker.ready.wait(10)
        assert worker.registration_snapshot([schedule.id])["registrations"][str(schedule.id)] is None
        assert worker.metrics["invalid_schedules"] == 1
        stale = admit_scheduled(repository, schedule.id, "previously-installed-cadence", NOW)
        assert (stale.state, stale.code) == ("skipped", "invalid_schedule")
        assert executions(repository) == []


@pytest.mark.parametrize("before", [
    datetime(2027, 4, 3, 14, 30, tzinfo=timezone.utc),   # first 01:30 before the half-hour fold
    datetime(2027, 10, 2, 15, 0, tzinfo=timezone.utc),  # 01:30 before the half-hour jump
])
def test_hourly_cron_keeps_elapsed_minimum_across_fractional_dst_and_restart(schedule, before):
    schedule.schedule_type, schedule.schedule_value = "cron", "30 * * * *"
    schedule.timezone = "Australia/Lord_Howe"
    trigger = build_cadence(schedule).trigger
    first = trigger.get_next_fire_time(None, before)
    assert first.astimezone(timezone.utc) == before
    for previous in (first, None):
        after = trigger.get_next_fire_time(previous, before + timedelta(seconds=1))
        assert after.astimezone(timezone.utc) == before + timedelta(minutes=90)


def test_workspace_pause_and_resume_skip_the_paused_slot_across_worker_restart(
    schedule, db_app, scheduler_clock, monkeypatch,
):
    from raccoon.services.workspace_control import set_workspace_paused

    class ControlDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return scheduler_clock[0].astimezone(tz)

    monkeypatch.setattr("raccoon.services.workspace_control.datetime", ControlDateTime)
    schedule.definition_changed_at = schedule.created_at
    db.session.commit()
    repository = OperationRepository()
    schedule_id, workspace_id = schedule.id, schedule.workspace_id

    def registration(worker):
        return worker.registration_snapshot([schedule_id])["registrations"][str(schedule_id)]

    def transition(paused):
        with Session(repository.engine) as storage, storage.begin():
            status = set_workspace_paused(storage, workspace_id, paused)
        assert status.state == ("paused" if paused else "active")

    with runtime(db_app, repository, scheduler_clock) as original:
        assert original.ready.wait(10)
        assert datetime.fromisoformat(registration(original)["next_run_at"]) == NOW

        applied = []

        # Use the postcommit notification path used by the real API. It ignores an error in the poke,
        # so the result is checked after the commit.
        def refresh(_app):
            applied.append(original.wait_applied(original.request_refresh(), 10))

        with monkeypatch.context() as mock:
            mock.setattr("raccoon.services.schedule_notifications.poke", refresh)
            transition(True)
        assert applied == [True]
        assert registration(original) is None

    scheduler_clock[0] = NOW + timedelta(minutes=5)
    with runtime(db_app, repository, scheduler_clock) as restarted:
        assert restarted.ready.wait(10)
        assert registration(restarted) is None
        assert executions(repository) == []

    transition(False)
    with runtime(db_app, repository, scheduler_clock) as resumed:
        assert resumed.ready.wait(10)
        assert datetime.fromisoformat(registration(resumed)["next_run_at"]) == NOW + timedelta(days=1)
        assert executions(repository) == []
        with Session(repository.engine) as storage:
            assert storage.get(type(schedule), schedule_id).is_enabled is True
