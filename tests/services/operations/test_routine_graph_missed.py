"""A linked routine that does not start leaves an entry, and one that only waits leaves none."""

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models import RoutineGraphRun, Schedule, db
from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import JobExecution, SpotifyConnection
from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_graph_activation import GraphError
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.schedule_fire_outcomes import process_scheduled_fire
from raccoon.services.scheduled_admission import build_cadence
from raccoon.services.workspace_control import set_workspace_paused
from tests.postgres_server import postgres_url as postgres_url  # noqa: F401
from tests.services.operations.test_repository import postgres_repository as postgres_repository  # noqa: F401
from tests.services.operations.test_repository import race
from tests.services.operations.test_routine_graph_runtime import (
    DUE,
    approve,
    build,
    done,
    end,
    job_for,
    legacy_job,
    receipt,
    run_state,
    saved_schedule,
    start,
)
from tests.services.operations.test_routine_graph_runtime import world as world  # noqa: F401
from tests.workspaces import new_workspace

CHAIN = [(1, []), (2, [1]), (3, [2])]
BRANCHES = [(1, []), (2, []), (3, [1, 2]), (4, [2])]
DAY = timedelta(days=1)
WAITED = "upstream_failed"


def missed(bindings, due=DUE):
    """``{node: code}`` of the entries for one set time; never two for the same routine."""
    db.session.expire_all()
    rows = JobExecution.query.filter_by(kind=None, status="skipped", started_at=due).all()
    nodes = {schedule_id: node for node, schedule_id in bindings.items()}
    found = {nodes[row.schedule_id]: row.result_json["schedule_skip_code"] for row in rows}
    assert len(found) == len(rows)
    return found


def fire(repository, bindings, due=DUE, late=timedelta(seconds=5), **kwargs):
    """The first routine's own timer, through the worker's path."""
    row = db.session.get(Schedule, bindings[1])
    return process_scheduled_fire(
        repository, row.id, build_cadence(row).fingerprint, due, clock=lambda: due + late,
        is_leader=lambda: True, default_timezone="UTC", **kwargs)


def settle(repository):
    """Several rounds of the worker, as after a restart."""
    return sum(advance_graphs(OperationRepository()) for _ in range(3))


def other_job(world, repository, target):
    """Another routine's older operation on ``target``, still unfinished."""
    row = saved_schedule(world.id, target)
    db.session.add(row)
    db.session.commit()
    return legacy_job(repository, row.id, DUE - DAY)


def needs_review(world, repository, target):
    operation_id = other_job(world, repository, target)
    end(repository, operation_id, "needs_attention")
    return operation_id


@pytest.mark.parametrize("state", ["failed", "rolled_back", "needs_attention", "succeeded"])
def test_the_routines_after_a_failed_one_get_an_entry(world, state):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    _, run_id, first = start(repository, bindings)
    # One that ended well, but only in part, releases no other routine either.
    end(repository, first, state, receipt(first, outcome="partial", step="partial") if state == "succeeded" else None)
    settle(repository)
    assert missed(bindings) == {2: WAITED, 3: WAITED} and run_state(run_id) == "blocked"
    row = JobExecution.query.filter_by(schedule_id=bindings[3]).one()
    shown = row.to_dict()
    assert (shown["status"], shown["scheduled_skip"]) == ("skipped", {
        "scheduled_for": DUE.isoformat(),
        "reason": "A routine it is linked to did not succeed, so this one did not start.",
    })
    assert row.result_json["metadata"] == {"triggered_by": "scheduler"}
    entry = WorkspaceFeedEvent.query.filter_by(execution_id=row.id).one()
    assert (entry.type, entry.workspace_id) == ("schedule_run", world.id)


@pytest.mark.parametrize("code", ["needs_attention", "misfire"])
def test_every_other_routine_gets_an_entry_when_the_first_one_never_starts(world, code):
    repository = OperationRepository()
    _, bindings = build(world, BRANCHES)
    blocker = needs_review(world, repository, "t1") if code == "needs_attention" else None
    result = fire(repository, bindings, late=timedelta(hours=2) if code == "misfire" else timedelta(seconds=5))
    assert (result.state, result.code, RoutineGraphRun.query.count()) == ("skipped", code, 0)
    settle(repository)
    fire(repository, bindings, late=timedelta(hours=3))
    assert missed(bindings) == {1: code, 2: WAITED, 3: WAITED, 4: WAITED}
    row = JobExecution.query.filter_by(schedule_id=bindings[1]).one()
    assert row.result_json["blocking_operation_id"] == blocker


def test_only_what_waits_for_a_busy_first_one_gets_an_entry(world):
    repository = OperationRepository()
    _, bindings = build(world, BRANCHES)
    other_job(world, repository, "t1")
    assert fire(repository, bindings).state == "deferred"
    settle(repository)
    done(repository, job_for(bindings, 2))
    settle(repository)
    assert missed(bindings) == {}
    assert fire(repository, bindings, late=timedelta(hours=1, seconds=1), retry=True).code == "busy"
    settle(repository)
    assert missed(bindings) == {1: "busy", 3: WAITED} and job_for(bindings, 4) is not None


def test_a_later_one_that_cannot_start_is_the_cause_itself(world):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    blocker = needs_review(world, repository, "t2")
    _, _, first = start(repository, bindings)
    done(repository, first)
    settle(repository)
    assert missed(bindings) == {2: "needs_attention", 3: WAITED}
    assert JobExecution.query.filter_by(schedule_id=bindings[2]).one().result_json["blocking_operation_id"] == blocker


def test_waiting_for_a_playlist_in_use_is_no_missed_start(world):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    busy = other_job(world, repository, "t2")
    _, _, first = start(repository, bindings)
    done(repository, first)
    assert settle(repository) == 0 and missed(bindings) == {}
    done(repository, busy)
    assert settle(repository) == 1 and job_for(bindings, 2) is not None
    done(repository, job_for(bindings, 2))
    settle(repository)
    done(repository, job_for(bindings, 3))
    settle(repository)
    assert missed(bindings) == {}


def pause(row):
    row.is_enabled = False


def edit(row):
    row.schedule_value = "every_3d"


def swap(row):
    row.algorithm_name = "ArtistSpacingShuffle"


@pytest.mark.parametrize(("change", "code"), [
    (pause, "member_ineligible"), (edit, "member_modified"), (swap, "schedule_mismatch"),
    (db.session.delete, "member_removed"),
])
def test_one_changed_routine_stops_all_and_the_first_one_says_why(world, change, code):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    change(db.session.get(Schedule, bindings[3]))
    db.session.commit()
    others = {} if change in (pause, db.session.delete) else {3: WAITED}
    for day in range(3):
        due = DUE + day * DAY
        assert fire(repository, bindings, due).state == "skipped"
        settle(repository)
        # From the second time in a row only the cause gets an entry.
        assert missed(bindings, due) == {1: code, **({} if day else {2: WAITED, **others})}
    from raccoon.services.routine_graph_registration import graph_links

    shown = graph_links(db.session, [db.session.get(Schedule, bindings[1])])[bindings[1]]
    assert SCHEDULE_SKIP_REASONS[code] == shown["reason_label"]


def test_the_others_get_an_entry_again_after_a_good_run(world):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)

    def day(number, *states):
        due = DUE + number * DAY
        _, _, first = start(repository, bindings, due)
        end(repository, first, states[0], result=states[0] == "succeeded" or None)
        settle(repository)
        for node, state in enumerate(states[1:], 2):
            end(repository, job_for(bindings, node, due), state, result=state == "succeeded" or None)
            settle(repository)
        return missed(bindings, due)

    assert day(0, "failed") == {2: WAITED, 3: WAITED}
    assert day(1, "failed") == {}
    assert day(2, "succeeded", "failed") == {}  # The third one has not run since its last entry.
    assert day(3, "succeeded", "succeeded", "succeeded") == {}
    assert day(4, "succeeded", "failed") == {3: WAITED}
    assert day(5, "failed") == {2: WAITED}


def test_a_cause_and_waiting_each_get_an_entry_right_after_the_other(world):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    _, _, first = start(repository, bindings)
    end(repository, first, "failed")
    settle(repository)
    needs_review(world, repository, "t2")
    _, _, first = start(repository, bindings, DUE + DAY)
    done(repository, first)
    settle(repository)
    assert missed(bindings) == {2: WAITED, 3: WAITED} and missed(bindings, DUE + DAY) == {2: "needs_attention"}
    _, _, first = start(repository, bindings, DUE + 2 * DAY)
    end(repository, first, "failed")
    settle(repository)
    assert missed(bindings, DUE + 2 * DAY) == {2: WAITED}


def test_a_pause_of_the_workspace_that_cancels_the_first_run_shows_in_the_others(world):
    """The canceled run is in the history, so the ones after it are too."""
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    start(repository, bindings)
    set_workspace_paused(db.session, world.id, True)
    db.session.commit()
    settle(repository)
    assert missed(bindings) == {2: WAITED, 3: WAITED}


@pytest.mark.parametrize("code", [
    "member_replaced", "invalid_graph", "anchor_timing_mismatch", "schedule_unusable", "sources_required",
    "collection_required", "unsupported_node",
])
def test_every_reason_of_a_stopped_graph_reads_as_on_the_routines_page(world, monkeypatch, code):
    from raccoon.services import routine_graph_registration, routine_graph_runtime

    repository = OperationRepository()
    _, bindings = build(world, CHAIN)

    def refuse(*args):
        raise GraphError(code)

    for module in (routine_graph_registration, routine_graph_runtime):
        monkeypatch.setattr(module, "validate_members", refuse)
    fire(repository, bindings)
    first = db.session.get(Schedule, bindings[1])
    shown = routine_graph_registration.graph_links(db.session, [first])[first.id]["reason_label"]
    assert missed(bindings) == {1: code, 2: WAITED, 3: WAITED} and SCHEDULE_SKIP_REASONS[code] == shown


def break_connection(world, bindings):
    connection = SpotifyConnection.query.filter_by(workspace_id=world.id).one()
    connection.status, connection.broken_reason = ConnectionStatus.BROKEN, BrokenReason.APP_REJECTED


def pause_workspace(world, bindings):
    set_workspace_paused(db.session, world.id, True)


def touch(world, bindings):
    db.session.get(Schedule, bindings[2]).definition_changed_at = DUE + timedelta(minutes=1)


@pytest.mark.parametrize("change", [break_connection, pause_workspace, touch])
def test_what_records_nothing_for_a_single_routine_records_nothing_here(world, change):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    _, run_id, first = start(repository, bindings)
    done(repository, first)
    change(world, bindings)
    db.session.commit()
    settle(repository)
    assert run_state(run_id) == "blocked" and missed(bindings) == {}
    if change is not touch:
        assert fire(repository, bindings, DUE + DAY).state == "skipped" and missed(bindings, DUE + DAY) == {}


def test_the_first_one_paused_right_before_its_time_records_nothing(world):
    repository = OperationRepository()
    _, bindings = build(world, CHAIN)
    pause(db.session.get(Schedule, bindings[1]))
    db.session.commit()
    assert fire(repository, bindings).code == "schedule_disabled" and missed(bindings) == {}


@pytest.mark.parametrize("change", [pause, db.session.delete])
def test_a_change_between_two_routines_shows_in_the_others(world, change):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1]), (3, [1]), (4, [2]), (5, [3])])
    _, _, first = start(repository, bindings)
    done(repository, first)
    change(db.session.get(Schedule, bindings[3]))
    db.session.commit()
    settle(repository)
    code = "member_ineligible" if change is pause else "member_removed"
    assert missed(bindings) == {2: code, 4: WAITED, 5: WAITED}


@pytest.mark.integration
def test_postgres_workers_at_once_record_each_missed_start_once(postgres_repository):  # noqa: F811
    repository = postgres_repository
    with Session(repository.engine, expire_on_commit=False) as storage, storage.begin():
        workspace = new_workspace(spotify_id="missed-pg-owner")
        storage.add(workspace)
        storage.flush()
        _, bindings = approve(storage, workspace.id, CHAIN)
    code = JobExecution.result_json["schedule_skip_code"].as_string()
    for day in range(2):
        _, _, first = start(repository, bindings, DUE + day * DAY)
        end(repository, first, "failed")
        race(lambda _: advance_graphs(repository), count=4)
        with Session(repository.engine) as storage:
            rows = storage.execute(select(JobExecution.schedule_id, JobExecution.started_at, code).where(
                JobExecution.status == "skipped").order_by(JobExecution.schedule_id)).all()
        assert [tuple(row) for row in rows] == [(bindings[node], DUE, WAITED) for node in (2, 3)]
