"""Linked routines go on after a change of the sources, the collection or the archive they share."""

import pytest

from raccoon.models import RaidPlaylistLink, RoutineGraphRun, Schedule, UpstreamSource, db
from raccoon.models.db import JobExecution, PlaylistPair
from raccoon.services.operations.repository import OperationRepository
from raccoon.services.raid_sync_service import RaidSyncService
from raccoon.services.routine_graph_runtime import advance_graphs
from raccoon.services.scheduled_admission import admit_scheduled, build_cadence
from tests.paths import api_path
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link, add_pair, add_source
from tests.routes.test_linked_routine_deletion import RUNNING
from tests.routes.test_linked_routine_deletion import page as page  # noqa: F401
from tests.routes.test_owner_assets import _get, _ref, _review
from tests.routes.test_playlist_setup_routes import put_settings, reviewed_body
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


def set_up(page, *changes, says="They go on with the change."):  # noqa: F811
    """Review and save changes on the playlist setup page, whose review says what the linked routines do."""
    api = SetupSpotify(owner="owner-a")
    reviewed, body = reviewed_body(page.client, api, list(changes))
    assert says is None or f"3 linked routines use this too. {says}" in reviewed["notes"]
    reply = put_settings(page.client, api, body)
    db.session.expire_all()
    return reply


CHANGES = {
    "watch": lambda page: watch(page),
    "unwatch one of two": lambda page: unwatch(page, "src2"),
    "tracks from a source": lambda page: put(page, "raid-source-count", source_id=source("src1").id, raid_count=9),
    "tracks added per run": lambda page: put(page, "raid-link", drip_count=7),
    "unpair the archive": lambda page: remove(page, "pair"),
    "several on the setup page": lambda page: set_up(
        page, {"op": "remove_source", "source_id": source("src2").id}, {"op": "set_drip", "drip_count": 7},
        {"op": "replace_archive", "playlist_id": "arc2"}),
}


@pytest.mark.parametrize("change", CHANGES)
def test_linked_routines_go_on_with_a_change(chain, change):
    before = RoutineGraphRun.query.count()
    reply = CHANGES[change](chain)
    assert reply is None or reply.status_code == 200, reply.json
    assert next_run() == chain.ids and RoutineGraphRun.query.count() == before + 1
    # Nothing about the links themselves changed, and nothing asks for a repair.
    assert all(row["graph"]["reason"] is None for row in chain.rows().values())


def test_a_source_added_on_the_setup_page_is_collected_in_the_next_run(chain):
    assert set_up(chain, {"op": "add_playlist_source", "playlist_id": "ext2"}).status_code == 200
    assert next_run() == chain.ids
    collected = JobExecution.query.filter_by(schedule_id=chain.ids[0]).one().payload["command"]["config"]["sources"]
    assert [one["source_playlist_id"] for one in collected] == ["src1", "src2", "ext2"]


ON_AGAIN = ("They go on by themselves if nothing else was changed. Otherwise they may also need “Let them go on” in "
            "Routines.")


def test_adding_switched_off_and_on_again_on_the_setup_page_stops_and_starts_linked_routines(chain):
    assert set_up(chain, {"op": "set_drip", "drip_enabled": False},
                  says="They stop, and go on by themselves when adding is on again.").status_code == 200
    assert next_run() != chain.ids
    assert set_up(chain, {"op": "set_drip", "drip_enabled": True}, says=ON_AGAIN).status_code == 200
    assert next_run() == chain.ids


OFF, ON = ({"op": "set_drip", "drip_enabled": enabled} for enabled in (False, True))


def tracks(count, switch=None):
    return {"op": "set_drip", "drip_count": count, **(switch or {})}


@pytest.mark.parametrize("saves,press", [
    ([tracks(7, OFF), tracks(3, ON)], False),
    ([OFF, tracks(7), tracks(3), ON], False),
    ([tracks(7, OFF), ON], True),
    ([OFF, {"op": "unpair_archive"}, {"op": "pair_archive", "playlist_id": "arc1"}, ON], True),
], ids=["put back in one save", "put back while adding is off", "another number", "the same archive as a new pair"])
def test_adding_on_again_starts_linked_routines_unless_a_setting_differs(chain, saves, press):
    # The higher ID keeps SQLite from giving the archive's own out again. PostgreSQL never does.
    add_pair(chain.workspace, target="another")
    for change in saves[:-1]:
        assert set_up(chain, change, says=None).status_code == 200
        assert isinstance(next_run(), str)  # why nothing starts
    assert set_up(chain, saves[-1], says=None).status_code == 200
    if press:
        assert next_run() == "member_modified"
        assert chain.repair(chain.rows()[chain.ids[0]]).status_code == 200
    assert next_run() == chain.ids


ADD_A_SOURCE = {"op": "add_playlist_source", "playlist_id": "ext2"}
UNLINK = {"op": "unlink_collection"}
LINK_ANOTHER = {"op": "link_collection", "playlist_id": "col2"}
ALL = ("raid", "drip", "shuffle")


def fewer(name="src1"):
    return {"op": "set_source_count", "source_id": source(name).id, "raid_count": 2}


def no_source():
    return [{"op": "remove_source", "source_id": source(name).id} for name in ("src1", "src2")]


def edit(page):  # noqa: F811
    page.row(1).target_playlist_name = "Renamed"
    db.session.commit()


def for_an_agent(page, change):  # noqa: F811
    """The same change as an agent sends it, with references in place of IDs."""
    change = dict(change)
    if "source_id" in change:
        ids = [row.id for row in UpstreamSource.query.order_by(UpstreamSource.id)]
        change["source_ref"] = _get(page.send)["sources"][ids.index(change.pop("source_id"))]["source_ref"]
    if "raid_count" in change:
        change["count"] = change.pop("raid_count")
    if change["op"] == "add_playlist_source":
        change["url"] = f"https://open.spotify.com/playlist/{change.pop('playlist_id')}"
    elif "playlist_id" in change:
        change["asset_ref"] = _ref(page.send, {"col2": "Collection Two"}[change.pop("playlist_id")])
    return change


def both_reviews(page, changes):  # noqa: F811
    """What the setup page and an agent's preview say about the same changes, and the page's save."""
    agent = _review(page.send, _get(page.send), *(for_an_agent(page, change) for change in changes))
    api = SetupSpotify(owner="owner-a")
    reviewed, body = reviewed_body(page.client, api, changes)
    return reviewed, agent, lambda: put_settings(page.client, api, body)


# The routines, what happened before, and the changes after which they don't simply go on.
NOT_SIMPLY_ON = {
    "adding off": (("drip", "shuffle"), [], lambda: [OFF]),
    "adding off and a new source": (ALL, [], lambda: [OFF, ADD_A_SOURCE]),
    "no source left, one routine is combined": (("raid_and_shuffle", "shuffle"), [], no_source),
    "no source left and adding off": (ALL, [], lambda: [*no_source(), OFF]),
    "the collection unlinked": (ALL, [], lambda: [UNLINK]),
    "a collection linked again": (ALL, [lambda page: set_up(page, UNLINK, says=None)], lambda: [LINK_ANOTHER, ON]),
    "a new source while adding is off": (
        ("drip", "shuffle"), [lambda page: set_up(page, OFF, says=None)], lambda: [ADD_A_SOURCE]),
    "adding on after another change": (
        ALL, [lambda page: set_up(page, OFF, says=None), lambda page: set_up(page, fewer(), says=None)], lambda: [ON]),
    "one edited by hand": (ALL, [edit], lambda: [
        fewer(), {"op": "unpair_archive"}, {"op": "set_drip", "drip_count": 9}]),
}


@pytest.mark.parametrize("case", NOT_SIMPLY_ON)
def test_only_the_sentence_speaks_for_linked_routines_that_do_not_simply_go_on(chain, case):
    kinds, before, changes = NOT_SIMPLY_ON[case]
    if kinds != ALL:
        chain.build(kinds)
    for step in before:
        step(chain)
    page_says, agent_says, save = both_reviews(chain, changes())
    said, = (note for note in page_says["notes"] if "linked routines use this too" in note)
    assert page_says["notes"] == [said] and page_says["unaffected_routines"] == []
    assert {row["id"]: row["effects"] for row in page_says["affected_routines"]} == dict.fromkeys(
        chain.ids, ["is linked, see the note about linked routines"])
    assert said in agent_says["consequences"] and set(agent_says["consequences"]) - {said} <= {
        "Unused source links are removed from collecting routines. Existing playlist tracks remain."}
    assert [[effect["type"] for effect in row["effects"]] for row in agent_says["affected_routines"]] == [
        ["linked_see_consequences"]] * len(chain.ids)
    assert agent_says["stranded_routines"] == []
    assert save().status_code == 200
    assert isinstance(next_run(), str)  # why nothing starts


def test_other_routines_beside_linked_ones_that_stop_keep_their_own_lines(chain):
    adds, collects = saved(chain.workspace, TARGET, "drip"), saved(chain.workspace, TARGET, "raid_and_shuffle")
    page_says, agent_says, _ = both_reviews(chain, [*no_source(), UNLINK])
    assert [note.split(" stay")[0].split(" skip")[0] for note in page_says["notes"][:2]] == [
        f"Collect and shuffle (#{collects.id})", f"Saved runs of Add collected tracks (#{adds.id})"]
    assert agent_says["consequences"][:2] == [
        "Other routines without sources retain their timers, and their other steps can still run.",
        "Other saved runs skip adding tracks until a collection is linked."]
    assert len(agent_says["stranded_routines"]) == 1


def test_a_change_without_effect_says_nothing_about_routines_that_have_stopped(chain):
    edit(chain)
    page_says, agent_says, _ = both_reviews(chain, [{**fewer(), "raid_count": 5}])
    assert page_says["notes"] == ["No existing routines are affected. This does not schedule anything."]
    assert agent_says["affected_routines"] == []


def test_the_older_lines_stay_when_linked_routines_simply_go_on(chain):
    page_says, agent_says, _ = both_reviews(chain, [fewer()])
    assert [row["effects"] for row in page_says["affected_routines"]] == [["will collect 2 per run from src1"]]
    assert [[effect["type"] for effect in row["effects"]] for row in agent_says["affected_routines"]] == [
        ["collect_source_limit_changed"]]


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
    USE + "They have stopped already. After this change they may still need “Let them go on” in Routines.")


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
    also = USE + (
        "They are stopped while adding is off. After this change they may also need “Let them go on” in Routines.")
    assert notes(chain) == {
        "settings": also, "unwatch": also, "count": also, "off": also, "stop": STOPPED,
        "on": USE + ON_AGAIN,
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
