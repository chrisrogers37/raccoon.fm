"""Source-to-feed identity, owner privacy, stable links and historical import."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from sqlalchemy import delete, event, func, select
from sqlalchemy.orm import Session

from raccoon.models.activity_feed import OPERATION_TYPES, insert_feed_event
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import ActivityLog, JobExecution, Schedule, SpotifyGrantErasure, db
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.services.account_closure import _delete_feed_page
from raccoon.services.activity_feed import (
    FEED_TYPES,
    _event_rows,
    backfill_page,
    backfill_watermarks,
    list_entries,
    lookup_entry,
)
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace


@pytest.fixture
def owner(db_app):
    with db_app.app_context():
        yield make_workspace()


def activity(owner, kind="shuffle", **values):
    row = ActivityLog(workspace_id=owner.id, activity_type=kind,
                      description=values.pop("description", "Recorded owner action."), **values)
    db.session.add(row)
    db.session.flush()
    return row


def page(owner, **kwargs):
    return list_entries(db.session, owner.id, show_spotify=True, **kwargs)


def entry(owner, **kwargs):
    return lookup_entry(db.session, owner.id, show_spotify=True, **kwargs)


UNRECORDED = ["settings_change", "snapshot_create", "snapshot_delete", "upstream_source_add", "upstream_source_delete"]


def test_a_type_that_nothing_records_is_not_offered_and_a_saved_filter_still_answers(owner):
    activity(owner, "upstream_source_add", description="Added a source.")
    offered = {kind["value"] for kind in page(owner)["types"]}
    assert offered == set(FEED_TYPES) - set(UNRECORDED)
    assert {kind: len(page(owner, activity_type=kind)["entries"]) for kind in UNRECORDED} == {
        "settings_change": 0, "snapshot_create": 0, "snapshot_delete": 0, "upstream_source_add": 1,
        "upstream_source_delete": 0}
    kept, = page(owner)["entries"]
    assert (kept["title"], kept["description"]) == ("Upstream source add", "Added a source.")
    with pytest.raises(ValueError, match="Invalid activity type"):
        page(owner, activity_type="made_up")


def test_feed_paging_survives_identical_times_and_insert_between_pages(owner):
    moment = datetime.now(timezone.utc)
    for _ in range(3):
        activity(owner, created_at=moment)
    first = page(owner, limit=2)
    activity(owner, created_at=moment)
    second = page(owner, limit=2, cursor=first["next_cursor"])
    assert [row["id"] for row in first["entries"] + second["entries"]] == [3, 2, 1]
    assert second["next_cursor"] is None
    assert entry(owner, entry_id=1)["activity"]["id"] == 1
    assert [row["id"] for row in page(owner, activity_type="shuffle")["entries"]] == [4, 3, 2, 1]
    assert page(owner, state="resolved")["entries"] == []


def test_transaction_rollback_discards_event_with_source(owner):
    db.session.commit()
    activity(owner)
    db.session.rollback()
    assert page(owner)["entries"] == []


def test_explicit_run_identity_only_and_scoped_schedule(owner):
    foreign = make_workspace("other")
    private = Schedule(workspace_id=foreign.id, job_type="shuffle", target_playlist_id="private",
                       target_playlist_name="Foreign playlist")
    db.session.add(private)
    db.session.flush()
    run = JobExecution(workspace_id=owner.id, schedule_id=private.id, kind="schedule_run",
                       status="failed", error_message="raw provider detail")
    db.session.add(run)
    db.session.flush()
    activity(owner, "schedule_run", metadata_json={"execution_id": run.id})
    unproven = activity(owner, "schedule_run", metadata_json={"schedule_id": private.id})
    activity(foreign, "schedule_run", metadata_json={"execution_id": run.id})
    rows = page(owner)["entries"]
    assert len(rows) == 2
    assert any(row["activity"] and row["activity"]["id"] == unproven.id for row in rows)
    visible = entry(owner, run_id=run.id)
    assert visible["run"]["schedule_name"] is None
    assert visible["run"]["schedule_id"] is None
    assert visible["run"]["error_message"] is None
    assert entry(foreign, run_id=run.id) is None
    assert entry(foreign, entry_id=visible["id"]) is None


def test_closed_grant_lists_only_authored_local_repair_and_withdrawal(owner):
    activity(owner, playlist_name="Sensitive")
    repair = activity(owner, "spotify_app_broken", description="Private raw error", playlist_name="Sensitive",
                      metadata_json={"reason": "app_rejected", "provider_payload": "Private token"})
    db.session.add(SpotifyGrantErasure(workspace_id=owner.id, generation=2, observed_at=datetime.now(timezone.utc)))
    db.session.flush()
    rows = list_entries(db.session, owner.id, show_spotify=False)["entries"]
    assert {row["type"] for row in rows} == {"spotify_app_broken", "grant_withdrawal"}
    assert "Sensitive" not in str(rows) and "Private" not in str(rows)
    assert all(row["activity"] is None and row["run"] is None for row in rows)
    assert any(row["href"] == "/setup/3" for row in rows)
    db.session.delete(repair)
    db.session.flush()
    assert [row["type"] for row in list_entries(db.session, owner.id, show_spotify=False)["entries"]] == [
        "grant_withdrawal",
    ]
    owner.user.is_active = False
    db.session.flush()
    assert not page(owner)["entries"]
    assert entry(owner, entry_id=rows[0]["id"]) is None


def test_backfill_is_bounded_idempotent_and_prospective(owner):
    for _ in range(3):
        activity(owner)
    db.session.execute(delete(Event))
    bounds = backfill_watermarks(db.session, owner.id)
    live = activity(owner)
    after = 0
    imported = []
    while after is not None:
        result = backfill_page(db.session, owner.id, "activity", after=after, watermark=bounds["activity"], limit=2)
        after = result["next_after"]
        imported.append((result["examined"], result["inserted"]))
    assert imported == [(2, 2), (1, 1)]
    assert backfill_page(db.session, owner.id, "activity", watermark=bounds["activity"])["inserted"] == 0
    assert db.session.scalars(select(Event.activity_id).where(Event.historical.is_(False))).all() == [live.id]
    assert len(page(owner)["entries"]) == 4


def test_review_status_and_history_share_a_root_across_replays(owner):
    moment = datetime.now(timezone.utc)
    root = Event(workspace_id=owner.id, source_kind="incident", source_id="episode-1", transition="opened",
                 type="routine_partial", occurred_at=moment, state="reviewed")
    db.session.add(root)
    db.session.flush()
    values = dict(workspace_id=owner.id, source_kind="review", source_id=str(root.id), transition="reviewed",
                  type="routine_partial", occurred_at=moment, root_id=root.id)
    assert insert_feed_event(db.session.connection(), **values) == 1
    assert insert_feed_event(db.session.connection(), **values) == 0
    assert len(page(owner, state="reviewed", activity_type="routine_partial")["entries"]) == 1
    assert entry(owner, entry_id=root.id)["history"] == [
        {"occurred_at": moment.isoformat(), "description": "Marked reviewed."},
    ]
    assert list_entries(db.session, owner.id, show_spotify=False)["entries"] == []


def test_source_deletion_does_not_reassign_old_link(owner):
    source = activity(owner)
    old_id = page(owner)["entries"][0]["id"]
    db.session.delete(source)
    db.session.flush()
    activity(owner)
    assert entry(owner, entry_id=old_id) is None


@pytest.mark.parametrize("params", [{"state": "wrong"}, {"activity_type": "operator"}, {"limit": 101},
                                     {"cursor": "2026-12-10T03:00:00|2"}, {"cursor": "xyz"},
                                     {"cursor": "2026-12-10T03:00:00+00:00|999999999999999999"}])
def test_invalid_feed_requests(owner, params):
    with pytest.raises(ValueError):
        page(owner, **params)


def test_database_visibility_is_checked_again_when_the_route_read_an_active_grant(owner):
    activity(owner)
    activity(owner, "spotify_app_broken", metadata_json={"reason": "access_revoked"})
    visible = page(owner)["entries"]
    source = next(row["id"] for row in visible if row["type"] == "shuffle")
    owner.spotify_connection.status = "broken"
    owner.spotify_connection.broken_reason = "access_revoked"
    db.session.flush()
    assert entry(owner, entry_id=source) is None
    assert [row["type"] for row in page(owner)["entries"]] == ["spotify_app_broken"]
    owner.spotify_connection.status = "ok"
    owner.spotify_connection.broken_reason = None
    control = WorkspaceControl(workspace_id=owner.id, state="withdrawn", generation=2,
                               changed_at=datetime.now(timezone.utc))
    db.session.add(control)
    db.session.flush()
    assert entry(owner, entry_id=source) is None
    control.state = "paused"
    db.session.flush()
    assert entry(owner, entry_id=source)["type"] == "shuffle"


def test_manual_operations_use_the_owner_facing_name_in_shared_presentation(owner):
    activity(owner, "schedule_run", description="Manual raid_and_drip: Alice mix",
             metadata_json={"triggered_by": "manual"})
    value = page(owner)["entries"][0]
    assert value["description"] == value["activity"]["description"] == "Manual Collect then add to playlist: Alice mix"


@pytest.mark.integration
def test_concurrent_postgres_backfills_record_one_historical_identity(postgres_repository):
    engine = postgres_repository.engine
    with Session(engine) as storage, storage.begin():
        workspace = make_workspace(session=storage)
        owner_id = workspace.id
        # A legacy writer predating projection.
        storage.execute(ActivityLog.__table__.insert().values(workspace_id=owner_id, activity_type="shuffle",
                                                              description="Saved shuffle"))

    start = Barrier(2)

    def import_page():
        with Session(engine) as storage, storage.begin():
            upper = backfill_watermarks(storage, owner_id)["activity"]
            locks = []

            def record_lock(_connection, _cursor, sql, _params, _context, _many):
                if "FOR KEY SHARE" in sql or "FOR SHARE" in sql:
                    locks.append(sql)

            event.listen(storage.connection(), "before_cursor_execute", record_lock)
            start.wait(timeout=10)
            result = backfill_page(storage, owner_id, "activity", watermark=upper)
            assert "workspaces" in locks[0] and "FOR KEY SHARE" in locks[0]
            assert "activity_log" in locks[1] and "FOR SHARE" in locks[1]
            return result["inserted"]

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(import_page), workers.submit(import_page)
        assert sorted((first.result(timeout=20), second.result(timeout=20))) == [0, 1]
    with Session(engine) as storage:
        assert storage.scalar(select(Event.historical)) is True
        assert len(list_entries(storage, owner_id, show_spotify=True)["entries"]) == 1


@pytest.mark.parametrize("source_order", [("activity", "execution"), ("execution", "activity")])
def test_verified_run_summary_survives_both_import_orders_and_later_rollback(owner, source_order):
    run = JobExecution(workspace_id=owner.id, kind="schedule_run", status="failed_rolled_back")
    db.session.add(run)
    db.session.flush()
    log = activity(owner, "schedule_run", metadata_json={"execution_id": run.id, "triggered_by": "manual"})
    assert page(owner)["entries"][0]["run"]["triggered_by"] == "manual"
    log.activity_type = "schedule_run_rolled_back"
    db.session.flush()
    assert len(page(owner, activity_type="schedule_run_rolled_back")["entries"]) == 1
    db.session.execute(delete(Event))
    marks = backfill_watermarks(db.session, owner.id)
    for source in source_order:
        backfill_page(db.session, owner.id, source, watermark=marks[source])
    visible = page(owner)["entries"]
    assert len(visible) == 1
    assert visible[0]["type"] == "schedule_run_rolled_back"
    assert visible[0]["run"]["triggered_by"] == "manual"
    assert "were restored" not in visible[0]["description"]
    db.session.delete(log)
    db.session.flush()
    assert entry(owner, run_id=run.id)["id"] == visible[0]["id"]


def test_known_nonroutine_commands_report_safe_status_and_match_only_proven_effects(owner):
    from raccoon.services.operations.commands.registry import COMMAND_SCHEMAS

    assert set(OPERATION_TYPES) == set(COMMAND_SCHEMAS)
    assert set(OPERATION_TYPES.values()) <= set(FEED_TYPES)
    runs = [JobExecution(workspace_id=owner.id, kind=kind, status="success", state="succeeded",
                         journal={"private": "raw provider response"})
            for kind in ("undo", "visibility", "pending_dismiss")]
    db.session.add_all(runs)
    db.session.flush()
    activity(owner, "raid_dismiss", metadata_json={"operation_id": runs[2].id}, description="Dismissed one track.")
    unrelated = activity(owner, "playlist_setup_create", metadata_json={"operation_id": runs[2].id})
    rows = page(owner)["entries"]
    assert len(rows) == 4
    assert {row["type"] for row in rows} == {"undo", "playlist_visibility", "raid_dismiss", "playlist_setup_create"}
    assert all(row["run"] is None for row in rows)
    assert all(entry(owner, run_id=r.id)["operation_id"] == r.id for r in runs)
    assert entry(owner, run_id=runs[0].id)["description"] == "Completed."
    assert "raw provider" not in str(rows)
    assert entry(owner, run_id=runs[2].id)["activity"]["description"] == "Dismissed one track."
    assert any(row["activity"] and row["activity"]["id"] == unrelated.id for row in rows)


def test_incident_history_selects_only_authored_timestamps_and_labels(owner):
    values = dict(workspace_id=owner.id, type="routine_partial", occurred_at=datetime.now(timezone.utc))
    root = Event(**values, source_kind="incident", source_id="1", transition="opened", state="open")
    db.session.add(root)
    db.session.flush()
    for transition in ("untrusted text", "held"):
        db.session.add(Event(**values, source_kind="fire", source_id="10", transition=transition, root_id=root.id))
    db.session.flush()
    statements = []

    def collect(conn, cursor, sql, params, context, executemany):
        statements.append(sql)

    event.listen(db.engine, "before_cursor_execute", collect)
    try:
        result = entry(owner, entry_id=root.id)
    finally:
        event.remove(db.engine, "before_cursor_execute", collect)
    assert [row["description"] for row in result["history"]] == [
        "A scheduled run was skipped because its playlist still needs review.",
    ]
    fields = statements[-1].split("FROM", 1)[0]
    assert "occurred_at" in fields and "transition" in fields
    assert "metadata_json" not in fields and "result_json" not in fields


@pytest.mark.integration
def test_postgres_grant_pages_remove_children_before_root_and_preserve_standalone_repair(postgres_repository):
    with Session(postgres_repository.engine) as storage, storage.begin():
        owner = make_workspace(session=storage)
        values = dict(workspace_id=owner.id, type="routine_partial", occurred_at=datetime.now(timezone.utc))
        private = Event(**values, source_kind="incident", source_id="p", transition="opened")
        local = Event(**values, source_kind="incident", source_id="l", transition="opened", local_only=True)
        storage.add_all((private, local))
        storage.flush()
        for i in range(5):
            storage.add(Event(**values, source_kind="review", source_id=str(i), transition="reviewed",
                              root_id=private.id, local_only=i % 2 == 0))
        storage.flush()
        for before in range(7, 1, -1):
            assert storage.scalar(select(func.count()).select_from(Event)) == before
            assert _delete_feed_page(storage, Event.__table__, owner.id, 1) == 1
        assert storage.scalars(select(Event.id)).all() == [local.id]


@pytest.mark.parametrize("kind", ["shuffle", "workshop_commit"])
@pytest.mark.parametrize("order", [("activity", "execution"), ("execution", "activity")])
def test_historical_operation_receipt_coalesces_summary_and_preserves_older_bookmark(owner, kind, order):
    log = activity(owner, kind, description="Updated mix.")
    receipt = log.to_dict()
    steps = {"direct.activity.v1": receipt} if kind == "shuffle" else {"workshop.activity.v1": {"value": receipt}}
    run = JobExecution(workspace_id=owner.id, kind=kind, state="succeeded", status="success",
                       journal={"runtime": {"local_steps": steps}})
    db.session.add(run)
    db.session.flush()
    db.session.execute(delete(Event))
    bounds = backfill_watermarks(db.session, owner.id)
    old_bookmark = None
    for source in order:
        backfill_page(db.session, owner.id, source, watermark=bounds[source])
        if source == "activity" and order[0] == "activity":
            old_bookmark = page(owner)["entries"][0]["id"]
    rows = page(owner)["entries"]
    assert len(rows) == 1
    assert rows[0]["operation_id"] == run.id
    assert rows[0]["activity"]["description"] == "Updated mix."
    if old_bookmark is not None:
        assert entry(owner, entry_id=old_bookmark)["operation_id"] == run.id


@pytest.mark.parametrize("kind", ["shuffle", "workshop_commit"])
@pytest.mark.parametrize("order", [(), ("activity", "execution"), ("execution", "activity")])
def test_verified_shuffle_keeps_one_receipt_when_using_workshop_moves(owner, kind, order):
    payload = {"intent": {"action": "playlist.shuffle"}} if kind == "shuffle" else {"intent": {}}
    run = JobExecution(workspace_id=owner.id, kind="workshop_commit", payload=payload,
                       state="succeeded", status="success")
    db.session.add(run)
    db.session.flush()
    log = activity(owner, kind, metadata_json={"operation_id": run.id})
    if order:
        db.session.execute(delete(Event))
        bounds = backfill_watermarks(db.session, owner.id)
        for source in order:
            backfill_page(db.session, owner.id, source, watermark=bounds[source])
    item, = page(owner)["entries"]
    assert item["type"] == kind and item["operation_id"] == run.id and item["activity"]["id"] == log.id


def test_workshop_backfill_reads_action_without_materializing_commands(owner):
    from sqlalchemy import inspect

    runs = [JobExecution(workspace_id=owner.id, kind="workshop_commit", payload={"intent": {"action": action}},
                         state="succeeded", status="success") for action in ("playlist.shuffle", "workshop.commit")]
    db.session.add_all(runs)
    db.session.flush()
    db.session.execute(delete(Event))
    watermark = backfill_watermarks(db.session, owner.id)["execution"]
    for run in runs:
        db.session.expire(run)
    assert backfill_page(db.session, owner.id, "execution", watermark=watermark)["inserted"] == 2
    assert all("payload" in inspect(run).unloaded for run in runs)
    assert sorted(db.session.scalars(select(Event.type)).all()) == ["shuffle", "workshop_commit"]


def test_local_feed_query_uses_partial_timeline_index(owner):
    now = datetime.now(timezone.utc)
    values = dict(workspace_id=owner.id, type="routine_partial", occurred_at=now, source_kind="incident",
                  transition="opened")
    db.session.execute(Event.__table__.insert(), [
        {**values, "source_id": str(i), "local_only": i % 100 == 0} for i in range(2000)
    ])
    query = _event_rows(owner.id, False).where(Event.root_id.is_(None)).order_by(
        Event.occurred_at.desc(), Event.id.desc(),
    ).limit(26)
    connection = db.session.connection()
    connection.exec_driver_sql("ANALYZE workspace_feed_events")
    sql = str(query.compile(connection, compile_kwargs={"literal_binds": True}))
    plans = [row[3] for row in connection.exec_driver_sql("EXPLAIN QUERY PLAN " + sql)]
    assert any("ix_feed_local_timeline" in plan for plan in plans), plans


def test_explicit_restoration_summary_has_one_feed_identity_on_replay(owner):
    operation = JobExecution(workspace_id=owner.id, kind="operation_restore", status="success", state="succeeded")
    db.session.add(operation)
    db.session.flush()
    summary = activity(owner, "operation_restore", metadata_json={"operation_id": operation.id})
    for order in [(), ("activity", "execution"), ("execution", "activity")]:
        if order:
            db.session.execute(delete(Event))
        bounds = backfill_watermarks(db.session, owner.id)
        for source in order:
            backfill_page(db.session, owner.id, source, watermark=bounds[source])
        rows = page(owner)["entries"]
        assert [(row["type"], row["operation_id"]) for row in rows] == [("operation_restore", operation.id)]
        association = select(Event.summary_activity_id).where(Event.execution_id == operation.id)
        assert db.session.scalar(association) == summary.id


def test_origin_filter_uses_authoritative_optional_facts_before_pagination(owner):
    logged = activity(owner, metadata_json={"triggered_by": "manual"})
    missing = activity(owner, metadata_json={"unrelated": "manual"})
    direct = JobExecution(workspace_id=owner.id, kind="raid_now", state="succeeded", status="success")
    scheduled = JobExecution(workspace_id=owner.id, kind="schedule_run", status="success",
                             scheduled_for=datetime.now(timezone.utc),
                             result_json={"metadata": {"triggered_by": "manual"}})
    db.session.add_all([direct, scheduled])
    db.session.flush()
    direct.journal = {"result": {"execution_id": direct.id, "triggered_by": "manual"}}
    first = page(owner, origin="manual", limit=1)
    second = page(owner, origin="manual", limit=1, cursor=first["next_cursor"])
    assert second["next_cursor"] is None
    assert first["entries"][0]["operation_id"] == direct.id
    assert second["entries"][0]["activity"]["id"] == logged.id
    assert all(row["triggered_by"] == "manual" for row in first["entries"] + second["entries"])
    assert [row["activity"]["id"] for row in page(owner, origin="unknown")["entries"]] == [missing.id]
    assert [row["run"]["id"] for row in page(owner, origin="scheduler")["entries"]] == [scheduled.id]
    assert len(page(owner)["entries"]) == 4
    assert not list_entries(db.session, owner.id, show_spotify=False, origin="manual")["entries"]


@pytest.mark.parametrize("state", ["queued", "running"])
def test_captured_manual_routine_origin_is_visible_before_completion(owner, state):
    schedule = Schedule(workspace_id=owner.id, job_type="shuffle", target_playlist_id="daily",
                        schedule_type="interval", schedule_value="1h")
    db.session.add(schedule)
    db.session.flush()
    run = JobExecution(workspace_id=owner.id, schedule_id=schedule.id, kind="schedule_run", state=state,
                       status=state, payload={"version": 1, "command": {
                           "definition": {"schedule_id": schedule.id}, "triggered_by": "manual",
                       }})
    db.session.add(run)
    db.session.flush()
    assert [row["run"]["id"] for row in page(owner, origin="manual")["entries"]] == [run.id]
    assert page(owner, origin="unknown")["entries"] == []
    assert entry(owner, run_id=run.id)["run"]["triggered_by"] == "manual"


@pytest.mark.parametrize("receipt", [
    {"execution_id": 999, "triggered_by": "manual"},
    {"execution_id": "malformed", "triggered_by": "manual"},
    {"execution_id": 1, "triggered_by": "scheduler"},
    {},
])
def test_unproven_operation_origin_is_unknown(owner, receipt):
    run = JobExecution(workspace_id=owner.id, kind="raid_now", status="success",
                       payload={"version": 1, "command": {"triggered_by": "manual"}},
                       journal={"result": receipt})
    db.session.add(run)
    db.session.flush()
    visible = page(owner, origin="unknown")["entries"]
    assert [row["operation_id"] for row in visible] == [run.id]
    assert visible[0]["operation_available"] is False
    assert "triggered_by" not in visible[0]
    assert page(owner, origin="manual")["entries"] == []


@pytest.mark.integration
def test_postgres_origin_filter_uses_the_result_for_this_operation(postgres_repository):
    with Session(postgres_repository.engine) as storage, storage.begin():
        owner = make_workspace(session=storage)
        operations = [JobExecution(workspace_id=owner.id, kind="raid_now", status="success") for _ in range(3)]
        storage.add_all(operations)
        storage.flush()
        valid, malformed, foreign = operations
        for operation, execution_id in ((valid, valid.id), (malformed, "invalid"), (foreign, valid.id)):
            operation.journal = {"result": {"execution_id": execution_id, "triggered_by": "manual"}}
        storage.flush()
        for origin, expected in (("manual", {valid.id}), ("unknown", {malformed.id, foreign.id})):
            rows = list_entries(storage, owner.id, show_spotify=True, origin=origin)["entries"]
            assert {row["operation_id"] for row in rows} == expected
