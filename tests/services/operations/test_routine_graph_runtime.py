"""Approved routine graphs run durably: verified receipts release dependents, everything else holds."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from shuffify.enums import ConnectionStatus
from shuffify.models import (
    RoutineGraph,
    RoutineGraphMember,
    RoutineGraphNodeRun,
    RoutineGraphRun,
    Schedule,
    db,
)
from shuffify.models.db import DeferredScheduleFire, JobExecution, SpotifyConnection
from shuffify.services.execution_result_service import build_execution_detail
from shuffify.services.operations.commands.routine_capture import capture_schedule
from shuffify.services.operations.repository import OperationRepository
from shuffify.services.routine_graph_activation import GraphError, NewRoutine, accept_reviewed_graph, review_graph
from shuffify.services.routine_graph_runtime import advance_graphs, check_timer, record_anchor
from shuffify.services.scheduled_admission import admit_scheduled, build_cadence
from shuffify.services.workspace_control import set_workspace_paused
from tests.playlist_setup_fixtures import SetupSpotify
from tests.postgres_server import postgres_url as postgres_url  # noqa: F401
from tests.services.operations.test_repository import postgres_repository as postgres_repository  # noqa: F401
from tests.services.operations.test_repository import race
from tests.services.test_routine_graph_activation import graph_args
from tests.workspaces import new_workspace

ACCEPTED = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
DUE = ACCEPTED + timedelta(days=1)
SHUFFLE = [{"action": "shuffle"}]


def saved_schedule(workspace_id, target):
    return Schedule(
        workspace_id=workspace_id, job_type="shuffle", target_playlist_id=target, target_playlist_name="Mix",
        algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", timezone="UTC",
        # Created before approval, so the slots the tests fire are not older than the schedule itself.
        created_at=ACCEPTED - timedelta(days=2), definition_changed_at=ACCEPTED - timedelta(days=2),
    )


def approve(storage, workspace_id, shape):
    """Save one schedule per node, then store the approved graph; ``shape`` is ``[(id, depends_on)]``."""
    rows = {node: saved_schedule(workspace_id, f"t{node}") for node, _ in shape}
    storage.add_all(rows.values())
    storage.flush()
    args = graph_args(*[(node, deps, None) for node, deps in shape])
    bindings = {node: row.id for node, row in rows.items()}
    digest = review_graph(storage, workspace_id, args, bindings)["digest"]
    graph = accept_reviewed_graph(
        storage, workspace_id, args, bindings, request_key="k1", approved_digest=digest, now=ACCEPTED)
    storage.flush()
    return graph.id, bindings


@pytest.fixture
def world(db_app):
    workspace = new_workspace()
    db.session.add(workspace)
    db.session.commit()
    return workspace


def build(world, shape):
    graph_id, bindings = approve(db.session, world.id, shape)
    db.session.commit()
    return graph_id, bindings


def start(repository, bindings, due=DUE):
    """Fire the anchor timer through the production admission path, which also opens the run."""
    anchor = min(bindings.values())
    with Session(repository.engine, expire_on_commit=False) as storage:
        cadence = build_cadence(storage.get(Schedule, anchor))
    result = admit_scheduled(repository, anchor, cadence.fingerprint, due)
    assert result.state == "admitted"
    with Session(repository.engine, expire_on_commit=False) as storage:
        run = storage.scalars(
            select(RoutineGraphRun).where(RoutineGraphRun.scheduled_for == due)
            .order_by(RoutineGraphRun.id.desc())).first()
        graph = storage.get(RoutineGraph, run.graph_id)
        return graph, run.id, result.operation_id


def legacy_job(repository, schedule_id, due=DUE):
    """A job an old timer admitted before approval, built beneath the graph guard."""
    with repository.scheduled_fire_transaction(schedule_id, due) as storage:
        workspace_id = storage.get(Schedule, schedule_id).workspace_id

        def capture(session):
            command = capture_schedule(session, workspace_id, schedule_id, triggered_by="scheduler")
            return command.reserved_targets, {"version": 1, "command": command.model_dump(mode="json")}

        return repository.enqueue(
            kind="schedule_run", workspace_id=workspace_id, schedule_id=schedule_id, scheduled_for=due,
            intent={"purpose": "scheduled-fire.v1", "schedule_id": schedule_id, "scheduled_for": due.isoformat()},
            command_factory=capture, storage=storage).id


def receipt(job_id, outcome="complete", step="complete", **detail):
    return {"result_detail": build_execution_detail(
        operation="shuffle", execution_id=job_id, outcome=outcome,
        steps=[{"step": "shuffle", "status": step}], **detail)}


def end(repository, job_id, state="succeeded", result=None):
    lease = repository.claim(operation_id=job_id)
    result = receipt(job_id) if result is True else result
    repository.finish(lease, state, result=result)


def done(repository, job_id):
    end(repository, job_id, result=True)


def nodes(run_id):
    db.session.expire_all()
    return {row.node_id: row for row in RoutineGraphNodeRun.query.filter_by(run_id=run_id)}


def job_for(bindings, node, due=DUE):
    db.session.expire_all()
    row = JobExecution.query.filter_by(schedule_id=bindings[node], scheduled_for=due).one_or_none()
    return row.id if row else None


def states(run_id):
    return {node: row.state for node, row in nodes(run_id).items()}


def run_state(run_id):
    db.session.expire_all()
    return db.session.get(RoutineGraphRun, run_id).state


DIAMOND = [(1, []), (2, [1]), (3, [1]), (4, [2, 3])]


def test_diamond_releases_join_once_and_survives_restart(world):
    repository = OperationRepository()
    graph_id, bindings = build(world, DIAMOND)
    _, run_id, anchor_job = start(repository, bindings)
    assert nodes(run_id)[1].admitted_seq == 1 and nodes(run_id)[1].operation_id == anchor_job
    assert advance_graphs(repository) == 0  # the anchor job is still queued: wait
    done(repository, anchor_job)

    restarted = OperationRepository()
    assert advance_graphs(restarted) == 2
    assert advance_graphs(restarted) == 0 and advance_graphs(OperationRepository()) == 0
    assert states(run_id) == {1: "succeeded", 2: "admitted", 3: "admitted", 4: "waiting"}
    child = db.session.get(JobExecution, job_for(bindings, 2))
    assert child.kind == "schedule_run" and child.workspace_id == world.id
    assert child.payload["intent"] == {
        "purpose": "shuffify.routine.graph.node.v1", "graph_id": graph_id, "run_id": run_id, "node_id": 2}
    assert child.payload["command"]["triggered_by"] == "scheduler"

    done(restarted, job_for(bindings, 2))
    assert advance_graphs(OperationRepository()) == 0  # one parent is not enough
    assert job_for(bindings, 4) is None
    done(restarted, job_for(bindings, 3))
    assert advance_graphs(OperationRepository()) == 1
    assert advance_graphs(OperationRepository()) == 0
    rows = nodes(run_id)
    assert rows[4].admitted_seq > max(rows[2].verified_seq, rows[3].verified_seq)
    done(restarted, job_for(bindings, 4))
    assert advance_graphs(OperationRepository()) == 0
    assert run_state(run_id) == "succeeded" and set(states(run_id).values()) == {"succeeded"}
    assert JobExecution.query.count() == 4


def test_duplicate_anchor_notice_keeps_one_run_even_after_pause(world):
    repository = OperationRepository()
    graph_id, bindings = build(world, DIAMOND)
    graph, run_id, job_id = start(repository, bindings)
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        assert record_anchor(storage, storage.get(RoutineGraph, graph.id), DUE, job_id) == run_id
    cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        set_workspace_paused(storage, world.id, True)
    replay = admit_scheduled(repository, bindings[1], cadence, DUE)
    assert replay.operation_id == job_id
    assert RoutineGraphRun.query.count() == 1 and RoutineGraphNodeRun.query.count() == 4


def test_failed_parent_blocks_only_its_descendants_and_runs_stay_separate(world):
    repository = OperationRepository()
    graph_id, bindings = build(world, [(1, []), (2, []), (3, [1]), (4, [2])])
    _, run_id, anchor_job = start(repository, bindings)
    end(repository, anchor_job, "failed")
    assert advance_graphs(repository) == 1  # the unadmitted second root
    assert states(run_id) == {1: "failed", 2: "admitted", 3: "blocked", 4: "waiting"}
    assert nodes(run_id)[3].reason == "upstream_failed"
    done(repository, job_for(bindings, 2))
    assert advance_graphs(repository) == 1
    done(repository, job_for(bindings, 4))
    assert advance_graphs(repository) == 0
    assert states(run_id) == {1: "failed", 2: "succeeded", 3: "blocked", 4: "succeeded"}
    assert run_state(run_id) == "blocked" and job_for(bindings, 3) is None

    later = DUE + timedelta(days=1)  # run one's successes cannot release anything in run two
    _, second, second_anchor = start(repository, bindings, later)
    assert advance_graphs(repository) == 1
    assert states(second) == {1: "admitted", 2: "admitted", 3: "waiting", 4: "waiting"}
    assert job_for(bindings, 3, later) is None and job_for(bindings, 4, later) is None


@pytest.mark.parametrize("terminal", [
    ("failed", None), ("rolled_back", None), ("needs_attention", None),
    ("succeeded", None),  # no stored result
    ("succeeded", "partial"), ("succeeded", "unknown"),
    ("succeeded", "step_partial"), ("succeeded", "other_execution"), ("succeeded", "unfinished"),
])
def test_only_a_verified_complete_receipt_releases_dependents(world, terminal):
    state, kind = terminal
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1])])
    _, run_id, job_id = start(repository, bindings)
    results = {
        None: None,
        "partial": receipt(job_id, outcome="partial"),
        "unknown": receipt(job_id, outcome="unknown"),
        "step_partial": receipt(job_id, step="partial"),
        "other_execution": receipt(job_id + 100),
        "unfinished": receipt(job_id, run_state="running"),
    }
    end(repository, job_id, state, results[kind])
    assert advance_graphs(repository) == 0
    assert states(run_id) == {1: "failed", 2: "blocked"} and run_state(run_id) == "blocked"
    assert job_for(bindings, 2) is None


@pytest.mark.parametrize("mismatch", ["workspace", "previous_slot", "intent"])
def test_node_reconciles_only_from_its_own_linked_job(world, mismatch):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1]), (3, [2])])
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)

    if mismatch == "workspace":
        other = new_workspace(spotify_id="another")
        db.session.add(other)
        db.session.flush()
        schedule = saved_schedule(other.id, "unrelated")
        db.session.add(schedule)
        db.session.commit()
        unrelated = legacy_job(repository, schedule.id)
    elif mismatch == "previous_slot":
        unrelated = legacy_job(repository, bindings[2], DUE - timedelta(days=1))
    else:
        unrelated = legacy_job(repository, bindings[2])  # exact slot and workspace, wrong intent
    done(repository, unrelated)
    db.session.query(RoutineGraphNodeRun).filter_by(run_id=run_id, node_id=2).update(
        {"state": "admitted", "operation_id": unrelated, "admitted_seq": 2},
    )
    db.session.commit()

    assert advance_graphs(repository) == 0
    assert nodes(run_id)[2].reason == "operation_mismatch" and nodes(run_id)[3].state == "blocked"
    assert job_for(bindings, 3) is None


def test_old_timer_guard_and_old_jobs_never_become_graph_work(world):
    repository = OperationRepository()
    graph_id, bindings = build(world, DIAMOND)
    standalone = saved_schedule(world.id, "alone")
    db.session.add(standalone)
    db.session.commit()

    def refused(code, schedule_id=bindings[1], due=DUE):
        with repository.scheduled_fire_transaction(schedule_id, due) as storage:
            with pytest.raises(GraphError) as caught:
                check_timer(storage, storage.get(Schedule, schedule_id), due)
        assert caught.value.code == code

    with repository.scheduled_fire_transaction(standalone.id, DUE) as storage:
        assert check_timer(storage, storage.get(Schedule, standalone.id), DUE) is None
    refused("secondary_timer", bindings[2])
    refused("secondary_timer", bindings[4])
    refused("stale_due", due=ACCEPTED - timedelta(minutes=1))
    db.session.get(Schedule, bindings[3]).algorithm_params = {"keep_first": 2}
    db.session.commit()
    refused("schedule_mismatch")
    db.session.get(Schedule, bindings[3]).algorithm_params = None
    db.session.get(Schedule, bindings[4]).starter_policy_version = 1
    db.session.commit()
    refused("member_ineligible")
    db.session.get(Schedule, bindings[4]).starter_policy_version = None
    connection = db.session.get(SpotifyConnection, world.spotify_connection.id)
    connection.status, connection.broken_reason = ConnectionStatus.BROKEN, "access_revoked"
    db.session.commit()
    refused("connection_unavailable")
    connection.status, connection.broken_reason = ConnectionStatus.OK, None
    db.session.commit()
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        set_workspace_paused(storage, world.id, True)
    refused("workspace_unavailable")
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        set_workspace_paused(storage, world.id, False)
    refused("eligibility_changed")  # DUE predates the pause and resume

    stray = legacy_job(repository, bindings[2], DUE - timedelta(hours=1))  # an unrelated, older job
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        graph = storage.get(RoutineGraph, graph_id)
        for job_id, due in ((stray, DUE), (stray, DUE - timedelta(hours=1))):
            with pytest.raises(GraphError):
                record_anchor(storage, graph, due, job_id)
    assert RoutineGraphRun.query.count() == 0


def test_a_colliding_old_timer_job_is_neither_claimed_nor_dispatched(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1])])
    _, run_id, anchor_job = start(repository, bindings)
    old = legacy_job(repository, bindings[2])
    done(repository, anchor_job)
    assert advance_graphs(repository) == 0
    assert nodes(run_id)[2].state == "blocked" and nodes(run_id)[2].reason == "fire_conflict"
    assert nodes(run_id)[2].operation_id is None and job_for(bindings, 2) == old


def test_pause_and_stale_members_stop_fresh_admission_but_not_the_inflight(world):
    repository = OperationRepository()
    _, bindings = build(world, DIAMOND)
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    assert advance_graphs(repository, is_leader=lambda: False) == 0
    assert states(run_id)[2] == "waiting"
    with repository.scheduled_fire_transaction(bindings[1], DUE) as storage:
        set_workspace_paused(storage, world.id, True)
    assert advance_graphs(repository) == 0
    assert states(run_id) == {1: "succeeded", 2: "blocked", 3: "blocked", 4: "blocked"}
    assert nodes(run_id)[2].reason == "workspace_unavailable" and run_state(run_id) == "blocked"
    assert JobExecution.query.count() == 1


def test_a_modified_member_blocks_fresh_children_after_the_anchor_finished(world):
    repository = OperationRepository()
    _, bindings = build(world, DIAMOND)
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    db.session.get(Schedule, bindings[3]).algorithm_params = {"keep_first": 2}
    db.session.commit()
    assert advance_graphs(repository) == 0
    assert states(run_id) == {1: "succeeded", 2: "blocked", 3: "blocked", 4: "blocked"}
    assert nodes(run_id)[2].reason == "schedule_mismatch"


def test_a_deleted_member_blocks_its_run_while_other_runs_and_its_job_continue(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1]), (3, [1])])
    _, first, first_anchor = start(repository, bindings)
    done(repository, first_anchor)
    assert advance_graphs(repository) == 2
    later = DUE + timedelta(days=1)
    _, second, second_anchor = start(repository, bindings, later)
    orphan = job_for(bindings, 3)
    RoutineGraphMember.query.filter_by(schedule_id=bindings[3]).delete()  # what the member FK cascade does
    db.session.delete(db.session.get(Schedule, bindings[3]))
    db.session.commit()
    done(repository, job_for(bindings, 2))
    assert advance_graphs(repository) == 0  # was a KeyError for the whole pass
    assert states(first) == {1: "succeeded", 2: "succeeded", 3: "admitted"} and run_state(first) == "running"
    assert states(second) == {1: "admitted", 2: "waiting", 3: "blocked"}
    assert nodes(second)[3].reason == "member_removed"
    done(repository, orphan)  # the job it already had still finishes
    assert advance_graphs(repository) == 0
    assert states(first)[3] == "failed" and nodes(first)[3].reason == "member_removed"
    assert run_state(first) == "blocked"
    done(repository, second_anchor)
    assert advance_graphs(repository) == 0
    assert states(second) == {1: "succeeded", 2: "blocked", 3: "blocked"} and run_state(second) == "blocked"


@pytest.mark.integration
def test_postgres_concurrent_reconcilers_release_the_same_join_once(postgres_repository):
    repository = postgres_repository
    with Session(repository.engine, expire_on_commit=False) as storage, storage.begin():
        workspace = new_workspace(spotify_id="graph-pg-owner")
        storage.add(workspace)
        storage.flush()
        graph_id, bindings = approve(storage, workspace.id, DIAMOND)
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    assert sum(race(lambda _: advance_graphs(repository))) == 2

    def count(node):
        with Session(repository.engine) as storage:
            return storage.scalar(select(func.count()).select_from(JobExecution).where(
                JobExecution.schedule_id == bindings[node], JobExecution.scheduled_for == DUE))

    for node in (2, 3):
        with Session(repository.engine) as storage:
            job_id = storage.scalar(select(JobExecution.id).where(JobExecution.schedule_id == bindings[node]))
        done(repository, job_id)
    assert sum(race(lambda _: advance_graphs(repository), count=4)) == 1
    assert count(4) == 1 and count(2) == 1 and count(3) == 1
    with Session(repository.engine) as storage:
        join = storage.get(RoutineGraphNodeRun, (run_id, 4))
        assert join.state == "admitted" and join.admitted_seq == 7 and join.operation_id is not None
        assert storage.scalar(select(RoutineGraphRun.seq).where(RoutineGraphRun.id == run_id)) == 7


def test_a_child_resumed_after_the_slot_does_not_run_it_at_restart_but_the_inflight_job_continues(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, [1]), (3, [1])])
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    # Child 2 was paused at 10:00 and resumed at 11:30 on the day after DUE's 09:00 slot while the scheduler was down.
    resumed = DUE + timedelta(hours=2, minutes=30)
    child = db.session.get(Schedule, bindings[2])
    child.recovery_start_at = child.definition_changed_at = resumed
    db.session.commit()
    assert advance_graphs(repository) == 1  # the untouched sibling is still admitted
    assert nodes(run_id)[2].state == "blocked" and nodes(run_id)[2].reason == "eligibility_changed"
    assert states(run_id)[3] == "admitted" and job_for(bindings, 2) is None
    assert JobExecution.query.count() == 2 and job_for(bindings, 1) == anchor_job


def test_a_pending_single_new_routine_graph_does_not_block_other_graphs(world):
    repository = OperationRepository()
    _, other = build(world, [(1, []), (2, [1])])
    args = graph_args((1, [], None))
    bindings = {1: NewRoutine("col1")}
    api = SetupSpotify()  # owner user123 matches new_workspace()
    digest = review_graph(db.session, world.id, args, bindings, api=api)["digest"]
    single = accept_reviewed_graph(
        db.session, world.id, args, bindings, request_key="single", approved_digest=digest, now=ACCEPTED, api=api)
    db.session.commit()
    member = RoutineGraphMember.query.filter_by(graph_id=single.id).one()
    due = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    _, single_run, single_job = start(repository, {1: member.schedule_id}, due)
    _, other_run, other_job = start(repository, other, due)
    before = JobExecution.query.count()
    assert advance_graphs(repository) == 0  # was InvalidRoutineDraft for every graph
    done(repository, other_job)
    assert advance_graphs(repository) == 1  # the other graph still releases its child
    assert states(single_run) == {1: "admitted"}
    done(repository, single_job)
    assert advance_graphs(repository) == 0 and advance_graphs(repository) == 0
    assert states(single_run) == {1: "succeeded"} and run_state(single_run) == "succeeded"
    assert JobExecution.query.count() == before + 1  # only the other graph's child


def fire_anchor(repository, bindings, now, due=DUE):
    from shuffify.services.schedule_fire_outcomes import process_scheduled_fire

    anchor = min(bindings.values())
    cadence = build_cadence(db.session.get(Schedule, anchor)).fingerprint
    return process_scheduled_fire(
        repository, anchor, cadence, due, clock=lambda: now, is_leader=lambda: True,
        default_timezone="UTC")


def held_anchor(repository, bindings):
    """An older job holding the anchor's playlist, so its slot is busy."""
    return legacy_job(repository, min(bindings.values()), DUE - timedelta(days=1))


def test_busy_anchor_lets_the_other_root_run_and_attaches_the_retry_to_the_same_run(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, []), (3, [1, 2])])
    blocker = held_anchor(repository, bindings)
    assert fire_anchor(repository, bindings, DUE + timedelta(seconds=5)).state == "deferred"
    run = RoutineGraphRun.query.one()
    assert states(run.id) == {1: "waiting", 2: "waiting", 3: "waiting"} and job_for(bindings, 1) is None

    assert advance_graphs(repository) == 1  # the free root, never the anchor
    assert advance_graphs(OperationRepository()) == 0
    assert states(run.id) == {1: "waiting", 2: "admitted", 3: "waiting"} and job_for(bindings, 1) is None
    done(repository, job_for(bindings, 2))
    assert advance_graphs(repository) == 0 and job_for(bindings, 1) is None and job_for(bindings, 3) is None

    done(repository, blocker)  # freed before the retry
    retry = process_retry(repository, bindings, DUE + timedelta(seconds=30))
    assert retry.state == "admitted"
    assert RoutineGraphRun.query.count() == 1 and DeferredScheduleFire.query.count() == 0
    rows = nodes(run.id)
    assert rows[1].operation_id == retry.operation_id and rows[1].state == "admitted"
    assert rows[1].admitted_seq > rows[2].verified_seq
    assert fire_anchor(repository, bindings, DUE + timedelta(seconds=40)).operation_id == retry.operation_id
    done(repository, retry.operation_id)
    assert advance_graphs(repository) == 1  # the join, once both roots are verified
    assert states(run.id)[3] == "admitted" and JobExecution.query.count() == 4  # blocker, two roots, join
    done(repository, job_for(bindings, 3))
    advance_graphs(repository)
    assert run_state(run.id) == "succeeded"


def process_retry(repository, bindings, now):
    from shuffify.services.schedule_fire_outcomes import process_scheduled_fire

    anchor = min(bindings.values())
    cadence = build_cadence(db.session.get(Schedule, anchor)).fingerprint
    return process_scheduled_fire(
        repository, anchor, cadence, DUE, clock=lambda: now, is_leader=lambda: True,
        default_timezone="UTC", retry=True)


def test_anchor_held_through_cutoff_blocks_its_join_but_not_the_other_branch(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, []), (3, [1, 2]), (4, [2])])
    held_anchor(repository, bindings)  # never released
    assert fire_anchor(repository, bindings, DUE + timedelta(seconds=5)).state == "deferred"
    run_id = RoutineGraphRun.query.one().id
    assert advance_graphs(repository) == 1
    done(repository, job_for(bindings, 2))
    assert advance_graphs(repository) == 1  # the free branch's own child still runs
    assert states(run_id) == {1: "waiting", 2: "succeeded", 3: "waiting", 4: "admitted"}

    final = process_retry(repository, bindings, DUE + timedelta(hours=1, seconds=1))
    assert (final.state, final.code) == ("skipped", "busy")
    assert DeferredScheduleFire.query.count() == 0 and job_for(bindings, 1) is None
    assert states(run_id) == {1: "blocked", 2: "succeeded", 3: "blocked", 4: "admitted"}
    assert nodes(run_id)[1].reason == "busy" and run_state(run_id) == "running"
    done(repository, job_for(bindings, 4))
    assert advance_graphs(repository) == 0
    assert run_state(run_id) == "blocked" and job_for(bindings, 3) is None
    assert advance_graphs(OperationRepository()) == 0


def test_deferred_anchor_with_a_vanished_retry_blocks_and_a_stale_or_invalid_slot_opens_no_run(world):
    repository = OperationRepository()
    _, bindings = build(world, [(1, []), (2, []), (3, [1, 2])])
    held_anchor(repository, bindings)
    assert fire_anchor(repository, bindings, DUE + timedelta(seconds=5)).state == "deferred"
    run_id = RoutineGraphRun.query.one().id
    DeferredScheduleFire.query.delete()
    db.session.commit()
    advance_graphs(repository)
    assert states(run_id)[1] == "blocked" and nodes(run_id)[1].reason == "deferral_ended"
    assert states(run_id)[3] == "blocked"

    other = DUE + timedelta(days=1)
    stale = ACCEPTED - timedelta(hours=1)
    assert fire_anchor(repository, bindings, other + timedelta(seconds=5), due=stale).code == "stale_due"
    set_workspace_paused(db.session, world.id, True)
    db.session.commit()
    assert fire_anchor(repository, bindings, other + timedelta(seconds=5), due=other).state == "skipped"
    assert RoutineGraphRun.query.count() == 1
