"""After one of several linked routines is gone, the others go on without it."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event, get_ident
from time import monotonic

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from raccoon.models import RoutineGraph, RoutineGraphMember, RoutineGraphRun, Schedule, db
from raccoon.models.db import JobExecution
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services import (
    raid_link_service,
    routine_graph_activation,
    routine_graph_closing,
    routine_graph_runtime,
    scheduler_service,
)
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.raid_link_service import RaidLinkService
from raccoon.services.raid_sync_service import RaidSyncService
from raccoon.services.routine_graph_activation import GraphError, _member, validate_members
from raccoon.services.routine_graph_closing import close_over, run_under_way
from raccoon.services.routine_graph_runtime import advance_graphs, check_timer
from raccoon.services.routine_policy import check_routine_definition_edit
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from raccoon.services.scheduler_service import LinkedRunUnderWay, SchedulerService
from raccoon.services.upstream_source_service import UpstreamSourceService
from tests.playlist_setup_fixtures import add_link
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


def next_run(repository=None, *, day=0):
    """The routines that really run at the next set time, in order, or why the first one is refused."""
    db.session.rollback()
    repository, due = repository or OperationRepository(), upcoming() + timedelta(days=day)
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
            Schedule.query.filter(Schedule.id.in_(bindings.values())).update({"target_playlist_id": f"mix{name}"})
            for member in RoutineGraphMember.query.filter(RoutineGraphMember.schedule_id.in_(bindings.values())):
                schedule = db.session.get(Schedule, member.schedule_id, populate_existing=True)
                member.revision = _member(db.session, workspace.id, schedule, member.node_id, SHUFFLE)[0]["revision"]
            db.session.commit()
            return workspace.id, bindings, reviewed_delete(db.session.get(Schedule, bindings[2]))

        yield postgres_app, postgres_repository, build


def in_order(app, monkeypatch, where, first, second):
    """Both at once. ``first`` stops at ``where``, inside its transaction, until ``second`` is blocked or done.

    If no lock makes it wait, ``second`` is done by then, in the middle of ``first``.
    """
    module, name = where
    real, inside, finished = getattr(module, name), Event(), Event()
    second_thread, backends = [], set()
    blocked = text("SELECT bool_or(cardinality(pg_blocking_pids(pid)) > 0) FROM unnest(:pids) AS pid")

    def stop(*args, **kwargs):
        if not inside.is_set():
            inside.set()
            deadline = monotonic() + 10
            with db.engine.connect() as observer:
                while not finished.wait(0.01) and not (
                        backends and observer.scalar(blocked, {"pids": list(backends)})):
                    assert monotonic() < deadline, "the second one is neither blocked nor done"
        return real(*args, **kwargs)

    def watch(_connection, cursor, *_):
        if second_thread == [get_ident()]:
            backends.add(cursor.connection.get_backend_pid())

    def follow():
        with app.app_context():
            assert inside.wait(10)
            second_thread.append(get_ident())
            try:
                return second()
            finally:
                finished.set()

    def lead():
        with app.app_context():
            return first()

    event.listen(Engine, "before_cursor_execute", watch)
    try:
        with monkeypatch.context() as patch, ThreadPoolExecutor(2) as pool:
            patch.setattr(module, name, stop)
            results = [pool.submit(lead), pool.submit(follow)]
            return [one.result(timeout=30) for one in results]
    finally:
        event.remove(Engine, "before_cursor_execute", watch)


def deletion(schedule_id, workspace_id, review):
    def delete():
        try:
            SchedulerService.delete_schedule(schedule_id, workspace_id, review=review)
        except LinkedRunUnderWay:
            return "refused"
        return "deleted"
    return delete


@pytest.mark.integration
@pytest.mark.parametrize("start_first", [True, False])
def test_postgres_a_start_and_a_deletion_at_once_lose_neither_the_run_nor_the_links(linked, monkeypatch, start_first):
    app, repository, build = linked
    due = upcoming()
    workspace_id, bindings, review = build("start")
    cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
    db.session.commit()
    delete = deletion(bindings[2], workspace_id, review)

    def start():
        return admit_scheduled(repository, bindings[1], cadence, due)

    if start_first:
        started, deleted = in_order(app, monkeypatch, (routine_graph_activation, "capture_member"), start, delete)
    else:
        deleted, started = in_order(app, monkeypatch, (routine_graph_closing, "close_over"), delete, start)
    assert (started.state, deleted) == ("admitted", "refused" if start_first else "deleted")
    db.session.expire_all()
    run, = RoutineGraphRun.query.join(RoutineGraph).filter(RoutineGraph.workspace_id == workspace_id)
    # The run belongs to the links that count now, whichever of the two came first.
    assert run.state == "running"
    assert set(validate_members(db.session, db.session.get(RoutineGraph, run.graph_id))) == (
        {1, 2, 3} if start_first else {1, 3})
    db.session.commit()
    done(repository, started.operation_id)
    assert advance_graphs(repository) == 1 and job_for(bindings, 2 if start_first else 3, due)


@pytest.mark.integration
@pytest.mark.parametrize("release_first", [True, False])
def test_postgres_deleting_all_while_the_next_one_is_released_ends_the_run(linked, monkeypatch, release_first):
    app, repository, build = linked
    due = upcoming()
    workspace_id, bindings, _ = build("all")
    cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
    # A deletion locks the row of the routine that it was started from. The one that is released now is another one.
    review = reviewed_delete(db.session.get(Schedule, bindings[3]))
    db.session.commit()
    done(repository, admit_scheduled(repository, bindings[1], cadence, due).operation_id)
    delete = deletion(bindings[3], workspace_id, {**review, "linked": "delete_all"})

    def release():
        return advance_graphs(repository)

    if release_first:
        _, deleted = in_order(app, monkeypatch, (routine_graph_runtime, "capture_member"), release, delete)
    else:
        deleted, _ = in_order(app, monkeypatch, (scheduler_service, "stage_reviewed_delete"), delete, release)
    advance_graphs(repository)
    db.session.expire_all()
    assert deleted == "deleted" and Schedule.query.filter_by(workspace_id=workspace_id).count() == 0
    released = JobExecution.query.filter_by(workspace_id=workspace_id, state="queued").all()
    assert len(released) == release_first  # nothing starts after the deletion
    for job in released:
        end(repository, job.id, "failed")  # one that was released first ends on its own
    advance_graphs(repository)
    db.session.expire_all()
    run, = RoutineGraphRun.query.join(RoutineGraph).filter(RoutineGraph.workspace_id == workspace_id)
    assert run.state == "blocked"


@pytest.mark.integration
def test_postgres_a_change_of_a_source_waits_for_a_start_that_has_read_its_approval(linked, monkeypatch):
    app, repository, build = linked
    due, target = upcoming(), "mixchange"
    workspace_id, bindings, _ = build("change")
    source_id = RaidSyncService.watch_playlist(
        workspace_id, target, "Mix", "src1", auto_schedule=False)["source"]["id"]
    cadence = build_cadence(db.session.get(Schedule, bindings[1])).fingerprint
    db.session.commit()

    def start():
        return admit_scheduled(repository, bindings[1], cadence, due)

    def change():
        return UpstreamSourceService.update_raid_count(workspace_id, target, source_id, 9).raid_count

    # The start has read its approval here, and not yet the settings that belong to it.
    started, count = in_order(app, monkeypatch, (routine_graph_activation, "capture_schedule"), start, change)
    assert (started.state, count) == ("admitted", 9)
    db.session.expire_all()
    run, = RoutineGraphRun.query.join(RoutineGraph).filter(RoutineGraph.workspace_id == workspace_id)
    assert run.state == "running"
    assert set(validate_members(db.session, db.session.get(RoutineGraph, run.graph_id))) == {1, 2, 3}
    db.session.commit()
    done(repository, started.operation_id)
    assert advance_graphs(repository) == 1 and job_for(bindings, 2, due)


@pytest.mark.integration
@pytest.mark.parametrize("start_first", [True, False])
def test_postgres_a_start_and_switching_adding_off_at_once_open_no_run_that_cannot_go_on(
    linked, monkeypatch, start_first,
):
    app, repository, _ = linked
    due, target = upcoming(), "mixadding"
    workspace = new_workspace(spotify_id="adding")
    db.session.add(workspace)
    db.session.commit()
    add_link(workspace, "collected", enabled=True, target=target)
    rows = [saved(workspace, target), saved(workspace, target, "drip", params={"drip_count": 3})]
    graph = accept(workspace, graph_args((1, [], None), (2, [1], [{"action": "add", "count": 3}])),
                   {node: row.id for node, row in enumerate(rows, 1)})
    workspace_id, graph_id, first = workspace.id, graph.id, rows[0].id
    cadence = build_cadence(rows[0]).fingerprint
    db.session.commit()

    def start():
        return admit_scheduled(repository, first, cadence, due)

    def switch_off():
        try:
            RaidLinkService.update_link(workspace_id, target, drip_enabled=False)
        except LinkedRunUnderWay:
            return "refused"
        return "off"

    if start_first:
        started, adding = in_order(app, monkeypatch, (routine_graph_activation, "capture_schedule"), start, switch_off)
    else:
        # The change has looked for a run here and found none.
        adding, started = in_order(app, monkeypatch, (raid_link_service, "commit_or_stage"), switch_off, start)
    assert (started.state, adding) == (("admitted", "refused") if start_first else ("skipped", "off"))
    db.session.expire_all()
    assert RoutineGraphRun.query.filter_by(graph_id=graph_id, state="running").count() == start_first
