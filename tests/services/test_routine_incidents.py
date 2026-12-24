"""Independent projection from authoritative scheduled sources, including late corrections."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import JobExecution, Schedule, db
from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
from raccoon.services.activity_feed import lookup_entry
from raccoon.services.execution_result_service import build_execution_detail
from raccoon.services.routine_incidents import drain_routine_incidents, review_partial
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace

MON = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def make_schedule(storage, owner="first"):
    routine = Schedule(workspace_id=make_workspace(owner, session=storage).id,
                       job_type="shuffle", target_playlist_id="p", schedule_type="cron",
                       schedule_value="0 12 * * *", created_at=MON - DAY)
    storage.add(routine)
    storage.flush()
    routine.definition_changed_at = routine.created_at
    storage.flush()
    return routine


@pytest.fixture
def schedule(db_app):
    with db_app.app_context():
        yield make_schedule(db.session)


def skip(storage, schedule, day, code="busy", **facts):
    run = JobExecution(workspace_id=schedule.workspace_id, schedule_id=schedule.id, started_at=MON + DAY * day,
                       completed_at=MON + DAY * day + timedelta(hours=1), status="skipped",
                       result_json={"schedule_skip_code": code, **facts})
    storage.add(run)
    storage.flush()
    return run


def accepted(storage, schedule, day, *, manual=False):
    run = JobExecution(workspace_id=schedule.workspace_id, kind="schedule_run", state="queued",
                       status="queued", schedule_id=schedule.id, scheduled_for=None if manual else MON + DAY * day,
                       started_at=MON + DAY * day)
    storage.add(run)
    storage.flush()
    return run


def result(run_id, outcome, *, reason="write_rejected"):
    status = {"unverified": "unknown", "partial": "complete", "success": "complete",
              "unchanged": "failed", "restored": "restored"}[outcome]
    resource = {"resource": "p", "status": status, "dispatched": True,
                "affected_count": 2 if outcome in ("partial", "success") else 0}
    detail = build_execution_detail(operation="shuffle", execution_id=run_id,
                                    outcome={"unverified": "unknown", "success": "complete"}.get(outcome, "partial"),
                                    steps=[{"step": "shuffle", "status": status, "resources": [resource]}])
    return {"result_detail": detail, "execution_state": "recorded", "success": outcome == "success",
            "operation": {"resources": [resource]}, "error_code": None if outcome == "success" else reason}


def finish(storage, run, outcome, **kwargs):
    data = result(run.id, outcome, **kwargs)
    run.state = {"unverified": "needs_attention", "success": "succeeded", "restored": "rolled_back"}.get(
        outcome, "failed",
    )
    run.status = "success" if outcome == "success" else "failed"
    run.completed_at = run.started_at + timedelta(minutes=1)
    run.journal, run.result_json = {"result": data}, data["result_detail"]
    storage.flush()
    return run


def events(storage, transition):
    return storage.scalars(select(Event).where(Event.transition == transition).order_by(Event.id)).all()


def drain():
    for _ in range(12):
        if not drain_routine_incidents(db.session, limit=5):
            return
    pytest.fail("Replayed sources did not settle")


def test_partial_review_is_scoped_idempotent_and_independent_of_later_success(schedule):
    owner = schedule.workspace_id
    first = finish(db.session, accepted(db.session, schedule, 0), "partial")
    first.state = "needs_attention"
    skip(db.session, schedule, 1, "needs_attention", blocking_operation_id=first.id)
    finish(db.session, accepted(db.session, schedule, 2), "success")
    foreign = make_schedule(db.session, "foreign")
    skip(db.session, foreign, 1, "needs_attention", blocking_operation_id=first.id)
    finish(db.session, accepted(db.session, schedule, 2, manual=True), "partial")
    drain()
    opened, = events(db.session, "opened")
    entry = lookup_entry(db.session, owner, show_spotify=True, run_id=first.id)
    assert (entry["id"], entry["state"], entry["type"]) == (opened.root_id, "open", "routine_partial")
    held, = events(db.session, "held")
    assert held.root_id == entry["id"] and held.workspace_id == owner
    assert not review_partial(db.session, foreign.workspace_id, entry["id"])
    assert review_partial(db.session, owner, entry["id"])
    assert review_partial(db.session, owner, entry["id"])
    db.session.commit()
    assert len(events(db.session, "reviewed")) == 1
    assert lookup_entry(db.session, owner, show_spotify=True, entry_id=entry["id"])["state"] == "reviewed"
    assert db.session.get(JobExecution, first.id).state == "needs_attention"


def test_delete_schedule_expires_only_deleted_sqlite_slot_sources(schedule):
    from sqlalchemy import text

    from raccoon.services.scheduler_service import SchedulerService

    assert db.session.scalar(text("PRAGMA foreign_keys")) == 0
    expired = skip(db.session, schedule, 0).id
    kept = accepted(db.session, schedule, 1).id
    starter = skip(db.session, schedule, 2)
    starter.starter_outcome_version = 1
    starter_id = starter.id
    other = make_schedule(db.session, "other")
    other_skip = skip(db.session, other, 0).id
    db.session.commit()

    SchedulerService.delete_schedule(schedule.id, schedule.workspace_id)
    assert db.session.get(JobExecution, expired) is None and db.session.get(Slot, expired) is None
    for retained in (kept, starter_id, other_skip):
        assert db.session.get(JobExecution, retained) is not None and db.session.get(Slot, retained) is not None


def test_busy_source_correction_keeps_opening_and_recovers_to_one_miss(schedule):
    first = skip(db.session, schedule, 0)
    second = skip(db.session, schedule, 1)
    skip(db.session, schedule, 1)
    drain()
    opened, = events(db.session, "opened")
    assert opened.execution_id == second.id
    first_evidence, = events(db.session, "support")
    assert first_evidence.execution_id == first.id
    later = accepted(db.session, schedule, 0)
    drain()
    correction, = events(db.session, "corrected")
    assert (correction.execution_id, correction.root_id) == (later.id, opened.root_id)
    assert db.session.get(Event, opened.root_id).state == "resolved"
    third = skip(db.session, schedule, 2)
    drain()
    assert [e.execution_id for e in events(db.session, "opened")] == [second.id, third.id]
    assert len(events(db.session, "corrected")) == 1


def test_busy_gaps_and_different_misses_break_grouping_then_verified_recovery_closes(schedule):
    for day, code in [(0, "busy"), (2, "busy"), (3, "misfire"), (4, "busy")]:
        skip(db.session, schedule, day, code)
    drain()
    assert not events(db.session, "opened")
    skip(db.session, schedule, 5)
    third = skip(db.session, schedule, 6)
    success = finish(db.session, accepted(db.session, schedule, 7), "success")
    drain()
    opened, = events(db.session, "opened")
    resolved, = events(db.session, "resolved")
    repeated, = events(db.session, "repeat")
    assert (resolved.root_id, resolved.execution_id, repeated.execution_id) == (opened.root_id, success.id, third.id)


def test_unchanged_failures_require_same_reason_and_final_evidence(schedule):
    for day, reason in enumerate(["invalid_definition", "write_rejected", "write_rejected", "write_rejected"]):
        finish(db.session, accepted(db.session, schedule, day), "unchanged", reason=reason)
    legacy = accepted(db.session, schedule, 4)
    legacy.state, legacy.status, legacy.completed_at = "failed", "failed", legacy.started_at
    legacy.result_json = {"status": "failed", "error_code": "write_rejected"}
    rolled_back = finish(db.session, accepted(db.session, schedule, 5), "restored")
    drain()
    opening, = events(db.session, "opened")
    assert opening.type == "routine_unchanged_failure"
    assert db.session.get(Slot, legacy.id).outcome == "other"
    assert db.session.get(Slot, rolled_back.id).outcome == "restored"
    assert len(events(db.session, "repeat")) == 1


def test_terminal_downgrade_prioritizes_unknown_dispatched_effects_over_earlier_partial(schedule):
    run = finish(db.session, accepted(db.session, schedule, 0), "partial")
    drain()
    first, = events(db.session, "opened")
    data = result(run.id, "partial")
    data["operation"]["resources"].append({"resource": "other", "status": "unknown", "dispatched": True})
    run.state, run.journal = "needs_attention", {"result": data}
    drain()
    second = events(db.session, "opened")[1]
    assert first.root_id != second.root_id and second.type == "routine_unverified"
    assert events(db.session, "corrected")[0].root_id == first.root_id
    finish(db.session, accepted(db.session, schedule, 1), "unverified")
    finish(db.session, accepted(db.session, schedule, 2), "success")
    drain()
    assert len(events(db.session, "opened")) == 2
    assert [e.root_id for e in events(db.session, "repeat")] == [second.root_id]
    assert db.session.get(Event, second.root_id).state == "open"


def test_rolled_back_capture_and_projector_crash_can_resume_once(schedule, monkeypatch):
    from raccoon.services import routine_incidents

    first = finish(db.session, accepted(db.session, schedule, 0), "partial")
    db.session.commit()
    finish(db.session, accepted(db.session, schedule, 1), "partial")
    db.session.rollback()
    project = routine_incidents._project

    def stop_after_open(storage, source):
        project(storage, source)
        raise RuntimeError("worker stopped")

    with monkeypatch.context() as patch:
        patch.setattr(routine_incidents, "_project", stop_after_open)
        with pytest.raises(RuntimeError):
            drain_routine_incidents(db.session)
    db.session.rollback()
    assert not events(db.session, "opened")
    drain()
    opening, = events(db.session, "opened")
    assert opening.execution_id == first.id


@pytest.mark.integration
def test_postgres_concurrent_projectors_consume_repository_finish_once(postgres_repository):
    repo = postgres_repository
    with Session(repo.engine) as storage:
        schedule = make_schedule(storage)
        owner, schedule_id = schedule.workspace_id, schedule.id
        storage.commit()
    command = repo.enqueue(kind="schedule_run", workspace_id=owner, targets=["p"], payload={},
                           schedule_id=schedule_id, scheduled_for=MON)
    lease = repo.claim(operation_id=command.id)
    repo.finish(lease, "needs_attention", result=result(command.id, "unverified"))
    barrier = Barrier(2)

    def project(_):
        with Session(repo.engine) as storage:
            barrier.wait(timeout=10)
            return drain_routine_incidents(storage)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(project, range(2))) == 1
    with Session(repo.engine) as storage:
        opened, = events(storage, "opened")
        assert (opened.execution_id, opened.type) == (command.id, "routine_unverified")
        assert [run.id for run in storage.scalars(select(JobExecution))] == [command.id]


def test_same_owner_verified_restore_closes_only_the_unknown_run_and_never_reviews_partial(schedule):
    unknown = finish(db.session, accepted(db.session, schedule, 0), "unverified")
    partial = finish(db.session, accepted(db.session, schedule, 1), "partial")
    drain()

    for parent in (unknown, partial):
        child = JobExecution(workspace_id=schedule.workspace_id, kind="operation_restore", status="running",
                             state="running")
        db.session.add(child)
        db.session.flush()
        parent.journal = {**parent.journal, "runtime": {"restoration": {"operation_id": child.id}}}
        db.session.flush()
        child.journal = {"result": {"parent_operation_id": parent.id, "parent_resolution": "complete",
                                    "success": True}}
        child.state, child.status, child.completed_at = "succeeded", "success", MON + 3 * DAY
        drain()
    unknown_open, partial_open = events(db.session, "opened")
    assert db.session.get(Event, unknown_open.root_id).state == "resolved"
    assert db.session.get(Event, partial_open.root_id).state == "open"
    assert [e.root_id for e in events(db.session, "resolved")] == [unknown_open.root_id]
    assert not events(db.session, "reviewed")


def test_terminal_projection_masks_stale_detail_after_worker_downgrade():
    from raccoon.services.execution_result_service import terminal_schedule_detail

    data = result(19, "success")
    data["operation"]["resources"][0].update(status="unknown", affected_count=None)
    detail = terminal_schedule_detail(19, data, {})
    assert detail["outcome"] == "unknown"
    resource, = detail["steps"][0]["resources"]
    assert resource["status"] == "unknown" and "affected_count" not in resource
    assert "counts" not in detail["steps"][0]
    data["operation"]["resources"][0]["resource"] = "missing-from-old-summary"
    assert terminal_schedule_detail(19, data, {})["detail_status"] == "unavailable"


@pytest.mark.parametrize("outcome", ["busy", "unchanged", "unverified"])
@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def test_late_bridge_supersedes_redundant_opening_and_preserves_evidence(db_app, backend, outcome, request):
    repo = request.getfixturevalue("postgres_repository") if backend == "postgres" else None
    with db_app.app_context(), Session(repo.engine if repo else db.engine) as storage:
        routine = make_schedule(storage)

        def record(day):
            item = skip(storage, routine, day) if outcome == "busy" else finish(
                storage, accepted(storage, routine, day), outcome,
            )
            storage.commit()
            drain_routine_incidents(storage)
            return item

        def identities():
            return [(e.id, e.root_id, e.execution_id, e.transition) for e in storage.scalars(
                select(Event).where(Event.source_kind == "routine_incident").order_by(Event.id)
            )]

        sources = [record(day) for day in (0, 1, 3, 4)]
        first, second = events(storage, "opened")
        stable = identities()
        bridge = record(2)
        assert [e.id for e in events(storage, "opened")] == [first.id, second.id]
        correction, = events(storage, "corrected")
        assert (correction.root_id, correction.execution_id) == (second.root_id, bridge.id)
        assert storage.get(Event, first.root_id).state == "open"
        assert storage.get(Event, second.root_id).state == "resolved"
        assert set(stable) <= set(identities())
        members = {execution for _, root, execution, action in identities()
                   if root == first.root_id and action in ("support", "opened", "repeat")}
        assert members == {item.id for item in [*sources, bridge]}
        snapshot = identities()
        for item in storage.scalars(select(Slot)):
            item.pending = True
        drain_routine_incidents(storage)
        assert identities() == snapshot
        record(5)
        assert len(events(storage, "opened")) == 2 and len(events(storage, "corrected")) == 1


def test_late_earlier_unknown_joins_existing_opening(schedule):
    later = finish(db.session, accepted(db.session, schedule, 1), "unverified")
    drain()
    earlier = finish(db.session, accepted(db.session, schedule, 0), "unverified")
    drain()
    opening, = events(db.session, "opened")
    repeat, = events(db.session, "repeat")
    assert (opening.execution_id, repeat.root_id, repeat.execution_id) == (later.id, opening.root_id, earlier.id)
    assert not events(db.session, "corrected")


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
@pytest.mark.parametrize("outcome", ["busy", "unchanged", "unverified"])
@pytest.mark.parametrize("days", [(0, 1, 2, 3, 4, 5), (0, 1, 4, 5, 3, 2), (4, 5, 3, 2, 1, 0)])
def test_late_success_splits_published_streak_and_replay_preserves_its_history(backend, outcome, days, db_app, request):
    repo = request.getfixturevalue("postgres_repository") if backend == "postgres" else None
    with db_app.app_context(), Session(repo.engine if repo else db.engine) as storage:
        routine = make_schedule(storage)
        source_by_day = {}

        def settle():
            for _ in range(20):
                if not drain_routine_incidents(storage, limit=2):
                    return
            pytest.fail("Routine projection kept requeuing settled evidence")

        def history():
            return [(e.id, e.root_id, e.execution_id, e.transition) for e in storage.scalars(
                select(Event).where(Event.source_kind == "routine_incident").order_by(Event.id)
            )]

        for day in days:
            source_by_day[day] = (skip(storage, routine, day) if outcome == "busy" else
                                  finish(storage, accepted(storage, routine, day), outcome))
            settle()
        original_history = history()
        prior_open = storage.scalars(select(Event).where(Event.root_id.is_(None), Event.state == "open")).one()
        old_id, old_stamp = prior_open.id, prior_open.occurred_at
        replacement = accepted(storage, routine, 2) if outcome == "busy" else source_by_day[2]
        finish(storage, replacement, "success")
        settle()
        opened = events(storage, "opened")
        active = [item for event in opened if (item := storage.get(Event, event.root_id)).state == "open"]
        # The left side contains verified recovery for threshold incidents; a
        # success on day 2 never verifies either neighboring unknown write.
        expected_active = 2 if outcome == "unverified" else 1
        assert len(active) == expected_active
        assert any(storage.get(Slot, row.execution_id).due >= MON + 3 * DAY for row in active)
        assert storage.get(Event, old_id).occurred_at == old_stamp
        assert set(original_history) <= set(history())
        assert len(opened) == sum(action == "opened" for _, _, _, action in original_history) + 1
        assert storage.scalar(select(Event.id).where(Event.root_id == old_id, Event.transition == "corrected")) is None
        member_correction, = [event for event in events(storage, "member_corrected") if event.root_id == old_id]
        assert member_correction.execution_id == replacement.id
        after = history()
        for row in storage.scalars(select(Slot)):
            row.pending = True
        settle()
        assert history() == after


@pytest.mark.parametrize("backend", ["sqlite", pytest.param("postgres", marks=pytest.mark.integration)])
def test_reclassified_repeat_rejoins_then_splits_again_without_resending_old_openings(backend, db_app, request):
    repo = request.getfixturevalue("postgres_repository") if backend == "postgres" else None
    with db_app.app_context(), Session(repo.engine if repo else db.engine) as storage:
        routine = make_schedule(storage)
        runs = [finish(storage, accepted(storage, routine, day), "unchanged") for day in range(6)]

        def settle():
            for _ in range(12):
                if not drain_routine_incidents(storage):
                    return
            pytest.fail("A split kept requeuing the same correction")

        settle()
        first, = events(storage, "opened")
        for reason in ("second_error", "write_rejected", "second_error"):
            finish(storage, runs[2], "unchanged", reason=reason)
            settle()
            active = storage.scalars(select(Event).where(Event.root_id.is_(None), Event.state == "open")).all()
            assert {row.execution_id for row in active} == (
                {runs[1].id} if reason == "write_rejected" else {runs[1].id, runs[4].id}
            )
        openings = events(storage, "opened")
        assert len(openings) == 3 and openings[0].id == first.id
        assert [row.root_id for row in events(storage, "corrected")] == [openings[1].root_id]
        count = len(events(storage, "member_corrected"))
        for row in storage.scalars(select(Slot)):
            row.pending = True
        settle()
        assert len(events(storage, "opened")) == 3 and len(events(storage, "member_corrected")) == count


def test_settled_first_unknown_does_not_orphan_remaining_unknowns(schedule):
    runs = [finish(db.session, accepted(db.session, schedule, day), "unverified") for day in range(3)]
    drain()
    original, = events(db.session, "opened")
    finish(db.session, runs[0], "success")
    drain()
    before, after = events(db.session, "opened")
    assert original.id == before.id
    assert db.session.get(Event, original.root_id).state == "resolved"
    assert db.session.get(Event, after.root_id).state == "open"
    assert after.execution_id == runs[1].id
    assert [row.execution_id for row in events(db.session, "repeat") if row.root_id == after.root_id] == [runs[2].id]
    assert not events(db.session, "corrected")  # Verified recovery keeps the prior opening as history.
