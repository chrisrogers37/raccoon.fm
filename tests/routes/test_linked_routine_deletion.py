"""Deleting one of several linked routines, from the page, by an agent and with the last source."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from raccoon.enums import ActivityType
from raccoon.models import RoutineGraph, RoutineGraphMember, RoutineGraphRun, Schedule, UpstreamSource, db
from raccoon.models.db import ActivityLog, Workspace
from raccoon.services.owner import schedules
from raccoon.services.raid_sync_service import RaidSyncService
from raccoon.services.routine_graph_activation import validate_members
from raccoon.services.schedule_utils import schedule_revision
from raccoon.services.scheduler_service import stage_delete
from tests.paths import api_path
from tests.playlist_setup_fixtures import TARGET, SetupSpotify, add_link, add_source
from tests.routes.live_review_helpers import reviewed_delete
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_mcp_playlist_targets import connected, provider
from tests.routes.test_mcp_read_tools import call
from tests.routes.test_owner_schedules import _apply, _args
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.services.test_routine_graph_closing import links, next_run

RUNNING = ("These routines are running right now. Try again when they are done. "
           "You can follow the run in Activity.")


class Page:
    def __init__(self, app, client, workspace, send):
        self.client, self.workspace, self.send = client, workspace, send
        add_source(workspace, "src1")
        self.build(("raid", "shuffle", "shuffle"))

    def build(self, kinds):
        """Link new routines of these kinds, each after the one before it, instead of those there are."""
        for ident in getattr(self, "ids", ()):
            stage_delete(db.session.get(Schedule, ident))
        rows = [saved(self.workspace, TARGET, kind, params={"drip_count": 3} if kind == "drip" else None)
                for kind in kinds]
        collect, shuffle = {"action": "collect"}, {"action": "shuffle"}
        steps = {"raid": [collect], "shuffle": [shuffle], "raid_and_shuffle": [collect, shuffle],
                 "drip": [{"action": "add", "count": 3}]}
        self.graph = accept(
            self.workspace, graph_args(*((node, [node - 1] if node > 1 else [], steps[kind])
                                         for node, kind in enumerate(kinds, 1))),
            {node: row.id for node, row in enumerate(rows, 1)}, key="-".join(kinds))
        db.session.commit()
        self.ids = [row.id for row in rows]

    def row(self, index):
        return db.session.get(Schedule, self.ids[index])

    def delete(self, index, **choice):
        return self.confirm(index, {**reviewed_delete(self.row(index)), **choice})

    def confirm(self, index, body):
        reply = self.client.delete(api_path(f"/schedules/{self.ids[index]}"), json=body)
        db.session.expire_all()
        return reply

    def preview(self, index, **choice):
        return self.send(schedules.DELETE, _args(self.row(index), **choice))

    def unwatch(self):
        body = {"source_id": UpstreamSource.query.one().id}
        reply = self.client.post(api_path(f"/playlist/{TARGET}/raid-unwatch"), json=body)
        db.session.expire_all()
        return reply

    def rows(self):
        db.session.expire_all()
        return {row["schedule_id"]: row for row in self.client.get(api_path("/routines")).json["routines"]}

    def repair(self, row):
        reply = self.client.post(api_path(f"/schedules/{row['schedule_id']}/close-links"), json={
            "expected_revision": row["schedule_revision"], "intent": row["graph"]["close_intent"], "confirmed": True})
        db.session.expire_all()
        return reply

    def last_source_routine(self):
        db.session.expire_all()
        return RaidSyncService.get_raid_status(self.workspace.id, TARGET)["last_source_routine"]

    def left(self):
        db.session.expire_all()
        return [ident for ident in self.ids if db.session.get(Schedule, ident)]

    def run(self, state="running"):
        now = datetime.now(timezone.utc)
        run = RoutineGraphRun(graph_id=self.graph.id, scheduled_for=now - timedelta(minutes=5), state=state)
        db.session.add(run)
        db.session.commit()
        return run


@pytest.fixture
def page(db_app):
    client, wid, token, grant = connected(db_app)
    set_write(client, grant, True)
    api = SetupSpotify(owner="owner-a")
    with provider(api), patch("raccoon.routes.require_auth", return_value=api):
        yield Page(db_app, client, db.session.get(Workspace, wid), lambda tool, args: call(db_app, token, tool, args))


def deletions():
    return ActivityLog.query.filter_by(activity_type=ActivityType.SCHEDULE_DELETE).count()


def test_the_others_go_on_unless_all_are_deleted(page):
    first, second, third = page.ids
    # A page that was open before the update sends no choice.
    assert page.delete(0).status_code == 200
    assert links() == [[(second, []), (third, [second])]] and deletions() == 1
    graph = RoutineGraph.query.order_by(RoutineGraph.id.desc()).first()
    assert graph.anchor_id == second and set(validate_members(db.session, graph)) == {2, 3}
    listed = page.client.get(api_path("/routines")).json["routines"]
    assert {row["schedule_id"]: (row["graph"]["role"], row["graph"]["reason"]) for row in listed} == {
        second: ("anchor", None), third: ("linked", None)}
    assert next_run() == [second, third]
    body = {**reviewed_delete(page.row(1)), "linked": "delete_all"}
    assert page.confirm(1, body).status_code == 200
    assert page.left() == [] and links() == [] and deletions() == 3
    assert page.confirm(1, body).status_code == 200 and deletions() == 3  # the same confirmation again


def test_the_last_one_becomes_an_ordinary_routine(page):
    assert page.delete(2, linked="continue").status_code == 200
    assert page.delete(0, linked="continue").status_code == 200
    assert page.left() == [page.ids[1]] and links() == []
    row, = page.client.get(api_path("/routines")).json["routines"]
    assert "graph" not in row


def test_a_run_under_way_keeps_the_links_but_not_a_complete_deletion(page):
    before = links()
    run = page.run()
    refused = page.delete(1)
    assert (refused.status_code, refused.json["error_code"], refused.json["message"]) == (
        409, "linked_run_under_way", RUNNING)
    asked = page.preview(1)["error"]
    assert (asked["code"], asked["retryable"], asked["next_action"]) == ("playlist_busy", True, RUNNING)
    assert page.left() == page.ids and links() == before and not deletions()
    db.session.get(RoutineGraphRun, run.id).state = "blocked"
    db.session.commit()
    review = page.preview(1)["data"]
    page.run("running").scheduled_for += timedelta(minutes=1)
    db.session.commit()
    assert _apply(page.send, review)["error"]["next_action"] == RUNNING and links() == before
    assert page.delete(1, linked="delete_all").status_code == 200 and page.left() == []


@pytest.mark.parametrize("choice", ["", "all", None, True, ["delete_all"]])
def test_an_unknown_choice_deletes_nothing(page, choice):
    reply = page.delete(0, linked=choice)
    assert (reply.status_code, reply.json["error_code"]) == (409, "review_changed")
    assert page.left() == page.ids


def test_an_agent_reads_what_happens_to_the_others(page):
    first, second, third = page.ids
    review = page.preview(1)["data"]
    assert review["graph_effect"] == "others_continue"
    assert review["linked_note"] == (
        "The other 2 linked routines go on without it, at the same time and in the same order.")
    assert [row["schedule_id"] for row in review["linked_routines"]] == [first, third]
    assert review["linked_routines"][0]["job_type"] == "raid"
    everything = page.preview(1, linked_routines="delete_all")["data"]
    assert everything["graph_effect"] == "all_deleted"
    assert everything["linked_note"] == "All 3 linked routines are deleted, and none of them runs any more."
    assert _apply(page.send, review)["data"]["deleted"] is True
    assert links() == [[(first, []), (third, [first])]]
    assert _apply(page.send, everything)["error"]["code"] == "review_changed"
    last = page.preview(0)["data"]
    assert last["linked_note"] == "The other linked routine goes on without it, at the same time, on its own."
    assert _apply(page.send, page.preview(0, linked_routines="delete_all")["data"])["ok"] and page.left() == []


def test_the_choice_belongs_to_a_deletion_only(page):
    args = _args(page.row(0), desired_enabled=False, linked_routines="continue")
    assert page.send(schedules.STATE, args)["error"]["code"] == "invalid_input"
    assert page.preview(0, linked_routines="some")["error"]["code"] == "invalid_input"
    single = saved(page.workspace, "another")
    review = page.send(schedules.DELETE, _args(single))["data"]
    assert review["graph_effect"] is None and "linked_note" not in review and "linked_routines" not in review


def test_the_others_go_on_when_the_last_source_takes_the_collecting_one_away(page):
    assert page.last_source_routine()["others"] == "continue"
    run = page.run()
    refused = page.unwatch()
    assert (refused.status_code, refused.json["error_code"], refused.json["message"]) == (
        409, "linked_run_under_way", RUNNING)
    assert page.left() == page.ids and UpstreamSource.query.count() == 1
    db.session.get(RoutineGraphRun, run.id).state = "succeeded"
    db.session.commit()
    assert page.unwatch().status_code == 200
    first, second, third = page.ids
    assert page.left() == [second, third] and links() == [[(second, []), (third, [second])]]
    assert UpstreamSource.query.count() == 0 and RoutineGraphMember.query.count() == 2
    # Their approval listed the source. They run without it, so it has to go from the approval too.
    assert next_run() == [second, third]


def test_unwatching_approves_no_routine_that_was_changed_before(page):
    page.row(2).target_playlist_name = "Renamed"
    db.session.commit()
    assert page.last_source_routine()["others"] == "changed"
    assert page.unwatch().status_code == 200
    assert links() == [[(page.ids[1], []), (page.ids[2], [page.ids[1]])]] and next_run() == "member_modified"
    # The person sees what it does now, approves that, and the links run again.
    assert page.repair(page.rows()[page.ids[1]]).status_code == 200 and next_run() == page.ids[1:]


def test_a_paused_routine_runs_again_after_it_is_resumed(page):
    page.row(2).is_enabled = False
    db.session.commit()
    assert page.last_source_routine()["others"] == "continue"
    assert page.unwatch().status_code == 200 and next_run() == "member_ineligible"
    page.row(2).is_enabled = True
    db.session.commit()
    assert next_run() == page.ids[1:]


def test_another_collecting_routine_cannot_go_on_without_a_source(db_app, page):
    page.build(("raid", "raid_and_shuffle", "shuffle"))
    assert page.last_source_routine()["others"] == "no_source"
    assert page.unwatch().status_code == 200
    rows = page.rows()
    assert next_run() != page.ids[1:] and "close_intent" not in rows[page.ids[1]]["graph"]
    # With a source again they can run, and it takes the owner's look at what they do now.
    add_source(page.workspace, "src2")
    db.session.commit()
    assert page.repair(page.rows()[page.ids[2]]).status_code == 200 and next_run() == page.ids[1:]


@pytest.mark.parametrize("stopped, reason, others, note", [
    ("paused", "member_ineligible", "continue", "go on without it, at the same time and in the same order."),
    ("paused and changed", "member_ineligible", "changed", "stay stopped, because one of them was changed after they "
     "were linked. Open Routines on the site and choose Let them go on."),
    ("no source", "invalid_graph", "unusable", "stay stopped, because one of them can't run the way it is set up now."),
])
def test_links_that_are_stopped_already_say_what_a_deletion_changes(page, stopped, reason, others, note):
    if stopped == "no source":
        page.build(("raid", "raid_and_shuffle", "shuffle"))
        db.session.delete(UpstreamSource.query.one())
    else:
        page.row(1).is_enabled = False
        page.row(2).target_playlist_name = "Renamed" if "changed" in stopped else page.row(2).target_playlist_name
    db.session.commit()
    graph = page.rows()[page.ids[0]]["graph"]
    assert (graph["reason"], graph["others"]) == (reason, others)
    # The button is there exactly when the sentence names it.
    assert ("close_intent" in graph) == ("Let them go on" in note)
    assert page.preview(0)["data"]["linked_note"] == f"The other 2 linked routines {note}"


def test_a_paused_routine_before_a_changed_one_does_not_take_the_repair_away(page):
    page.row(1).is_enabled = False
    page.row(2).target_playlist_name = "Renamed"
    db.session.commit()
    assert page.delete(0, linked="continue").status_code == 200
    row = page.rows()[page.ids[1]]
    assert row["graph"]["reason"] == "member_ineligible" and page.repair(row).status_code == 200
    # Only the pause is left, and that takes the owner's own word.
    assert "close_intent" not in page.rows()[page.ids[1]]["graph"] and next_run() == "member_ineligible"
    page.row(1).is_enabled = True
    db.session.commit()
    assert next_run() == page.ids[1:]


def test_revision_of_the_others_is_untouched(page):
    before = {ident: schedule_revision(db.session.get(Schedule, ident)) for ident in page.ids[1:]}
    assert page.delete(0).status_code == 200
    assert {ident: schedule_revision(db.session.get(Schedule, ident)) for ident in page.ids[1:]} == before


def test_links_that_unwatching_broke_before_run_again_after_the_repair(page):
    stage_delete(page.row(0))
    db.session.delete(UpstreamSource.query.one())
    db.session.commit()
    row = page.rows()[page.ids[1]]
    assert row["graph"]["reason"] == "member_removed" and next_run() == "no_timer"
    assert page.repair(row).status_code == 200 and next_run() == page.ids[1:]


def test_a_changed_source_can_be_approved_and_the_question_says_what_that_means(page):
    add_source(page.workspace, "src2")
    UpstreamSource.query.filter_by(source_playlist_id="src2").one().raid_count = 7
    db.session.commit()
    rows = page.rows()
    assert {row["graph"]["reason"] for row in rows.values()} == {"member_modified"} and next_run() == "member_modified"
    first = UpstreamSource.query.filter_by(source_playlist_id="src1").one()
    assert [rows[i]["graph"]["does"] for i in page.ids] == [
        [f"Collect up to {first.raid_count} tracks from src1", "Collect up to 7 tracks from src2"],
        ["Shuffle the playlist"], ["Shuffle the playlist"]]
    before = links()
    assert page.repair(rows[page.ids[2]]).status_code == 200
    assert links() == before and next_run() == page.ids
    assert not any(field in row["graph"] for row in page.rows().values() for field in ("close_intent", "does"))


def test_the_question_names_a_changed_collection(page):
    collection = add_link(page.workspace, name="New finds", enabled=True)
    page.build(("raid", "drip"))
    assert next_run() == page.ids
    collection.raid_playlist_id, collection.raid_playlist_name = "col2", "Old finds"
    db.session.commit()
    row = page.rows()[page.ids[1]]
    assert row["graph"]["does"] == ["Add up to 3 tracks from Old finds"]
    assert page.repair(row).status_code == 200 and "close_intent" not in page.rows()[page.ids[1]]["graph"]


@pytest.mark.parametrize("change", ["source", "routine"])
def test_a_change_between_the_question_and_the_press_is_not_approved_unseen(page, change):
    stage_delete(page.row(0))
    db.session.commit()
    row = page.rows()[page.ids[1]]
    if change == "source":
        UpstreamSource.query.one().raid_count += 1
    else:
        page.row(2).target_playlist_name = "Renamed"  # not the routine that was pressed
    db.session.commit()
    refused = page.repair(row)
    assert (refused.status_code, refused.json["error_code"]) == (409, "review_changed")
    assert next_run() == "no_timer"
    assert page.repair(page.rows()[page.ids[1]]).status_code == 200 and next_run() == page.ids[1:]


def test_deleting_approves_nothing_and_says_so(page):
    second = page.ids[1]
    page.row(1).target_playlist_name = "Renamed"
    db.session.commit()
    rows = page.rows()
    # Without the changed one the two others go on. With it they stay stopped.
    assert [rows[i]["graph"]["others"] for i in page.ids] == ["changed", "continue", "changed"]
    review = page.preview(0)["data"]
    assert review["graph_effect"] == "others_stay_stopped" and review["linked_note"] == (
        "The other 2 linked routines stay stopped, because one of them was changed after they were linked. "
        "Open Routines on the site and choose Let them go on.")
    assert page.delete(0, linked="continue").status_code == 200 and next_run() == "member_modified"
    assert page.repair(page.rows()[second]).status_code == 200 and next_run() == page.ids[1:]


def test_links_that_lost_a_routine_before_can_be_closed_up(page):
    first, second, third = page.ids
    path = api_path(f"/schedules/{second}/close-links")

    def rows():
        db.session.expire_all()
        return {row["schedule_id"]: row for row in page.client.get(api_path("/routines")).json["routines"]}

    before = rows()
    assert [before[i]["graph"]["position"] for i in page.ids] == [1, 2, 3]
    assert not any("close_intent" in row["graph"] for row in before.values())
    stage_delete(page.row(0))
    db.session.commit()
    broken = rows()[second]
    assert broken["graph"]["reason"] == "member_removed" and broken["graph"]["position"] == 2
    good = {"expected_revision": broken["schedule_revision"], "intent": broken["graph"]["close_intent"],
            "confirmed": True}
    for body in (None, {}, {**good, "confirmed": False}, {**good, "extra": 1}, {**good, "expected_revision": "0" * 64},
                 {**good, "intent": broken["delete_intent"]}):
        reply = page.client.post(path, json=body)
        assert (reply.status_code, reply.json["error_code"]) == (409, "review_changed"), body
    assert page.client.delete(api_path(f"/schedules/{second}"), json=good).status_code == 409
    run = page.run()
    assert page.client.post(path, json=good).json["error_code"] == "linked_run_under_way"
    db.session.get(RoutineGraphRun, run.id).state = "blocked"
    db.session.commit()
    assert page.client.post(path, json=good).status_code == 200
    after = rows()
    assert links() == [[(second, []), (third, [second])]] and page.left() == [second, third]
    assert next_run() == [second, third]
    assert [(after[i]["graph"]["role"], after[i]["graph"]["reason"]) for i in (second, third)] == [
        ("anchor", None), ("linked", None)]
    assert "close_intent" not in after[second]["graph"]
    assert page.client.post(path, json=good).status_code == 409 and len(links()) == 1
    log, = ActivityLog.query.filter_by(activity_type=ActivityType.SCHEDULE_UPDATE)
    assert log.metadata_json == {"schedule_id": second}
