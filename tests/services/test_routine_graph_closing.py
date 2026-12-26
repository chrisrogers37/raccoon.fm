"""After one of several linked routines is gone, the others go on without it."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from raccoon.models import RoutineGraph, RoutineGraphMember, RoutineGraphRun, Schedule, db
from raccoon.models.db import JobExecution
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_graph_activation import GraphError, _member, validate_members
from raccoon.services.routine_graph_closing import close_over, run_under_way
from raccoon.services.routine_graph_runtime import advance_graphs, check_timer
from raccoon.services.routine_policy import check_routine_definition_edit
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from raccoon.services.scheduler_service import LinkedRunUnderWay, SchedulerService
from tests.postgres_server import postgres_url as postgres_url  # noqa: F401
from tests.routes.live_review_helpers import reviewed_delete
from tests.routes.test_spotify_app import postgres_app as postgres_app  # noqa: F401
from tests.services.operations.test_repository import postgres_repository as postgres_repository  # noqa: F401
from tests.services.operations.test_routine_graph_runtime import DUE, approve, done, end, job_for
from tests.services.test_routine_graph_activation import SHUFFLE, accept, graph_args, saved
from tests.services.test_routine_graph_activation import ws as ws  # noqa: F401
from tests.workspaces import new_workspace

NOW = datetime(2030, 3, 1, 9, 0, 30, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)


@pytest.fixture
def chain(ws):  # noqa: F811
    """Four routines on one playlist, each after the one before it."""
    rows = [saved(ws, "mix") for _ in range(4)]
    graph = accept(ws, graph_args((1, [], None), (2, [1], None), (3, [2], None), (4, [3], None)),
                   {node: row.id for node, row in enumerate(rows, 1)})
    db.session.commit()
    return graph, [row.id for row in rows]


def remove(*ids):
    for ident in ids:
        # What the foreign key does to the member on PostgreSQL.
        RoutineGraphMember.query.filter_by(schedule_id=ident).delete()
        db.session.delete(db.session.get(Schedule, ident))
    db.session.flush()


def links():
    """Each stored chain as its routines in order, with the one before."""
    db.session.expire_all()
    found = {}
    for graph in RoutineGraph.query.order_by(RoutineGraph.id):
        members = {row.node_id: row.schedule_id for row in RoutineGraphMember.query.filter_by(graph_id=graph.id)}
        if members:
            found[graph.id] = [(members[node["id"]], [members[one] for one in node["depends_on"]])
                               for node in graph.plan["nodes"]]
    return list(found.values())


def upcoming():
    """The next set time of the invented routines. A deletion now comes before it, as it does right before a start."""
    now = datetime.now(timezone.utc)
    today = now.replace(hour=DUE.hour, minute=0, second=0, microsecond=0)
    return today if today > now else today + timedelta(days=1)


def next_run(repository=None):
    """The routines that really run at the next set time, in order, or why the first one is refused."""
    db.session.rollback()
    repository, due = repository or OperationRepository(), upcoming()
    graph = RoutineGraph.query.order_by(RoutineGraph.id.desc()).first()
    anchor = db.session.get(Schedule, graph.anchor_id)
    if anchor is None:
        return "no_timer"  # deleted, and the others start only after it
    result = admit_scheduled(repository, anchor.id, build_cadence(anchor).fingerprint, due)
    if result.state != "admitted":
        return result.code
    order, ran = [ident for ident, _ in links()[-1]], []
    while job := JobExecution.query.filter_by(scheduled_for=due, state="queued").first():
        assert job.schedule_id not in ran
        ran.append(job.schedule_id)
        done(repository, job.id)
        advance_graphs(repository)
        db.session.expire_all()
    assert ran == order[:len(ran)]
    return ran


@pytest.mark.parametrize("gone", [[0], [1], [3], [1, 2], [0, 1], [0, 3]])
def test_the_rest_close_up_in_the_same_order(chain, gone):
    graph, ids = chain
    revisions = {row.schedule_id: row.revision for row in RoutineGraphMember.query}
    remove(*(ids[i] for i in gone))
    with pytest.raises(GraphError, match="member_removed"):
        validate_members(db.session, graph)
    new = close_over(db.session, graph, NOW)
    db.session.commit()
    left = [ident for i, ident in enumerate(ids) if i not in gone]
    assert links() == [[(ident, left[max(i - 1, 0):i]) for i, ident in enumerate(left)]]
    assert new.anchor_id == left[0] and new.accepted_at == NOW and new.id != graph.id
    assert set(validate_members(db.session, new)) == {ids.index(ident) + 1 for ident in left}
    assert new.plan["trigger"] == graph.plan["trigger"]
    assert {row.schedule_id: row.revision for row in RoutineGraphMember.query} == {i: revisions[i] for i in left}


def test_the_next_one_takes_over_the_time_and_catches_up_on_nothing(chain):
    graph, ids = chain
    before = {i: db.session.get(Schedule, i).definition_changed_at for i in ids}
    remove(ids[0])
    new = close_over(db.session, graph, NOW)
    db.session.commit()
    first, other = (db.session.get(Schedule, i) for i in ids[1:3])
    assert first.definition_changed_at == NOW and other.definition_changed_at == before[other.id]
    assert check_timer(db.session, first, NOW + HOUR).id == new.id
    with pytest.raises(GraphError, match="stale_due"):
        check_timer(db.session, first, NOW - HOUR)
    with pytest.raises(GraphError, match="secondary_timer"):
        check_timer(db.session, other, NOW + HOUR)


def test_a_chain_that_keeps_its_first_one_keeps_its_timer_as_it_is(chain):
    graph, ids = chain
    before = db.session.get(Schedule, ids[0]).definition_changed_at
    remove(ids[1])
    close_over(db.session, graph, NOW)
    db.session.commit()
    assert db.session.get(Schedule, ids[0]).definition_changed_at == before


@pytest.mark.parametrize("left", [0, 2])
def test_the_only_one_left_is_an_ordinary_routine_again(chain, left):
    graph, ids = chain
    before = db.session.get(Schedule, ids[left]).definition_changed_at
    remove(*(ident for i, ident in enumerate(ids) if i != left))
    assert close_over(db.session, graph, NOW) is None
    db.session.commit()
    routine = db.session.get(Schedule, ids[left])
    assert links() == [] and check_timer(db.session, routine, NOW + HOUR) is None
    check_routine_definition_edit(db.session, routine.workspace_id, routine.id)
    # The first one had this timer all along. Another one gets it only now and must not catch up on a time before.
    assert routine.definition_changed_at == (before if left == 0 else NOW)


def test_a_routine_edited_after_approval_is_not_approved_along_the_way(chain):
    graph, ids = chain
    db.session.get(Schedule, ids[2]).target_playlist_id = "another"
    remove(ids[1])
    new = close_over(db.session, graph, NOW)
    db.session.commit()
    with pytest.raises(GraphError, match="member_modified"):
        validate_members(db.session, new)


def test_a_run_counts_as_under_way_for_a_day_at_most(chain):
    graph, _ = chain
    run = RoutineGraphRun(graph_id=graph.id, scheduled_for=NOW, state="running")
    control = WorkspaceControl(workspace_id=graph.workspace_id, state="active", generation=1, changed_at=NOW)
    db.session.add_all([run, control])
    for state, hours, workspace, expected in [
        ("running", 1, "active", True), ("running", 23, "active", True), ("running", 1, "paused", True),
        ("running", 25, "active", False), ("blocked", 1, "active", False), ("succeeded", 1, "active", False),
        ("running", 1, "disconnected", False), ("running", 1, "withdrawn", False),
    ]:
        run.state, run.scheduled_for, control.state = state, NOW - hours * HOUR, workspace
        db.session.commit()
        assert run_under_way(db.session, graph, NOW) is expected, (state, hours, workspace)


@pytest.fixture
def linked(postgres_app, postgres_repository):  # noqa: F811
    """Chains of three on PostgreSQL, each in a workspace of its own."""
    with postgres_app.app_context():
        def build(name):
            workspace = new_workspace(spotify_id=name)
            db.session.add(workspace)
            db.session.flush()
            _, bindings = approve(db.session, workspace.id, [(1, []), (2, [1]), (3, [2])])
            Schedule.query.filter(Schedule.id.in_(bindings.values())).update({"target_playlist_id": f"mix-{name}"})
            for member in RoutineGraphMember.query.filter(RoutineGraphMember.schedule_id.in_(bindings.values())):
                schedule = db.session.get(Schedule, member.schedule_id, populate_existing=True)
                member.revision = _member(db.session, workspace.id, schedule, member.node_id, SHUFFLE)[0]["revision"]
            db.session.commit()
            return workspace.id, bindings, reviewed_delete(db.session.get(Schedule, bindings[2]))

        yield postgres_app, postgres_repository, build


def at_once(app, *actions):
    barrier = Barrier(len(actions))

    def run(action):
        with app.app_context():
            barrier.wait(timeout=10)
            return action()

    with ThreadPoolExecutor(len(actions)) as pool:
        return [one.result(timeout=30) for one in [pool.submit(run, action) for action in actions]]


@pytest.mark.integration
def test_postgres_a_start_and_a_deletion_at_once_lose_neither_the_run_nor_the_links(linked):
    app, repository, build = linked
    due = upcoming()
    for attempt in range(4):
        workspace_id, bindings, review = build(f"start-{attempt}")
        cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
        db.session.commit()

        def delete():
            try:
                return SchedulerService.delete_schedule(bindings[2], workspace_id, review=review)
            except LinkedRunUnderWay:
                return "refused"

        refused, started = at_once(app, delete, lambda: admit_scheduled(repository, bindings[1], cadence, due))
        db.session.expire_all()
        run, = RoutineGraphRun.query.join(RoutineGraph).filter(RoutineGraph.workspace_id == workspace_id)
        graph = db.session.get(RoutineGraph, run.graph_id)
        assert started.state == "admitted" and run.state == "running"
        # The run belongs to the links that count now, whichever of the two came first.
        assert set(validate_members(db.session, graph)) == ({1, 2, 3} if refused else {1, 3})
        db.session.commit()
        done(repository, started.operation_id)
        assert advance_graphs(repository) == 1 and job_for(bindings, 2 if refused else 3, due)


@pytest.mark.integration
def test_postgres_deleting_all_while_the_next_one_is_released_ends_the_run(linked):
    app, repository, build = linked
    due = upcoming()
    for attempt in range(4):
        workspace_id, bindings, review = build(f"all-{attempt}")
        cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
        db.session.commit()
        done(repository, admit_scheduled(repository, bindings[1], cadence, due).operation_id)
        at_once(app, lambda: SchedulerService.delete_schedule(
            bindings[2], workspace_id, review={**review, "linked": "delete_all"}), lambda: advance_graphs(repository))
        advance_graphs(repository)
        db.session.expire_all()
        assert Schedule.query.filter_by(workspace_id=workspace_id).count() == 0
        for job in JobExecution.query.filter_by(workspace_id=workspace_id, state="queued").all():
            end(repository, job.id, "failed")  # one that was released first ends on its own
        advance_graphs(repository)
        db.session.expire_all()
        run, = RoutineGraphRun.query.join(RoutineGraph).filter(RoutineGraph.workspace_id == workspace_id)
        assert run.state == "blocked"
        db.session.commit()
