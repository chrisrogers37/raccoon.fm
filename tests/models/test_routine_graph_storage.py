"""Routine graph storage: constraints, cascades and migration parity."""

from datetime import datetime, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.exc import IntegrityError

from shuffify.models import (
    RoutineGraph,
    RoutineGraphMember,
    RoutineGraphNodeRun,
    RoutineGraphRun,
    Schedule,
    db,
)
from shuffify.services.account_closure import _erase_grant_page
from shuffify.services.operations.repository import OperationRepository
from shuffify.services.routine_graph_runtime import advance_graphs
from shuffify.services.workspace_control import withdraw_workspace
from tests.playlist_setup_fixtures import add_routine
from tests.workspaces import new_workspace

NOW = datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc)
TABLES = {"routine_graphs", "routine_graph_members", "routine_graph_runs", "routine_graph_node_runs"}


@pytest.fixture
def world(db_app):
    db.session.execute(sa.text("PRAGMA foreign_keys=ON"))
    workspace = new_workspace()
    db.session.add(workspace)
    db.session.commit()
    return workspace


def graph(workspace, key="req-1"):
    row = RoutineGraph(workspace_id=workspace.id, request_key=key, digest="d" * 64, plan={"nodes": []},
                       anchor_id=1, accepted_at=NOW)
    db.session.add(row)
    db.session.commit()
    return row


def member(row, node_id, schedule):
    db.session.add(RoutineGraphMember(graph_id=row.id, node_id=node_id, schedule_id=schedule.id,
                                      schedule_created_at=NOW, revision="r1"))
    db.session.commit()


def rejected(action):
    with pytest.raises(IntegrityError):
        action()
    db.session.rollback()


def test_request_key_is_unique_per_workspace(world):
    graph(world)
    other = new_workspace(spotify_id="another")
    db.session.add(other)
    db.session.commit()
    assert graph(other).id  # same key, different workspace
    rejected(lambda: graph(world))


def test_one_schedule_belongs_to_one_graph_and_node_ids_are_per_graph(world):
    first, second = graph(world), graph(world, "req-2")
    schedule = add_routine(world, "shuffle")
    member(first, 1, schedule)
    rejected(lambda: member(second, 1, schedule))
    rejected(lambda: member(first, 1, add_routine(world, "shuffle")))
    member(second, 1, add_routine(world, "shuffle"))
    assert RoutineGraphMember.query.count() == 2


def test_schedule_deletion_removes_member_but_graph_receipt_remains(world):
    row = graph(world)
    schedule = add_routine(world, "shuffle")
    member(row, 1, schedule)
    db.session.delete(schedule)
    db.session.commit()
    assert RoutineGraphMember.query.count() == 0
    assert db.session.get(RoutineGraph, row.id).plan == {"nodes": []}


def test_runs_are_unique_per_slot_and_default_seq(world):
    row = graph(world)
    db.session.add(RoutineGraphRun(graph_id=row.id, scheduled_for=NOW, state="running"))
    db.session.commit()
    assert RoutineGraphRun.query.one().seq == 0
    rejected(lambda: (db.session.add(RoutineGraphRun(graph_id=row.id, scheduled_for=NOW, state="running")),
                      db.session.commit()))


def test_node_runs_default_and_operation_unique_without_foreign_key(world):
    row = graph(world)
    run = RoutineGraphRun(graph_id=row.id, scheduled_for=NOW, state="running")
    db.session.add(run)
    db.session.commit()
    db.session.add_all([RoutineGraphNodeRun(run_id=run.id, node_id=1),
                        RoutineGraphNodeRun(run_id=run.id, node_id=2, operation_id=900_001)])
    db.session.commit()  # 900001 names no job_executions row: retention may remove jobs
    assert RoutineGraphNodeRun.query.filter_by(node_id=1).one().state == "waiting"
    rejected(lambda: (db.session.add(RoutineGraphNodeRun(run_id=run.id, node_id=3, operation_id=900_001)),
                      db.session.commit()))
    rejected(lambda: (db.session.add(RoutineGraphNodeRun(run_id=run.id, node_id=1)), db.session.commit()))
    targets = {fk["referred_table"] for fk in sa.inspect(db.engine).get_foreign_keys("routine_graph_node_runs")}
    assert targets == {"routine_graph_runs"}


def test_deleting_a_graph_cascades_to_members_runs_and_node_runs(world):
    row = graph(world)
    member(row, 1, add_routine(world, "shuffle"))
    run = RoutineGraphRun(graph_id=row.id, scheduled_for=NOW, state="running")
    db.session.add(run)
    db.session.commit()
    db.session.add(RoutineGraphNodeRun(run_id=run.id, node_id=1))
    db.session.commit()
    db.session.execute(sa.delete(RoutineGraph))
    db.session.commit()
    assert [m.query.count() for m in (RoutineGraphMember, RoutineGraphRun, RoutineGraphNodeRun)] == [0, 0, 0]
    assert Schedule.query.count() == 1


def test_workspace_deletion_cascades_to_graphs(world):
    graph(world)
    db.session.execute(sa.text("DELETE FROM workspaces WHERE id = :i"), {"i": world.id})
    db.session.commit()
    assert RoutineGraph.query.count() == 0


def test_withdrawal_erases_only_owned_graph_history_with_bounded_pages_and_no_cascades(db_app):
    assert db.session.scalar(sa.text("PRAGMA foreign_keys")) == 0
    withdrawn = new_workspace()
    kept = new_workspace(spotify_id="another")
    db.session.add_all([withdrawn, kept])
    db.session.commit()
    for workspace in (withdrawn, kept):
        row = graph(workspace)
        schedule = add_routine(workspace, "shuffle")
        row.anchor_id = schedule.id
        row.plan = {"nodes": [{"id": 1, "depends_on": []}]}
        member(row, 1, schedule)
        state = "running" if workspace.id == withdrawn.id else "succeeded"
        run = RoutineGraphRun(graph_id=row.id, scheduled_for=NOW, state=state)
        db.session.add(run)
        db.session.flush()
        db.session.add(RoutineGraphNodeRun(run_id=run.id, node_id=1, state="succeeded"))
        db.session.commit()

    withdraw_workspace(db.session, withdrawn.id)
    db.session.commit()
    for counts in ([2, 2, 2, 1], [2, 2, 1, 1], [2, 1, 1, 1], [1, 1, 1, 1]):
        assert _erase_grant_page(db.session, withdrawn.id, withdrawn.user_id, limit=1) is not None
        db.session.commit()
        assert advance_graphs(OperationRepository()) == 0
        models = (RoutineGraph, RoutineGraphMember, RoutineGraphRun, RoutineGraphNodeRun)
        assert [model.query.count() for model in models] == counts
    assert RoutineGraph.query.one().workspace_id == kept.id


def test_migration_matches_models_and_round_trips(db_app):
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    module = scripts.get_revision("121000000003").module
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE schedules (id INTEGER PRIMARY KEY)")
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            inspector = sa.inspect(conn)
            for name in TABLES:
                model = db.metadata.tables[name]
                assert {c["name"]: c["nullable"] for c in inspector.get_columns(name)} == {
                    c.name: c.nullable for c in model.columns}, name
                assert {u["name"] for u in inspector.get_unique_constraints(name)} == {
                    c.name for c in model.constraints if isinstance(c, sa.UniqueConstraint)}, name
                fks = inspector.get_foreign_keys(name)
                reflected = {(f["referred_table"], f["options"].get("ondelete")) for f in fks}
                assert reflected == {(f.column.table.name, f.ondelete) for f in model.foreign_keys}, name
            assert [i["name"] for i in inspector.get_indexes("routine_graph_runs")] == ["ix_routine_graph_runs_active"]
            module.downgrade()
            assert not TABLES & set(sa.inspect(conn).get_table_names())


def test_downgrade_refuses_populated_graphs_and_retains_every_row(db_app):
    scripts = ScriptDirectory(str(Path(__file__).resolve().parents[2] / "migrations"))
    module = scripts.get_revision("121000000003").module
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn, conn.begin():
        conn.exec_driver_sql("CREATE TABLE workspaces (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("CREATE TABLE schedules (id INTEGER PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO workspaces (id) VALUES (1)")
        conn.exec_driver_sql("INSERT INTO schedules (id) VALUES (1)")
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            conn.exec_driver_sql(
                "INSERT INTO routine_graphs (id, workspace_id, request_key, digest, plan, anchor_id, accepted_at) "
                "VALUES (1, 1, 'req-1', 'd', '{}', 1, '2026-12-12 09:00:00')")
            conn.exec_driver_sql(
                "INSERT INTO routine_graph_members (graph_id, node_id, schedule_id, schedule_created_at, revision) "
                "VALUES (1, 1, 1, '2026-12-12 09:00:00', 'r1')")
            conn.exec_driver_sql(
                "INSERT INTO routine_graph_runs (id, graph_id, scheduled_for, state) "
                "VALUES (1, 1, '2026-12-12 09:00:00', 'running')")
            conn.exec_driver_sql("INSERT INTO routine_graph_node_runs (run_id, node_id) VALUES (1, 1)")
            with pytest.raises(RuntimeError, match="routine_graphs holds approved graph"):
                module.downgrade()
            assert TABLES <= set(sa.inspect(conn).get_table_names())
            assert [conn.exec_driver_sql(f"SELECT COUNT(*) FROM {t}").scalar() for t in sorted(TABLES)] == [1, 1, 1, 1]
