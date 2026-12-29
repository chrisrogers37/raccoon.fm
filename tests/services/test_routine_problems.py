"""Which routines the Library names, and the held playlist that their history leads to."""

import pytest

from raccoon.models.db import Schedule, db
from raccoon.models.routine_graph import RoutineGraph
from raccoon.services.routine_problems import problem_routines
from raccoon.services.scheduler_service import SchedulerService
from tests.playlist_setup_fixtures import add_pair, add_routine
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.services.test_activity_deliveries import run_mail as run_days
from tests.services.test_routine_incidents import DAY, MON, accepted, finish, make_schedule, skip
from tests.workspaces import make_workspace

BY_HAND = ("by hand", "success")


@pytest.fixture
def schedule(db_app):
    with db_app.app_context():
        yield make_schedule(db.session)


def another(schedule):
    """A second routine of the same workspace, as old as the first."""
    routine = Schedule(workspace_id=schedule.workspace_id, job_type="shuffle", target_playlist_id="q",
                       schedule_type="cron", schedule_value="0 12 * * *", created_at=MON - DAY)
    db.session.add(routine)
    db.session.flush()
    routine.definition_changed_at = routine.created_at
    return routine


def named(schedule):
    db.session.commit()
    return problem_routines(db.session, schedule.workspace_id)


@pytest.mark.parametrize(("story", "problem"), [
    ([], False), (["success"], False),
    (["unchanged"], True), (["restored"], True), (["partial"], True), (["success", "unchanged", "unchanged"], True),
    # Why a run never started.
    (["misfire"], True), (["busy"], True), (["invalid_schedule"], True),
    # A good run ends it, also one by hand. A failure by hand was seen by the person who started it.
    (["unchanged", "success"], False), (["misfire", BY_HAND], False), (["unchanged", BY_HAND, "unchanged"], True),
    (["success", ("by hand", "unchanged")], False), (["unchanged", ("by hand", "unchanged")], True),
    # A closed Drip gate is the person's own choice, a broken connection has a page of its own, and a run that did not
    # start because of another routine leaves the news to that one.
    (["unchanged", "gate"], False), (["app_broken"], False), (["upstream_failed"], False),
    # These two say nothing about the run before them either.
    (["unchanged", "app_broken"], True), (["unchanged", "upstream_failed"], True), (["misfire", "app_broken"], True),
    (["success", "app_broken"], False),
])
def test_a_routine_is_named_while_its_newest_scheduled_run_went_wrong(schedule, story, problem):
    run_days(schedule, *story)
    assert named(schedule) == ([schedule.id] if problem else [])


@pytest.mark.parametrize("app_fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_both_databases_name_the_same_routines_and_the_same_held_playlist(request, app_fixture):
    with request.getfixturevalue(app_fixture).app_context():
        failed = make_schedule(db.session)
        missed, held, well = another(failed), another(failed), another(failed)
        run_days(failed, "success", "unchanged")
        run_days(missed, "unchanged", BY_HAND, "misfire")
        run_days(well, "unchanged", "success")
        hold(held, "q")
        assert named(failed) == [failed.id, missed.id, held.id] and links(held) == ["q", None]


def test_a_run_under_way_changes_nothing_yet(schedule):
    run_days(schedule, "unchanged")
    accepted(db.session, schedule, 1)
    assert named(schedule) == [schedule.id]


def test_a_routine_that_was_switched_off_or_changed_since_is_not_named(schedule):
    failed, = run_days(schedule, "unchanged")
    schedule.is_enabled = False
    assert named(schedule) == []
    schedule.is_enabled = True
    schedule.definition_changed_at = failed.started_at + DAY / 2
    assert named(schedule) == []
    run_days(schedule, "unchanged")
    assert named(schedule) == [schedule.id]


def test_a_time_with_a_run_and_a_later_skip_counts_as_the_run(schedule):
    run_days(schedule, "success")
    skip(db.session, schedule, 0, "fire_conflict", metadata={"triggered_by": "scheduler"})
    assert named(schedule) == []


def test_only_the_routines_of_this_workspace_are_named_each_once(schedule):
    second = another(schedule)
    foreign = make_schedule(db.session, "foreign")
    for routine in (second, schedule, foreign):
        run_days(routine, "misfire", "misfire")
    assert named(schedule) == [schedule.id, second.id]


def test_linked_routines_that_cannot_start_are_named_by_the_first(schedule):
    follower = another(schedule)
    db.session.add(RoutineGraph(workspace_id=schedule.workspace_id, request_key="k", digest="d", plan={"nodes": []},
                                anchor_id=schedule.id, accepted_at=MON - DAY))
    for routine in (schedule, follower):
        run_days(routine, "member_modified")
    assert named(schedule) == [schedule.id]


def hold(schedule, playlist):
    """A run that left changes on ``playlist`` unverified, and the next one, skipped because of it."""
    held = finish(db.session, accepted(db.session, schedule, 0), "unverified")
    held.targets = [playlist]
    skipped = skip(db.session, schedule, 1, "needs_attention", blocking_operation_id=held.id,
                   metadata={"triggered_by": "scheduler"})
    db.session.commit()
    return held, skipped


def release(held, playlist):
    held.journal = {**held.journal, "runtime": {"acknowledgements": {playlist: {"workspace_id": held.workspace_id}}}}
    db.session.commit()


def links(schedule):
    history = SchedulerService.get_execution_history(schedule.id, schedule.workspace_id)
    return [run.get("held_playlist_id") for run in history]


def test_a_held_playlist_is_linked_from_the_newest_run_until_somebody_decides(schedule):
    held, _ = hold(schedule, "p")
    assert links(schedule) == ["p", None] and named(schedule) == [schedule.id]
    skip(db.session, schedule, 2, "app_broken", metadata={"triggered_by": "scheduler"})
    assert named(schedule) == [schedule.id] and links(schedule) == [None, "p", None]
    release(held, "p")
    assert links(schedule) == [None, None, None] and named(schedule) == []


def test_the_link_names_the_held_archive_and_not_the_playlist_of_the_routine(db_app):
    with db_app.app_context():
        workspace = make_workspace("owner")
        add_pair(workspace)
        routine = add_routine(workspace, "rotate", params={"target_size": 100})
        routine.created_at = routine.definition_changed_at = MON - DAY
        hold(routine, "arc1")
        assert links(routine) == ["arc1", None]


def test_a_hold_on_another_playlist_is_not_linked(schedule):
    held, _ = hold(schedule, "p")
    held.targets = ["elsewhere"]
    db.session.commit()
    assert links(schedule) == [None, None]


def test_a_routine_whose_playlists_cannot_be_read_keeps_its_history_and_is_named(schedule):
    hold(schedule, "p")
    schedule.target_playlist_id = ""  # as after Spotify access has ended
    # Taking the playlist away is a change, which starts anew. Without it nothing says that the wait is over.
    assert links(schedule) == [None, None] and named(schedule) == []
    schedule.definition_changed_at = MON - DAY
    assert named(schedule) == [schedule.id]
