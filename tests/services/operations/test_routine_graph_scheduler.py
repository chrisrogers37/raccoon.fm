"""Approved graphs run through the real worker scheduler: one anchor timer, no stale secondaries, durable children."""

import logging
import time
from datetime import timedelta
from threading import Event

import pytest

from shuffify.models import RoutineGraphRun, Schedule, db
from shuffify.models.db import DeferredScheduleFire, JobExecution
from shuffify.services import schedule_notifications
from shuffify.services.operations.repository import OperationRepository
from shuffify.services.routine_graph_activation import accept_reviewed_graph, review_graph
from shuffify.services.routine_graph_runtime import advance_graphs
from shuffify.services.schedule_fire_outcomes import process_scheduled_fire
from shuffify.services.scheduled_admission import build_cadence
from shuffify.services.worker_scheduler import WorkerScheduler
from tests.services.operations.test_routine_graph_runtime import (
    done,
    job_for,
    legacy_job,
    nodes,
    saved_schedule,
    states,
)
from tests.services.operations.test_routine_graph_runtime import world as world  # noqa: F401
from tests.services.operations.test_scheduled_admission import NOW
from tests.services.operations.test_scheduler_recovery import scheduler_clock as scheduler_clock  # noqa: F401
from tests.services.test_routine_graph_activation import graph_args

CREATED = NOW - timedelta(days=2)
SHAPE = [(1, []), (2, [1])]


@pytest.fixture(autouse=True)
def scheduler_database(tmp_path, monkeypatch):
    # The scheduler, timer executor and test thread need separate transactions.
    # A shared in-memory SQLite connection lets a read roll back another thread's admission.
    from config import TestConfig

    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'scheduler.db'}")


@pytest.fixture(autouse=True)
def no_provider(monkeypatch):
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **kw: pytest.fail("Provider reached"))


def save(world, shape=SHAPE):
    rows = {}
    for node, _ in shape:
        row = saved_schedule(world.id, f"t{node}")
        row.created_at = row.definition_changed_at = CREATED
        rows[node] = row
    db.session.add_all(rows.values())
    db.session.commit()
    return {node: row.id for node, row in rows.items()}


def approve(world, bindings, shape=SHAPE):
    args = graph_args(*[(node, deps, None) for node, deps in shape])
    digest = review_graph(db.session, world.id, args, bindings)["digest"]
    accept_reviewed_graph(db.session, world.id, args, bindings, request_key="k", approved_digest=digest,
                          now=NOW - timedelta(hours=1))
    db.session.commit()


def worker(app, repository, clock, **kwargs):
    app.config.update(SCHEDULER_ENABLED=True)
    return WorkerScheduler(app, repository, clock=lambda: clock[0], **kwargs)


def timers(runner):
    return {job.id for job in runner._scheduler.get_jobs() if job.id.startswith("schedule_")}


def fire(runner, schedule_id):
    """Deliver one hand-made callback while the clock stays before the slot, so no real timer also fires."""
    fingerprint = build_cadence(db.session.get(Schedule, schedule_id)).fingerprint
    return runner._fire(schedule_id, fingerprint, runner._generation, scheduled_for=NOW)


def refreshed(runner):
    assert runner.wait_applied(runner.request_refresh(), 3)


def test_approval_replaces_the_secondary_timer_and_review_changes_nothing(world, db_app, scheduler_clock, monkeypatch):
    bindings = save(world)
    pokes = []
    monkeypatch.setattr(schedule_notifications, "poke", pokes.append)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        assert runner.ready.wait(2)
        both = {f"schedule_{bindings[1]}", f"schedule_{bindings[2]}"}
        assert timers(runner) == both
        args = graph_args(*[(node, deps, None) for node, deps in SHAPE])
        review_graph(db.session, world.id, args, bindings)
        refreshed(runner)
        assert timers(runner) == both and not pokes
        approve(world, bindings)
        assert pokes  # the membership rows alone, with no Schedule change, ask the worker to refresh
        refreshed(runner)
        assert timers(runner) == {f"schedule_{bindings[1]}"}


def test_an_old_secondary_callback_never_starts_work(world, db_app, scheduler_clock):
    bindings = save(world)
    approve(world, bindings)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        assert runner.ready.wait(2)
        assert timers(runner) == {f"schedule_{bindings[1]}"}
        result = fire(runner, bindings[2])  # a callback queued before approval
        assert (result.state, result.code) == ("skipped", "secondary_timer")
    assert JobExecution.query.count() == 0 and RoutineGraphRun.query.count() == 0


def test_one_due_occurrence_admits_the_root_with_its_run_and_a_repeat_is_safe(world, db_app, scheduler_clock):
    bindings = save(world)
    approve(world, bindings)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        assert runner.ready.wait(2)
        first = fire(runner, bindings[1])
        again = fire(runner, bindings[1])
    assert first.state == again.state == "admitted" and first.operation_id == again.operation_id
    assert JobExecution.query.count() == 1 and RoutineGraphRun.query.count() == 1
    run = RoutineGraphRun.query.one()
    assert nodes(run.id)[1].operation_id == first.operation_id and states(run.id) == {1: "admitted", 2: "waiting"}


def test_a_standalone_job_from_before_approval_is_not_adopted_by_the_graph(world, db_app, scheduler_clock):
    bindings = save(world)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        assert runner.ready.wait(2)
        assert fire(runner, bindings[1]).state == "admitted"  # an ordinary timer fire
        approve(world, bindings)
        assert fire(runner, bindings[1]).code == "standalone_replay"
    assert JobExecution.query.count() == 1 and RoutineGraphRun.query.count() == 0


def test_children_follow_a_verified_root_through_the_scheduler_and_a_restart(world, db_app, scheduler_clock):
    repository = OperationRepository()
    bindings = save(world)
    approve(world, bindings)
    admitted = Event()
    with worker(db_app, repository, scheduler_clock, wake_callback=admitted.set) as first:
        assert first.ready.wait(2)
        scheduler_clock[0] = NOW + timedelta(seconds=1)
        first._scheduler.wakeup()  # the real timer, not a hand-made fire
        assert admitted.wait(3)
    anchor_job = job_for(bindings, 1, NOW)
    assert anchor_job is not None and job_for(bindings, 2, NOW) is None
    run_id = RoutineGraphRun.query.one().id
    done(repository, anchor_job)  # finishes while no worker is running

    child = Event()
    with worker(db_app, OperationRepository(), scheduler_clock, wake_callback=child.set) as restarted:
        assert restarted.ready.wait(2)
        assert child.wait(3)
        assert job_for(bindings, 2, NOW) is not None
        time.sleep(0.2)
    assert states(run_id) == {1: "succeeded", 2: "admitted"}
    assert JobExecution.query.count() == 2


def test_graph_failures_back_off_quietly_and_recover(world, db_app, scheduler_clock, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("secret playlist name")

    # Never started: a live worker thread would also advance graphs and reset the backoff.
    runner = worker(db_app, OperationRepository(), scheduler_clock)
    monkeypatch.setattr("shuffify.services.worker_scheduler.advance_graphs", broken)
    with caplog.at_level(logging.WARNING):
        runner._advance_graphs()
        runner._advance_graphs()
    assert runner._graph_failures == 2 and runner.metrics["graph_failures"] == 2
    reconcile = [r for r in caplog.records if "reconcile" in r.getMessage()]
    assert len(reconcile) == 1 and "secret" not in reconcile[0].getMessage()
    assert runner._graph_next > time.monotonic()
    monkeypatch.setattr("shuffify.services.worker_scheduler.advance_graphs", lambda *a, **k: 0)
    runner._advance_graphs()
    assert runner._graph_failures == 0


@pytest.mark.parametrize("history_only", [False, True])
def test_a_late_secondary_callback_records_no_missed_run_for_an_approved_graph(
    world, db_app, history_only,
):
    bindings = save(world)
    approve(world, bindings)
    late = NOW + timedelta(hours=2)  # long past the grace window of the 09:xx slot
    secondary = db.session.get(Schedule, bindings[2])
    cadence = build_cadence(secondary).fingerprint
    blocker = legacy_job(OperationRepository(), bindings[1], NOW - timedelta(days=1))
    db.session.add(DeferredScheduleFire(
        schedule_id=bindings[2], scheduled_for=NOW, cadence=cadence, blocking_operation_id=blocker))
    db.session.commit()
    with db_app.app_context():
        result = process_scheduled_fire(
            OperationRepository(), bindings[2], cadence, NOW,
            clock=lambda: late, is_leader=lambda: True, default_timezone="UTC", history_only=history_only,
        )
        assert (result.state, result.code) == ("skipped", "secondary_timer")
    # Only the unrelated earlier blocker exists: no missed-run history, and the waiter's own row is cleaned up.
    assert [job.id for job in JobExecution.query.all()] == [blocker] and RoutineGraphRun.query.count() == 0
    assert db.session.get(DeferredScheduleFire, (bindings[2], NOW)) is None


def defer_anchor(world, db_app, scheduler_clock, repository, shape):
    """Approve ``shape`` and let the real worker defer the anchor's slot behind an older held job."""
    bindings = save(world, shape)
    approve(world, bindings, shape)
    blocker = legacy_job(repository, bindings[1], NOW - timedelta(days=1))  # holds the anchor's playlist
    with worker(db_app, repository, scheduler_clock) as runner:
        assert runner.ready.wait(2)
        deferred = fire(runner, bindings[1])
        assert (deferred.state, deferred.code) == ("deferred", "busy")
    return bindings, blocker


def retry(repository, anchor_id, now, explicit=True):
    fingerprint = build_cadence(db.session.get(Schedule, anchor_id)).fingerprint
    return process_scheduled_fire(
        repository, anchor_id, fingerprint, NOW, clock=lambda: now, is_leader=lambda: True,
        default_timezone="UTC", retry=explicit)


def test_a_busy_anchor_does_not_hold_the_other_root_and_its_retry_joins_the_same_run_after_a_restart(
    world, db_app, scheduler_clock,
):
    repository = OperationRepository()
    bindings, blocker = defer_anchor(world, db_app, scheduler_clock, repository, [(1, []), (2, []), (3, [1, 2])])
    run_id = RoutineGraphRun.query.one().id
    assert advance_graphs(OperationRepository()) == 1 and advance_graphs(OperationRepository()) == 0
    assert job_for(bindings, 1, NOW) is None and job_for(bindings, 2, NOW) is not None
    assert states(run_id) == {1: "waiting", 2: "admitted", 3: "waiting"}
    done(repository, blocker)
    done(repository, job_for(bindings, 2, NOW))
    assert advance_graphs(OperationRepository()) == 0 and job_for(bindings, 3, NOW) is None  # the anchor is not done

    attached = retry(OperationRepository(), bindings[1], NOW + timedelta(seconds=30))
    assert attached.state == "admitted"
    done(repository, attached.operation_id)
    assert advance_graphs(OperationRepository()) == 1
    assert RoutineGraphRun.query.count() == 1 and DeferredScheduleFire.query.count() == 0
    assert nodes(run_id)[1].operation_id == attached.operation_id and states(run_id)[3] == "admitted"
    assert JobExecution.query.count() == 4  # blocker, two roots, one join


def test_a_terminally_skipped_anchor_blocks_the_join_and_leaves_the_other_branch_running(
    world, db_app, scheduler_clock,
):
    repository = OperationRepository()
    bindings, _ = defer_anchor(world, db_app, scheduler_clock, repository, [(1, []), (2, []), (3, [1, 2]), (4, [2])])
    run_id = RoutineGraphRun.query.one().id
    assert advance_graphs(repository) == 1
    done(repository, job_for(bindings, 2, NOW))
    assert advance_graphs(repository) == 1
    assert states(run_id) == {1: "waiting", 2: "succeeded", 3: "waiting", 4: "admitted"}
    final = retry(repository, bindings[1], NOW + timedelta(hours=1, seconds=1))
    assert (final.state, final.code) == ("skipped", "busy")
    assert advance_graphs(repository) == 0
    assert states(run_id) == {1: "blocked", 2: "succeeded", 3: "blocked", 4: "admitted"}
    assert job_for(bindings, 1, NOW) is None and job_for(bindings, 3, NOW) is None


@pytest.mark.parametrize("explicit", [True, False], ids=["explicit_retry", "catch_up"])
def test_a_full_workspace_keeps_the_deferred_anchor_until_capacity_frees_before_its_deadline(
    world, db_app, scheduler_clock, explicit,
):
    repository = OperationRepository()
    bindings, blocker = defer_anchor(world, db_app, scheduler_clock, repository, [(1, []), (2, []), (3, [1, 2])])
    run_id = RoutineGraphRun.query.one().id
    assert advance_graphs(repository) == 1
    other_root = job_for(bindings, 2, NOW)
    done(repository, blocker)
    extra = []
    for index in range(3):  # the other root plus these three leave one slot, which one more job takes
        row = saved_schedule(world.id, f"x{index}")
        row.created_at = row.definition_changed_at = NOW - timedelta(days=2)
        db.session.add(row)
        db.session.commit()
        extra.append(legacy_job(repository, row.id, NOW - timedelta(days=1, hours=index + 1)))
    row = saved_schedule(world.id, "xlast")
    row.created_at = row.definition_changed_at = NOW - timedelta(days=2)
    db.session.add(row)
    db.session.commit()
    extra.append(legacy_job(repository, row.id, NOW - timedelta(days=2)))  # the fifth outstanding operation
    pending = db.session.get(DeferredScheduleFire, (bindings[1], NOW))
    held_by = pending.blocking_operation_id

    full = retry(repository, bindings[1], NOW + timedelta(seconds=30), explicit)
    assert (full.state, full.code) == ("deferred", "busy")
    db.session.expire_all()
    pending = db.session.get(DeferredScheduleFire, (bindings[1], NOW))
    assert pending is not None and pending.blocking_operation_id == held_by
    assert job_for(bindings, 1, NOW) is None and states(run_id)[1] == "waiting" and RoutineGraphRun.query.count() == 1

    done(repository, extra[0])  # capacity frees before the deadline
    attached = retry(repository, bindings[1], NOW + timedelta(seconds=60), explicit)
    assert attached.state == "admitted"
    assert job_for(bindings, 1, NOW) == attached.operation_id and nodes(run_id)[1].operation_id == attached.operation_id
    assert RoutineGraphRun.query.count() == 1 and DeferredScheduleFire.query.count() == 0
    assert JobExecution.query.filter_by(schedule_id=bindings[1], scheduled_for=NOW).count() == 1
    done(repository, other_root)
    assert advance_graphs(repository) == 0 and states(run_id)[3] == "waiting"  # joins only after the anchor is done


def test_a_full_workspace_after_the_deadline_ends_the_deferred_anchor_as_before(world, db_app, scheduler_clock):
    repository = OperationRepository()
    bindings, blocker = defer_anchor(world, db_app, scheduler_clock, repository, [(1, []), (2, []), (3, [1, 2])])
    run_id = RoutineGraphRun.query.one().id
    done(repository, blocker)
    for index in range(5):
        row = saved_schedule(world.id, f"y{index}")
        row.created_at = row.definition_changed_at = NOW - timedelta(days=2)
        db.session.add(row)
        db.session.commit()
        legacy_job(repository, row.id, NOW - timedelta(days=1, hours=index + 1))
    final = retry(repository, bindings[1], NOW + timedelta(hours=1, seconds=1))
    assert final.state == "skipped"
    assert advance_graphs(repository) >= 0 and states(run_id)[1] == "blocked"
