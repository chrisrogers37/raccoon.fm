"""A reviewer's change landing between graph validation and command capture never runs or substitutes."""

import pytest
from sqlalchemy import insert, update

from raccoon.models import RoutineGraphRun, Schedule, db
from raccoon.models.db import JobExecution, RaidPlaylistLink, TrackLock
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.routine_graph_activation import accept_reviewed_graph, review_graph
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from tests.playlist_setup_fixtures import add_link
from tests.services.operations.test_routine_graph_runtime import (
    ACCEPTED,
    DUE,
    done,
    job_for,
    nodes,
    run_state,
    saved_schedule,
    start,
)
from tests.services.operations.test_routine_graph_runtime import (
    world as world,  # noqa: F401
)
from tests.services.test_routine_graph_activation import graph_args

SHAPE = [(1, []), (2, [1])]


def relink(storage, target):
    storage.execute(update(RaidPlaylistLink).where(RaidPlaylistLink.target_playlist_id == target)
                    .values(raid_playlist_id="col2"))


def move_link(storage, target):
    storage.execute(update(RaidPlaylistLink).where(RaidPlaylistLink.target_playlist_id == target)
                    .values(target_playlist_id="elsewhere"))


def pin(storage, target):
    storage.execute(insert(TrackLock).values(
        workspace_id=db.session.get(Schedule, 1).workspace_id, spotify_playlist_id=target,
        track_uri="spotify:track:x", position=0, lock_tier="standard", created_at=ACCEPTED))


@pytest.fixture
def approved(world):  # noqa: F811
    rows = {node: saved_schedule(world.id, f"t{node}") for node, _ in SHAPE}
    db.session.add_all(rows.values())
    db.session.commit()
    for node in rows:
        add_link(world, "col1", target=f"t{node}", enabled=True)
    args = graph_args(*[(node, deps, None) for node, deps in SHAPE])
    bindings = {node: row.id for node, row in rows.items()}
    digest = review_graph(db.session, world.id, args, bindings)["digest"]
    accept_reviewed_graph(db.session, world.id, args, bindings, request_key="k", approved_digest=digest, now=ACCEPTED)
    db.session.commit()
    return world, bindings


def change_during_capture(monkeypatch, target, change):
    """Apply ``change`` in the capturing transaction after validation, right before the command is captured."""
    from raccoon.services import routine_graph_activation as activation
    from raccoon.services import routine_graph_runtime as runtime

    real = activation.capture_member
    fired = []

    def capture_member(storage, graph, schedule_id, **kwargs):
        if not fired and storage.get(Schedule, schedule_id).target_playlist_id == target:
            fired.append(schedule_id)
            change(storage, target)
        return real(storage, graph, schedule_id, **kwargs)

    monkeypatch.setattr(activation, "capture_member", capture_member)
    monkeypatch.setattr(runtime, "capture_member", capture_member)
    return fired


def standalone_admits(world, due=DUE):
    row = saved_schedule(world.id, "alone")
    db.session.add(row)
    db.session.commit()
    repository = OperationRepository()
    result = admit_scheduled(repository, row.id, build_cadence(row).fingerprint, due)
    assert result.state == "admitted"


@pytest.mark.parametrize("change", [relink, move_link])
def test_anchor_changed_mid_capture_is_skipped_with_nothing_written(approved, monkeypatch, change):
    world, bindings = approved
    fired = change_during_capture(monkeypatch, "t1", change)
    row = db.session.get(Schedule, bindings[1])
    result = admit_scheduled(
        OperationRepository(), row.id, build_cadence(row).fingerprint, DUE)
    assert fired and result.state == "skipped" and result.code == "member_modified"
    db.session.expire_all()
    assert JobExecution.query.count() == 0 and RoutineGraphRun.query.count() == 0
    standalone_admits(world)  # an unrelated stand-alone schedule is still admitted


@pytest.mark.parametrize("change", [relink, move_link])
def test_child_changed_mid_capture_blocks_without_a_substituted_write(approved, monkeypatch, change):
    world, bindings = approved
    repository = OperationRepository()
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    fired = change_during_capture(monkeypatch, "t2", change)
    assert advance_graphs(repository) == 0
    assert fired and nodes(run_id)[2].state == "blocked" and nodes(run_id)[2].reason == "member_modified"
    assert job_for(bindings, 2) is None and run_state(run_id) == "blocked"
    assert JobExecution.query.filter(JobExecution.kind.is_not(None)).count() == 1  # only the anchor's job
    standalone_admits(world)


def test_pins_stay_dynamic_during_capture(approved, monkeypatch):
    world, bindings = approved
    repository = OperationRepository()
    _, run_id, anchor_job = start(repository, bindings)
    done(repository, anchor_job)
    change_during_capture(monkeypatch, "t2", pin)
    assert advance_graphs(repository) == 1
    assert nodes(run_id)[2].state == "admitted" and job_for(bindings, 2) is not None
