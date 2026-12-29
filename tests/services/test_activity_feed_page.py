"""A page of Activity against the whole timeline: the same entries in the same order, and no other run is opened."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import JSON, Text, cast, event, literal, type_coerce

from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.activity_feed import insert_feed_event
from raccoon.models.db import ActivityLog, JobExecution, Schedule, SpotifyGrantErasure, db
from raccoon.services.activity_feed import _entry, _event_rows, list_entries
from raccoon.services.owner.routines import _history_item
from raccoon.services.scheduler_service import SchedulerService, routine_history_facts
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
BOTH = pytest.mark.parametrize("app_fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])


@pytest.fixture
def owner(request, app_fixture):
    with request.getfixturevalue(app_fixture).app_context():
        yield make_workspace()


def run(owner, at, kind="schedule_run", *, by_hand=False, routine=None, **values):
    """A finished run. It enters the feed by itself, as in production."""
    routine = routine or Schedule.query.filter_by(workspace_id=owner.id).first()
    scheduled = kind in ("schedule_run", None)
    row = JobExecution(**{
        "workspace_id": owner.id, "kind": kind, "state": kind and "succeeded", "status": "success", "started_at": at,
        "completed_at": at + timedelta(minutes=1), "schedule_id": routine.id if scheduled and routine else None,
        "scheduled_for": at if kind == "schedule_run" and not by_hand else None,
        "payload": {"version": 1, "command": {"triggered_by": "manual" if by_hand else "scheduler",
                                              "definition": {"schedule_id": routine.id if routine else None}}},
        **values})
    db.session.add(row)
    db.session.flush()
    if row.journal is None:
        row.journal = {"result": {"execution_id": row.id, "triggered_by": "manual" if by_hand else "scheduler"}}
        db.session.flush()
    return row


def log(owner, at, kind, **metadata):
    db.session.add(ActivityLog(workspace_id=owner.id, activity_type=kind, description=f"Did a {kind}.", created_at=at,
                               metadata_json=metadata or None))
    db.session.flush()


def fill(owner):
    """Many kinds of entries, twice, and five of them each time at the very same moment."""
    routine = Schedule(workspace_id=owner.id, job_type="shuffle", target_playlist_id="p", target_playlist_name="Mix",
                       schedule_type="cron", schedule_value="0 12 * * *", created_at=NOW - timedelta(days=400))
    db.session.add(routine)
    db.session.flush()
    for step in range(2):
        at = NOW - timedelta(hours=step)
        run(owner, at)
        run(owner, at, by_hand=True)
        run(owner, at, None, status="skipped", payload=None, journal={}, result_json={
            "schedule_skip_code": "busy", "metadata": {"triggered_by": "scheduler"}})
        run(owner, at, "shuffle", by_hand=True)
        run(owner, at, "raid_now", by_hand=True, journal={"result": {"execution_id": 1, "triggered_by": "manual"}})
        at -= timedelta(minutes=1)
        run(owner, at, "snapshot_restore", state="rolled_back", status="failed_rolled_back",
            journal={"result": {"rollback_scope": "track_order_only"}})
        run(owner, at, "workshop_commit", payload={"command": {"cleanup": [{"kind": "append"}]}})
        told = run(owner, at, state="failed", status="failed", result_json={"schedule_skip_code": "unheard of"})
        log(owner, at, "schedule_run", execution_id=told.id)
        log(owner, at, "shuffle", triggered_by="manual")
        log(owner, at, "login")
        at -= timedelta(minutes=1)
        log(owner, at, "spotify_app_broken", reason="app_rejected")
        db.session.add(SpotifyGrantErasure(workspace_id=owner.id, generation=step + 1, observed_at=at))
        for number, state in enumerate(("open", "reviewed", "resolved")):
            source = {"workspace_id": owner.id, "source_kind": "routine_incident", "source_id": f"{step}-{number}",
                      "type": "routine_busy", "occurred_at": at}
            insert_feed_event(db.session.connection(), transition="opened", state=state,
                              execution_id=run(owner, at - timedelta(minutes=2, seconds=number)).id, **source)
            root = db.session.query(Event).filter_by(source_id=source["source_id"], workspace_id=owner.id).one()
            insert_feed_event(db.session.connection(), transition="repeat", root_id=root.id, **source)
    db.session.commit()


def whole(owner, *, show_spotify=True):
    """The whole timeline as one plain statement reads it, with no page and no filter."""
    rows = db.session.execute(_event_rows(owner.id, show_spotify).where(Event.root_id.is_(None)))
    return [_entry(row, show_spotify) for row in sorted(
        rows, key=lambda row: (row.WorkspaceFeedEvent.occurred_at, row.WorkspaceFeedEvent.id), reverse=True)]


def paged(owner, limit, *, show_spotify=True, **filters):
    entries, cursor = [], None
    while True:
        page = list_entries(db.session, owner.id, show_spotify=show_spotify, limit=limit, cursor=cursor, **filters)
        entries, cursor = entries + page["entries"], page["next_cursor"]
        assert len(page["entries"]) == limit or cursor is None
        if cursor is None:
            return entries


@BOTH
def test_pages_show_the_same_entries_in_the_same_order_as_the_whole_timeline(owner, app_fixture):
    fill(owner)
    fill(make_workspace("another"))
    everything = whole(owner)
    assert len(everything) == len({entry["id"] for entry in everything}) == 36
    assert len({entry["occurred_at"] for entry in everything}) == 12
    for limit in (5, 25, 36, 100):
        assert paged(owner, limit) == everything
    for name, kept in {
        "activity_type": lambda entry: entry["type"], "state": lambda entry: entry["state"],
        "origin": lambda entry: entry.get("triggered_by", "unknown"),
    }.items():
        for value in {kept(entry) for entry in everything} - {None}:
            chosen = [entry for entry in everything if kept(entry) == value]
            assert paged(owner, 4, **{name: value}) == chosen, (name, value)
    assert paged(owner, 2, activity_type="schedule_run", origin="manual") == [
        entry for entry in everything if entry["type"] == "schedule_run" and entry.get("triggered_by") == "manual"]
    # Without Spotify only the account's own entries are left, also through the pages.
    local = whole(owner, show_spotify=False)
    assert {entry["type"] for entry in local} == {"spotify_app_broken", "grant_withdrawal"}
    assert paged(owner, 1, show_spotify=False) == local


def damage(runs):
    """Store journals that the database cannot look into."""
    broken = literal("{", Text)
    if db.engine.dialect.name == "postgresql":  # It stores a NUL in a JSON text, and then refuses to look inside.
        broken = cast(literal(json.dumps({"result": "\0"}), Text), JSON)
    table = JobExecution.__table__
    db.session.execute(table.update().where(table.c.id.in_(runs)).values(journal=type_coerce(broken, Text)))
    db.session.commit()


@BOTH
def test_a_page_opens_no_run_but_its_own(owner, app_fixture):
    runs = [run(owner, NOW - timedelta(hours=hour)).id for hour in range(6)]
    db.session.commit()
    everything = whole(owner)
    damage(runs[3:])
    page = list_entries(db.session, owner.id, show_spotify=True, limit=2)
    assert page["entries"] == everything[:2] and page["next_cursor"]


@BOTH
def test_the_lists_of_runs_leave_every_journal_in_the_database(owner, app_fixture):
    routine = Schedule(workspace_id=owner.id, job_type="shuffle", target_playlist_id="p", target_playlist_name="Mix")
    db.session.add(routine)
    db.session.flush()
    for hour in range(3):
        run(owner, NOW - timedelta(hours=hour), routine=routine)
    db.session.commit()

    def lists():
        return (SchedulerService.get_execution_history(routine.id, owner.id),
                SchedulerService.get_latest_executions(owner.id),
                SchedulerService.get_latest_executions(owner.id, project=lambda row: _history_item(
                    owner.id, row, *routine_history_facts(row)).model_dump()))  # the agents' list

    history, latest, agents = expected = lists()
    assert len(history) == 3 and latest[routine.id] == history[0]
    assert agents[routine.id]["trigger"] == "scheduler"
    db.session.expire_all()
    sent = []
    event.listen(db.engine, "before_cursor_execute", lambda *args: sent.append(args[2]))
    assert lists() == expected
    assert sum("job_executions" in statement for statement in sent) == 3
    assert not [statement for statement in sent if "journal" in statement]
