"""Graph jobs retain enough evidence to prove their playlist writes."""

from copy import deepcopy

from shuffify.models import db
from shuffify.services.operations.commands.routine_facts import proves_playlist_write
from shuffify.services.routine_graph_activation import accept_reviewed_graph, review_graph
from shuffify.services.routine_graph_runtime import advance_graphs
from tests.conftest import db_app, sample_token  # noqa: F401
from tests.services.operations.test_routine_commands import routine  # noqa: F401
from tests.services.operations.test_routine_graph_runtime import (
    ACCEPTED,
    job_for,
    run_state,
    saved_schedule,
    start,
)
from tests.services.test_routine_graph_activation import graph_args


def test_two_verified_graph_writes_report_a_verified_effect(routine):  # noqa: F811
    world, workspace_id = routine.world, routine.workspace.id
    world.playlists["other"] = deepcopy(world.playlists["target"])
    rows = {1: saved_schedule(workspace_id, "target"), 2: saved_schedule(workspace_id, "other")}
    db.session.add_all(rows.values())
    db.session.flush()
    args = graph_args((1, [], None), (2, [1], None))
    bindings = {node: row.id for node, row in rows.items()}
    digest = review_graph(db.session, workspace_id, args, bindings)["digest"]
    accept_reviewed_graph(
        db.session, workspace_id, args, bindings, request_key="k1", approved_digest=digest, now=ACCEPTED)
    db.session.commit()

    _, run_id, anchor_id = start(routine.repository, bindings)
    assert routine.run(routine.repository.get(anchor_id)).state == "succeeded"
    assert advance_graphs(routine.repository) == 1
    child = routine.repository.get(job_for(bindings, 2))
    assert routine.run(child).state == "succeeded"
    advance_graphs(routine.repository)

    assert len(world.writes) == 2 and run_state(run_id) == "succeeded"
    for operation_id in (anchor_id, child.id):
        job = routine.repository.get(operation_id)
        assert proves_playlist_write(operation_id, {"result_detail": job.result_json}, job.journal)
