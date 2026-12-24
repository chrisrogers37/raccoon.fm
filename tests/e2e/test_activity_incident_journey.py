"""Activity qualifies without mail against a real worker, PostgreSQL and loopback Spotify."""

import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config import HarnessConfig
from raccoon import create_app
from raccoon.models.activity_email import ActivityEmailDelivery
from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import JobExecution, RoutineActivationReceipt, Schedule
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.activity_deliveries import drain_activity_deliveries, reconcile_activity_email
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.scheduled_admission import GRACE_SECONDS, build_cadence, recoverable_fire, recovery_evidence
from raccoon.services.worker_control import WorkerControlClient
from tests.e2e.conftest import APP, App, pid
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_reviewed_operation_restore import edit_outside_raccoon
from tests.paths import api_path
from tests.routine_flow import add_playlist_source, create_routine, save_setup, set_routine_enabled

DAY = timedelta(days=1)
LONG = pid("alice-long-haul")
MIX = pid("alice-morning-mix")
SOURCE = pid("bob-finds")


def eventually(read, *, timeout=45):
    until = time.monotonic() + timeout
    while True:
        value = read()
        if value:
            return value
        assert time.monotonic() < until, f"Timed out waiting for {read.__name__}"
        time.sleep(.5)


@pytest.fixture
def database(record_property):
    HarnessConfig.assert_safe()
    assert getattr(socket, "RACCOON_NETGUARD_ACTIVE", False)
    assert HarnessConfig.EMAIL_TRANSPORT_BACKEND == "disabled"
    engine = create_engine(HarnessConfig.SQLALCHEMY_DATABASE_URI, poolclass=NullPool)
    try:
        yield engine
        with create_app("harness").app_context():
            assert reconcile_activity_email() == 0
            assert not any(drain_activity_deliveries().values())
        with Session(engine) as storage:
            intents, attempts = storage.execute(select(
                func.count(ActivityEmailDelivery.id), func.coalesce(func.sum(ActivityEmailDelivery.attempts), 0),
            )).one()
            assert (intents, attempts) == (0, 0)
            record_property("mail_disabled_outbox_intents", intents)
            record_property("mail_disabled_submission_attempts", attempts)
    finally:
        engine.dispose()


def control():
    # Five seconds is the most the client accepts.
    return WorkerControlClient(
        url=os.environ["WORKER_CONTROL_URL"], token=os.environ["WORKER_CONTROL_TOKEN"], timeout=5,
    )


def three_days():
    # Align the middle ("Tuesday") slot with the real restart's clock. Only
    # the two adjacent days' admissions use an injected time.
    tue = datetime.now(timezone.utc).replace(second=0, microsecond=0) - timedelta(minutes=2)
    return tue - DAY, tue, tue + DAY


def create_daily(client, target, due, **kwargs):
    return create_routine(client, target, timing={"kind": "daily", "time": due.strftime("%H:%M"), "timezone": "UTC"},
                          **kwargs)["id"]


@pytest.fixture
def hold_slot():
    """Order simulated days without pausing the worker or the rest of its scheduler."""
    with ExitStack() as locks:
        def hold(engine, schedule_id, due):
            storage = locks.enter_context(Session(engine))
            # Take only this scheduled fire's PostgreSQL key. Holding a full
            # scheduled_fire_transaction would also lock Monday's workspace.
            OperationRepository(engine)._admission_locks(
                storage, targets=(), workspace_id=None, request_key=None, schedule_id=schedule_id, scheduled_for=due,
            )
            return storage.commit

        yield hold


def existing_before_monday(engine, ids, monday):
    # The test provisions these real, API-activated definitions today. Seed
    # only their eligibility dates to model routines already active last week.
    # Executions, holds, feed entries and outbox data all come from producers.
    assert control().refresh(wait=5)
    since = monday - DAY
    with Session(engine) as storage, storage.begin():
        for routine in storage.scalars(select(Schedule).where(Schedule.id.in_(ids))):
            storage.execute(update(RoutineActivationReceipt).where(
                RoutineActivationReceipt.workspace_id == routine.workspace_id,
                RoutineActivationReceipt.schedule_id == routine.id,
                RoutineActivationReceipt.schedule_created_at == routine.created_at,
            ).values(accepted_at=since, schedule_created_at=since))
            storage.execute(update(Schedule).where(Schedule.id == routine.id).values(
                created_at=since, definition_changed_at=since, recovery_start_at=since,
            ))
            storage.execute(update(WorkspaceControl).where(
                WorkspaceControl.workspace_id == routine.workspace_id, WorkspaceControl.state == "active",
            ).values(changed_at=since))


def fire(engine, schedule_id, due):
    with Session(engine) as storage:
        cadence = build_cadence(storage.get(Schedule, schedule_id)).fingerprint
    return process_scheduled_fire(OperationRepository(engine), schedule_id, cadence, due,
                                  clock=lambda: due + timedelta(seconds=30), is_leader=lambda: True,
                                  default_timezone="UTC")


def run(client, engine, schedule_id, due):
    command = fire(engine, schedule_id, due)
    assert command.state == "admitted", command
    return client.wait_operation(api_path(f"/operations/{command.operation_id}"), command.operation_id)


def writes(fake):
    return [item["operation"] for item in fake.calls() if item["operation"] in (
        "PUT /playlists/{playlist_id}/items", "POST /playlists/{playlist_id}/items",
        "DELETE /playlists/{playlist_id}/items",
    )]


def partial(client, operation):
    def open_entry():
        entry = client.ok("get", f"/activity/feed/run/{operation['id']}")["entry"]
        return entry if entry and entry["state"] == "open" else None

    entry = eventually(open_entry)
    assert (entry["type"], entry["run"]["id"]) == ("routine_partial", operation["id"])
    return entry


def restart_worker(ids):
    """Restart only this checkout's guarded worker and wait for a new leader."""
    ctl = control()
    old = ctl.registrations(ids)
    assert old["leader"] and old["scheduler_running"]
    state = Path(__file__).resolve().parents[2] / ".harness"
    pidfile = state / "worker.pid"
    previous = int(pidfile.read_text())
    command = subprocess.check_output(["ps", "-p", str(previous), "-o", "command="], text=True)
    assert "-m raccoon.worker" in command
    os.kill(previous, signal.SIGTERM)
    eventually(lambda: ctl.health() is None)
    with (state / "worker.log").open("ab") as log:
        worker = subprocess.Popen([sys.executable, "-m", "raccoon.worker"], cwd=state.parent,
                                  stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    pidfile.write_text(str(worker.pid) + "\n")

    def new_registrations():
        assert worker.poll() is None
        observed = ctl.registrations(ids)
        return observed if observed and observed["leader"] and observed["scheduler_running"] else None

    current = eventually(new_registrations)
    assert current["worker_id"] != old["worker_id"] and current["generation"] != old["generation"]


def restart_inside_held_slot(engine, held_ids, ids, tue):
    """Prove the new leader starts while these held slots are still eligible for recovery."""
    with Session(engine) as storage:
        routines = storage.scalars(select(Schedule).where(Schedule.id.in_(held_ids))).all()
        latest, activations = recovery_evidence(storage, routines)
        for item in routines:
            assert recoverable_fire(item, build_cadence(item), datetime.now(timezone.utc),
                                    latest=latest.get(item.id), activation_at=activations.get(item.id),
                                    grace_seconds=GRACE_SECONDS) == tue
    restart_worker(ids)
    assert timedelta(0) < datetime.now(timezone.utc) - tue < timedelta(seconds=GRACE_SECONDS)
    # The new leader observed Tuesday and advanced both recurring jobs.

    def caught_up():
        rows = control().registrations(ids)["registrations"]
        return all(rows[str(sid)] and datetime.fromisoformat(rows[str(sid)]["next_run_at"]) > tue for sid in ids)

    eventually(caught_up)


@contextmanager
def unavailable_schedule_finalization(engine, schedule_id):
    """Refuse this routine's final local history update after verified provider writes."""
    assert type(schedule_id) is int and schedule_id > 0
    with engine.begin() as conn:
        conn.exec_driver_sql(
            "ALTER TABLE schedules ADD CONSTRAINT gate_a_unavailable_history "
            f"CHECK (id <> {schedule_id} OR last_run_at IS NULL) NOT VALID"
        )
    try:
        yield
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql("ALTER TABLE schedules DROP CONSTRAINT gate_a_unavailable_history")


def verified_partial_hold(client, engine, schedule_id, monday_due):
    with unavailable_schedule_finalization(engine, schedule_id):
        operation = run(client, engine, schedule_id, monday_due)
    assert operation["state"] == "needs_attention"
    assert operation["result"]["error_code"] == "terminal_finalization_failed"
    return operation, partial(client, operation)


@pytest.fixture
def owner_page(browser, alice):
    visit = Visit(browser, "desktop")
    try:
        visit.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
        yield visit.page
    finally:
        visit.close()


def test_verified_partial_hold_survives_review_and_tuesday_restart(
    alice, fake, database, owner_page, record_property, hold_slot,
):
    mon, tue, wed = three_days()
    bob = App("bob", fake.display_name("bob"))
    routine = create_daily(alice, LONG, tue)
    overlap = create_daily(alice, LONG, tue)
    unrelated = create_daily(alice, MIX, tue)
    ids = [routine, overlap, unrelated]
    release = {sid: hold_slot(database, sid, tue) for sid in ids}
    existing_before_monday(database, ids, mon)
    before = fake.uris(LONG)
    initial_writes = writes(fake)
    monday, entry = verified_partial_hold(alice, database, routine, mon)
    after = fake.uris(LONG)
    assert sorted(after) == sorted(before) and after != before
    assert monday["result"]["result_detail"]["steps"][0]["resources"][0]["status"] == "complete"
    assert bob.ok("get", f"/activity/feed/{entry['id']}")["entry"] is None
    review_path = f"/playlist/{LONG}/operation-review"
    assert alice.ok("get", review_path)["review"]
    zero = writes(fake)
    record_property("monday_verified_shuffle_batches", len(zero) - len(initial_writes))
    owner_page.goto(f"{APP}/activity#entry-{entry['id']}")
    owner_page.get_by_role("button", name="Mark reviewed").click()
    owner_page.get_by_text("Reviewed", exact=True).first.wait_for()
    assert writes(fake) == zero
    release[routine]()
    release[overlap]()
    for sid in (routine, overlap, routine):
        assert fire(database, sid, tue).code == "needs_attention"
    assert writes(fake) == zero
    release[unrelated]()
    assert run(alice, database, unrelated, tue)["state"] == "succeeded"
    assert len(writes(fake)) > len(zero)
    record_property("tuesday_unrelated_playlist_writes", len(writes(fake)) - len(zero))
    held_order = fake.uris(LONG)
    zero = writes(fake)
    owner_page.get_by_role("link", name="Review playlist in Workshop").click()
    owner_page.wait_for_url(f"{APP}/workshop/{LONG}")
    owner_page.get_by_role("button", name="Playlist tools", exact=True).click()
    owner_page.get_by_role("button", name="Review playlist hold").click()
    owner_page.get_by_role("button", name="Keep current playlist and release hold").click()
    owner_page.get_by_text("Released the reviewed hold on this playlist.").wait_for()
    assert alice.ok("get", review_path)["review"] is None
    restart_inside_held_slot(database, [routine, overlap], ids, tue)
    for sid in (routine, overlap):
        assert fire(database, sid, tue).code == "needs_attention"
    assert writes(fake) == zero and fake.uris(LONG) == held_order
    record_property("tuesday_writes_after_release_restart_and_replay", len(writes(fake)) - len(zero))
    with Session(database) as storage:
        jobs = storage.scalars(select(JobExecution).where(JobExecution.schedule_id.in_((routine, overlap)))).all()
        assert sorted(j.schedule_id for j in jobs if j.started_at == tue and j.status == "skipped") == sorted(
            (routine, overlap),
        )
        assert not any(j.scheduled_for == tue for j in jobs)
        openings = storage.scalars(select(WorkspaceFeedEvent).where(WorkspaceFeedEvent.transition == "opened")).all()
        assert [(o.execution_id, o.type) for o in openings] == [(monday["id"], "routine_partial")]
        record_property("opening_events_through_restart", len(openings))
        record_property("tuesday_held_dispositions", sum(j.started_at == tue and j.status == "skipped" for j in jobs))
    wednesday = run(alice, database, routine, wed)
    assert wednesday["state"] == "succeeded"
    assert sorted(fake.uris(LONG)) == sorted(held_order) and writes(fake) != zero
    done = writes(fake)
    record_property("wednesday_verified_shuffle_batches", len(done) - len(zero))
    assert fire(database, routine, wed).operation_id == wednesday["id"] and writes(fake) == done
    assert alice.ok("get", f"/activity/feed/{entry['id']}")["entry"]["state"] == "reviewed"


def test_verified_partial_without_hold_leaves_tuesday_eligible(alice, fake, database, record_property, hold_slot):
    mon, tue, _ = three_days()
    linked = alice.write(f"/playlist/{MIX}/raid-link", json={"create_new": True, "target_playlist_name": "Morning Mix"})
    collection = linked["raid_link"]["raid_playlist_id"]
    add_playlist_source(alice, MIX, SOURCE)
    save_setup(alice, MIX, [{"op": "set_drip", "drip_enabled": True}])
    routine = create_daily(alice, MIX, tue, job_type="raid_and_drip")
    release = hold_slot(database, routine, tue)
    set_routine_enabled(alice, routine, False)
    save_setup(alice, MIX, [{"op": "set_drip", "drip_enabled": False}])
    # A persisted composite can outlive its Drip setting. The live worker
    # must retain the completed Collect and report the later closed gate.
    with Session(database) as storage, storage.begin():
        storage.execute(update(Schedule).where(Schedule.id == routine).values(is_enabled=True))
    existing_before_monday(database, [routine], mon)
    monday = run(alice, database, routine, mon)
    assert monday["state"] == "failed" and fake.uris(collection)
    entry = partial(alice, monday)
    collected = set(fake.uris(collection))
    previous = fake.uris(SOURCE)
    new_track = next(uri for uri in fake.uris(LONG) if uri not in collected | set(previous) | set(fake.uris(MIX)))
    edit_outside_raccoon("bob", SOURCE, [new_track, *previous])
    before_tuesday = writes(fake)
    release()
    tuesday = run(alice, database, routine, tue)
    assert len(writes(fake)) > len(before_tuesday) and set(fake.uris(collection)) - collected
    record_property("unheld_tuesday_writes", len(writes(fake)) - len(before_tuesday))
    assert tuesday["id"] != monday["id"] and tuesday["result"]["triggered_by"] == "scheduler"
    assert alice.ok("get", f"/activity/feed/{entry['id']}")["entry"]["state"] == "open"
