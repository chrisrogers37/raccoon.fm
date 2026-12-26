"""Linked routines go on after a change of the sources, the collection or the archive they share."""

import pytest

from raccoon.models import RaidPlaylistLink, RoutineGraphRun, Schedule, UpstreamSource, db
from raccoon.models.db import JobExecution, PlaylistPair
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.raid_sync_service import RaidSyncService
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from tests.paths import api_path
from tests.playlist_setup_fixtures import TARGET, add_link, add_pair, add_source
from tests.routes.test_linked_routine_deletion import RUNNING
from tests.routes.test_linked_routine_deletion import page as page  # noqa: F401
from tests.services.operations.test_routine_graph_runtime import done
from tests.services.test_routine_graph_activation import saved
from tests.services.test_routine_graph_closing import next_run, upcoming


@pytest.fixture
def chain(page):  # noqa: F811
    """Collect, then add, then shuffle, with two sources, a collection and an archive."""
    add_source(page.workspace, "src2")
    add_link(page.workspace, name="New finds", enabled=True)
    add_pair(page.workspace)
    page.build(("raid", "drip", "shuffle"))
    return page


def source(name):
    return UpstreamSource.query.filter_by(source_playlist_id=name).one()


def put(page, path, **body):  # noqa: F811
    reply = page.client.put(api_path(f"/playlist/{TARGET}/{path}"), json=body)
    db.session.expire_all()
    return reply


def remove(page, path):  # noqa: F811
    reply = page.client.delete(api_path(f"/playlist/{TARGET}/{path}"))
    db.session.expire_all()
    return reply


def adding(page, enabled):  # noqa: F811
    return put(page, "raid-link", drip_enabled=enabled)


def unwatch(page, name):  # noqa: F811
    reply = page.client.post(api_path(f"/playlist/{TARGET}/raid-unwatch"), json={"source_id": source(name).id})
    db.session.expire_all()
    return reply


def watch(page):  # noqa: F811
    RaidSyncService.watch_playlist(page.workspace.id, TARGET, "Mix", "src3", auto_schedule=False)
    db.session.expire_all()


CHANGES = {
    "watch": lambda page: watch(page),
    "unwatch one of two": lambda page: unwatch(page, "src2"),
    "tracks from a source": lambda page: put(page, "raid-source-count", source_id=source("src1").id, raid_count=9),
    "tracks added per run": lambda page: put(page, "raid-link", drip_count=7),
    "unpair the archive": lambda page: remove(page, "pair"),
}


@pytest.mark.parametrize("change", CHANGES)
def test_linked_routines_go_on_with_a_change(chain, change):
    before = RoutineGraphRun.query.count()
    reply = CHANGES[change](chain)
    assert reply is None or reply.status_code == 200, reply.json
    assert next_run() == chain.ids and RoutineGraphRun.query.count() == before + 1
    # Nothing about the links themselves changed, and nothing asks for a repair.
    assert all(row["graph"]["reason"] is None for row in chain.rows().values())


def test_a_routine_changed_by_hand_before_is_not_approved_along_with_the_change(chain):
    chain.row(2).target_playlist_name = "Renamed"
    db.session.commit()
    assert put(chain, "raid-source-count", source_id=source("src1").id, raid_count=9).status_code == 200
    assert next_run() == "member_modified"
    # Only that one is missing an approval, so the owner's look at it is enough.
    assert chain.repair(chain.rows()[chain.ids[0]]).status_code == 200 and next_run() == chain.ids


def test_a_change_during_a_run_lets_it_end_and_counts_from_the_next_step(chain):
    repository, due = OperationRepository(), upcoming()
    anchor = db.session.get(Schedule, chain.ids[0])
    started = admit_scheduled(repository, anchor.id, build_cadence(anchor).fingerprint, due)
    assert started.state == "admitted"
    assert put(chain, "raid-source-count", source_id=source("src1").id, raid_count=9).status_code == 200
    ran, job = [], started.operation_id
    while job:
        ran.append(db.session.get(JobExecution, job).schedule_id)
        done(repository, job)
        advance_graphs(repository)
        db.session.expire_all()
        job = next(iter(db.session.scalars(
            db.select(JobExecution.id).filter_by(scheduled_for=due, state="queued"))), None)
    run, = RoutineGraphRun.query
    assert ran == chain.ids and run.state == "succeeded"
    assert next_run(day=1) == chain.ids
    collected = JobExecution.query.filter_by(schedule_id=chain.ids[0]).order_by(JobExecution.id)
    counts = [[one["raid_count"] for one in job.payload["command"]["config"]["sources"]] for job in collected]
    assert counts == [[5, 5], [9, 5]]


def test_linked_routines_stop_while_adding_is_off_and_go_on_by_themselves(chain):
    assert adding(chain, False).status_code == 200
    assert next_run() != chain.ids
    assert "close_intent" not in chain.rows()[chain.ids[0]]["graph"]
    assert adding(chain, True).status_code == 200 and next_run() == chain.ids


def test_another_change_while_adding_is_off_takes_the_owners_look(chain):
    adding(chain, False)
    put(chain, "raid-source-count", source_id=source("src1").id, raid_count=9)
    adding(chain, True)
    assert next_run() == "member_modified"
    assert chain.repair(chain.rows()[chain.ids[0]]).status_code == 200 and next_run() == chain.ids


def test_adding_does_not_matter_to_linked_routines_that_add_nothing(chain):
    chain.build(("raid", "shuffle"))
    assert adding(chain, False).status_code == 200 and next_run() == chain.ids
    assert remove(chain, "raid-link").status_code == 200 and next_run(day=1) == chain.ids


@pytest.mark.parametrize("change", ["adding off", "no collection"])
def test_a_change_that_ends_a_run_under_way_waits_for_it(chain, change):
    make = (lambda: adding(chain, False)) if change == "adding off" else (lambda: remove(chain, "raid-link"))
    run = chain.run()
    refused = make()
    assert (refused.status_code, refused.json["error_code"], refused.json["message"]) == (
        409, "linked_run_under_way", RUNNING)
    assert RaidPlaylistLink.query.one().drip_enabled
    db.session.get(RoutineGraphRun, run.id).state = "succeeded"
    db.session.commit()
    assert make().status_code == 200 and next_run() != chain.ids


def test_an_open_run_of_links_that_stopped_already_stops_no_change(chain):
    chain.row(2).target_playlist_name = "Renamed"
    db.session.commit()
    chain.run()
    assert adding(chain, False).status_code == 200


def test_a_paused_routine_is_kept_approved_too(chain):
    chain.row(1).is_enabled = False
    db.session.commit()
    assert remove(chain, "pair").status_code == 200 and PlaylistPair.query.count() == 0
    chain.row(1).is_enabled = True
    db.session.commit()
    assert next_run() == chain.ids


USE = "3 linked routines use this too. "
GO_ON, STOPPED = USE + "They go on with the change.", (
    USE + "They have stopped already, and this change doesn’t start them again.")


def notes(page):  # noqa: F811
    db.session.expire_all()
    return page.client.get(api_path(f"/playlist/{TARGET}/raid-status")).json["raid_status"]["linked_routines"]


def test_each_kind_of_change_says_what_it_does_to_linked_routines(chain):
    assert notes(chain) == {
        "settings": GO_ON,
        "unwatch": GO_ON,
        "count": USE + "They keep their own number of tracks per run.",
        "off": USE + "They stop, and go on by themselves when adding is on again.",
        "on": GO_ON,
        "stop": USE + "They stop. To start them again, switch adding on for a linked collection and choose "
                      "“Let them go on” in Routines.",
    }
    adding(chain, False)
    also = USE + "They are stopped while adding is off. After this change they also need “Let them go on” in Routines."
    assert notes(chain) == {
        "settings": also, "unwatch": also, "count": also, "off": also, "stop": STOPPED,
        "on": USE + "They go on by themselves, unless something else was changed while adding was off.",
    }
    adding(chain, True)
    chain.row(2).target_playlist_name = "Renamed"
    db.session.commit()
    assert set(notes(chain).values()) == {STOPPED}


def test_unwatching_the_last_source_says_that_a_linked_routine_loses_it(chain):
    other = saved(chain.workspace, TARGET, "raid", ids=["src1", "src9"])
    other.id = 1000
    db.session.commit()
    assert unwatch(chain, "src2").status_code == 200
    stops = USE + "They stop. To start them again, add a source and choose “Let them go on” in Routines."
    assert (notes(chain)["settings"], notes(chain)["unwatch"]) == (GO_ON, stops)


def test_linked_routines_that_add_nothing_go_on_with_every_change(chain):
    chain.build(("raid", "shuffle"))
    assert set(notes(chain).values()) == {GO_ON.replace("3", "2")}


def test_only_routines_that_use_the_setup_are_named(chain):
    chain.build(("shuffle", "shuffle"))
    assert notes(chain) is None


def test_a_paused_routine_counts_as_stopped(chain):
    chain.row(1).is_enabled = False
    db.session.commit()
    assert set(notes(chain).values()) == {STOPPED}
