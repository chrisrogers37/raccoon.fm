"""The owner Routines list reports an approved graph from the anchor's real worker registration."""

import pytest

from raccoon import scheduler as scheduler_module
from raccoon.models import Schedule, db
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_activation_service import schedule_payloads
from raccoon.services.workspace_control import set_workspace_paused
from tests.services.operations.test_routine_graph_runtime import world as world  # noqa: F401
from tests.services.operations.test_routine_graph_scheduler import (
    approve,
    refreshed,
    save,
    worker,
)
from tests.services.operations.test_scheduler_recovery import scheduler_clock as scheduler_clock  # noqa: F401
from tests.services.operations.test_scheduler_recovery import (
    scheduler_database as scheduler_database,  # noqa: F401 - isolate worker and owner transactions
)

SHAPE = [(1, []), (2, [1]), (3, [1, 2]), (4, [])]


@pytest.fixture(autouse=True)
def real_snapshot(monkeypatch):
    """Serve the list from the running worker's own registration snapshot, never a hand-made one."""
    holder = {}
    monkeypatch.setattr(
        scheduler_module.WorkerControlClient, "registrations",
        lambda self, ids: holder["runner"].registration_snapshot(ids),
    )
    return holder


def rows(bindings):
    found = {row["schedule_id"]: row for row in schedule_payloads(Schedule.query.order_by(Schedule.id).all())}
    return {node: found[schedule_id] for node, schedule_id in bindings.items()}


def test_children_are_linked_to_the_anchor_without_a_timer_of_their_own(
    world, db_app, scheduler_clock, real_snapshot,  # noqa: F811
):
    bindings = save(world, SHAPE)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        real_snapshot["runner"] = runner
        assert runner.ready.wait(10)
        before = rows(bindings)
        approve(world, bindings, SHAPE)
        refreshed(runner)
        after = rows(bindings)
    assert before[2]["registration"]["next_run_at"] and "graph" not in before[2]  # independent until approved
    anchor = after[1]
    assert anchor["state"] == "active" and anchor["registration"]["next_run_at"]
    assert anchor["graph"]["role"] == "anchor" and anchor["graph"]["reason"] is None
    for position, (node, upstream) in enumerate(((2, [1]), (3, [1, 2]), (4, [])), 2):
        child = after[node]
        assert child["state"] == "active" and child["registration"]["next_run_at"] is None
        assert child["registration"]["status"] == "registered"
        assert child["graph"] == {
            "role": "linked", "anchor_id": bindings[1], "reason": None, "reason_label": None,
            "upstream_ids": sorted(bindings[parent] for parent in upstream), "position": position, "others": "continue",
        }


def test_an_invalid_membership_needs_attention_everywhere_with_no_next_run(
    world, db_app, scheduler_clock, real_snapshot,  # noqa: F811
):
    bindings = save(world, SHAPE)
    approve(world, bindings, SHAPE)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        real_snapshot["runner"] = runner
        assert runner.ready.wait(10)
        assert rows(bindings)[1]["state"] == "active"
        db.session.get(Schedule, bindings[3]).schedule_value = "every_3d"  # edited after approval
        db.session.commit()
        after = rows(bindings)
    for node in (1, 2, 3, 4):
        assert after[node]["state"] == "needs_attention"
        assert after[node]["registration"]["next_run_at"] is None
        assert after[node]["graph"]["reason"] == "member_modified"
        assert after[node]["graph"]["reason_label"]


def test_paused_and_workspace_paused_rows_keep_their_own_state(
    world, db_app, scheduler_clock, real_snapshot,  # noqa: F811
):
    bindings = save(world, SHAPE)
    approve(world, bindings, SHAPE)
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        real_snapshot["runner"] = runner
        assert runner.ready.wait(10)
        db.session.get(Schedule, bindings[2]).is_enabled = False
        db.session.commit()
        paused = rows(bindings)
        assert paused[2]["state"] == "paused" and paused[2]["graph"]["role"] == "linked"
        assert paused[1]["state"] == "needs_attention" and paused[1]["graph"]["reason"] == "member_ineligible"
        db.session.get(Schedule, bindings[2]).is_enabled = True
        db.session.commit()
        set_workspace_paused(db.session, world.id, True)
        db.session.commit()
        held = rows(bindings)
    assert {row["state"] for row in held.values()} == {"workspace_paused"}
    assert all(row["registration"]["next_run_at"] is None for row in held.values())


def test_an_unlinked_routine_keeps_its_ordinary_row(world, db_app, scheduler_clock, real_snapshot):  # noqa: F811
    bindings = save(world, [(1, []), (2, [])])
    with worker(db_app, OperationRepository(), scheduler_clock) as runner:
        real_snapshot["runner"] = runner
        assert runner.ready.wait(10)
        found = rows(bindings)
    assert all("graph" not in row and row["state"] == "active" for row in found.values())
