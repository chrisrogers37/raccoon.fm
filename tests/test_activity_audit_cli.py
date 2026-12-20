"""The operator report checks canonical sources and the export respects current grant visibility."""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from raccoon.models.activity_email import ActivityEmailDelivery as Delivery
from raccoon.models.activity_feed import WorkspaceFeedEvent as Event
from raccoon.models.db import ActivityLog, JobExecution, Workspace, db
from raccoon.services.activity_audit import activity_audit
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace


def report(runner, name, owner, *args):
    result = runner.invoke(args=[name, "--workspace", str(owner), *args])
    assert result.exit_code == 0, result.exception
    return [json.loads(line) for line in result.output.splitlines()]


def test_report_finds_missing_canonical_sources_before_replay_and_scopes_export(db_app):
    owner, other = make_workspace("audit-owner"), make_workspace("other-audit-owner")
    now = datetime.now(timezone.utc)
    missing = ActivityLog(workspace_id=owner.id, activity_type="shuffle", description="Verified shuffle")
    foreign = ActivityLog(workspace_id=other.id, activity_type="shuffle", description="Other workspace private shuffle")
    run = JobExecution(workspace_id=owner.id, kind="shuffle", state="succeeded", status="success", started_at=now)
    db.session.add_all([missing, foreign, run])
    db.session.commit()
    db.session.execute(delete(Event).where(Event.workspace_id == owner.id))
    db.session.commit()
    runner = db_app.test_cli_runner()
    first, = report(runner, "audit-activity", owner.id, "--page-size", "1")
    assert first["dry_run"] and first["sources"]["activity"]["missing_sample"] == [missing.id]
    assert first["sources"]["execution"]["missing_sample"] == [run.id]
    assert db.session.scalar(select(Event.id).where(Event.workspace_id == owner.id)) is None
    assert db.session.scalar(select(Event.id).where(Event.workspace_id == other.id)) is not None
    report(runner, "backfill-activity", owner.id, "--page-size", "1")
    second = activity_audit(db.session, owner.id, page_size=1)
    for kind in ("activity", "execution"):
        assert second["sources"][kind]["expected"] == second["sources"][kind]["represented"] == 1
        assert second["sources"][kind]["missing_sample"] == []
    assert second["pending_email_checks"] == 0 and second["deliveries"] == []
    exported = report(runner, "export-activity", owner.id)
    assert len(exported) == 3 and "Verified shuffle" in str(exported)
    assert "Other workspace" not in str(exported)
    owner.spotify_connection.status, owner.spotify_connection.broken_reason = "broken", "access_revoked"
    db.session.commit()
    assert [r["record"] for r in report(runner, "export-activity", owner.id)] == ["email_settings"]


@pytest.mark.parametrize("has_transport", [True, False])
def test_cancel_backlog_requires_paused_transport_or_workspace_consent(db_app, has_transport):
    from raccoon.services.activity_email import set_preference

    if has_transport:
        db_app.config["EMAIL_TRANSPORT"] = lambda message: pytest.fail("Maintenance dispatched mail")
    owner = make_workspace("enrolled")
    set_preference(db.session, owner.id, "shuffle", True, datetime.now(timezone.utc))
    db.session.commit()
    runner = db_app.test_cli_runner()
    result = runner.invoke(args=["pause-activity-email", "--workspace", str(owner.id), "--cancel-backlog"])
    if has_transport:
        assert result.exit_code == 1
        assert "Turn off this workspace's Activity email preferences" in result.output
    else:
        assert result.exit_code == 0


def test_audit_covers_retained_starter_skip_and_all_linked_summaries_after_routine_deletion(db_app):
    from raccoon.services.scheduler_service import SchedulerService
    from tests.services.test_routine_incidents import make_schedule

    routine = make_schedule(db.session)
    owner = routine.workspace_id
    run = JobExecution(workspace_id=owner, schedule_id=routine.id, status="skipped",
                       starter_incarnation="retained-incarnation", starter_outcome_version=1, starter_outcome="skipped")
    db.session.add(run)
    db.session.flush()
    run_id = run.id
    for _ in range(2):
        db.session.add(ActivityLog(workspace_id=owner, activity_type="schedule_run",
                                   metadata_json={"execution_id": run_id}, description="Scheduled run skipped"))
        db.session.flush()
    db.session.commit()
    SchedulerService.delete_schedule(routine.id, owner)

    sources = activity_audit(db.session, owner, page_size=1)["sources"]
    assert sources["activity"]["expected"] == sources["activity"]["represented"] == 2
    assert sources["execution"]["expected"] == sources["execution"]["represented"] == 1
    db.session.execute(delete(Event).where(Event.workspace_id == owner, Event.execution_id == run_id))
    db.session.flush()
    assert activity_audit(db.session, owner)["sources"]["execution"]["missing_sample"] == [run_id]


def test_pause_cancels_only_unsubmitted_work_and_preserves_unknown_for_inspection(db_app):
    owner, other = make_workspace("paused-sends"), make_workspace("keep-sends")
    now = datetime.now(timezone.utc)
    ids = {}
    for workspace, state in ((owner, "pending"), (owner, "unknown"), (other, "retryable")):
        activity = ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="Shuffled")
        db.session.add(activity)
        db.session.flush()
        event = db.session.scalar(select(Event).where(Event.activity_id == activity.id))
        event.email_pending = True
        row = Delivery(workspace_id=workspace.id, event_id=event.id, activity_type=event.type,
                       recipient_version=1, preference_version=1, delivery_key=f"activity-{event.id}",
                       request_hash="a" * 64, state=state, attempts=int(state != "pending"),
                       available_at=now, created_at=now)
        db.session.add(row)
        db.session.flush()
        ids[state] = row.id
    db.session.commit()
    runner = db_app.test_cli_runner()
    assert report(runner, "pause-activity-email", owner.id)[0]["pending_email_checks"] == 2
    assert report(runner, "pause-activity-email", owner.id, "--cancel-backlog") == [
        {"canceled": 1, "cleared_feed_markers": 2, "cleared_slot_markers": 0}]
    db.session.expire_all()
    assert [db.session.get(Delivery, ids[key]).state for key in ("pending", "unknown", "retryable")] == [
        "canceled", "unknown", "retryable"]
    inspected, = report(runner, "inspect-activity-delivery", owner.id, "--delivery", str(ids["unknown"]))
    assert inspected["state"] == "unknown" and inspected["attempts"] == 1 and inspected["key"].startswith("activity-")
    denied = runner.invoke(args=["inspect-activity-delivery", "--workspace", str(other.id),
                                 "--delivery", str(ids["unknown"])])
    assert denied.exit_code == 1 and inspected["key"] not in denied.output

    args = ["reconcile-activity-delivery", "--workspace", str(owner.id), "--delivery", str(ids["unknown"]),
            "--provider", "smtp", "--outcome", "accepted", "--receipt", "smtp-relay-52", "--submission-key"]
    assert runner.invoke(args=[*args, "wrong-submission"]).exit_code == 1
    fixed = runner.invoke(args=[*args, inspected["key"]])
    assert fixed.exit_code == 0 and json.loads(fixed.output) == {"state": "accepted", "attempts_dispatched": 0}
    assert runner.invoke(args=[*args, inspected["key"]]).exit_code == 1
    after, = report(runner, "inspect-activity-delivery", owner.id, "--delivery", str(ids["unknown"]))
    assert after["state"] == "accepted" and after["attempts"] == 1 and after["receipt"] == "smtp-relay-52"


def test_audit_finds_damaged_terminal_projection_with_intact_feed_roots(db_app):
    from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
    from tests.services.test_routine_incidents import accepted, drain, events, finish, make_schedule

    routine = make_schedule(db.session)
    absent = finish(db.session, accepted(db.session, routine, 0), "partial")
    mismatched = finish(db.session, accepted(db.session, routine, 1), "unverified")
    foreign = make_schedule(db.session, "private-audit-workspace")
    foreign_run = finish(db.session, accepted(db.session, foreign, 0), "partial")
    drain()
    before = activity_audit(db.session, routine.workspace_id, page_size=1)["scheduled"]
    assert (before["expected_slots"], before["expected_memberships"]) == (2, 2)
    assert not any(before[name] for name in ("missing_slots", "mismatched_slots", "missing_memberships"))

    # Keep every ordinary execution root while breaking independent derivatives.
    db.session.execute(delete(Slot).where(Slot.id.in_([absent.id, foreign_run.id])))
    db.session.get(Slot, mismatched.id).reason = "hidden_bad_reason"
    db.session.execute(delete(Event).where(Event.transition == "opened", Event.execution_id == absent.id))
    db.session.commit()
    runner = db_app.test_cli_runner()
    result, = report(runner, "audit-activity", routine.workspace_id, "--page-size", "1")
    assert result["sources"]["execution"]["represented"] == 2 and not result["sources"]["execution"]["missing"]
    scheduled = result["scheduled"]
    assert scheduled["missing_slots_sample"] == [absent.id]
    assert scheduled["mismatched_slots_sample"] == [mismatched.id]
    assert scheduled["missing_memberships_sample"] == [absent.id]
    assert "hidden_bad_reason" not in str(result) and "private-audit-workspace" not in str(result)
    assert db.session.get(Slot, absent.id) is None
    remaining = [e.execution_id for e in events(db.session, "opened") if e.workspace_id == routine.workspace_id]
    assert remaining == [mismatched.id]


@pytest.fixture(params=["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def audit_database(request):
    app = request.getfixturevalue(request.param)
    with app.app_context():
        yield app


def test_threshold_audit_checks_authoritative_neighbors_after_deleting_all_derived_slots(audit_database):
    from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
    from tests.services.test_routine_incidents import accepted, drain, finish, make_schedule, skip

    routine = make_schedule(db.session)
    skip(db.session, routine, 1, code="outstanding_operation_limit")  # The terminal busy miss follows capacity.
    a, b, repeat = [skip(db.session, routine, day) for day in (0, 1, 2)]
    skip(db.session, routine, 4)  # An unobserved day breaks the sequence.
    skip(db.session, routine, 5)
    finish(db.session, accepted(db.session, routine, 5), "success")  # A late admission supersedes this skip.
    skip(db.session, routine, 6)  # No second miss supported by either neighbor.
    finish(db.session, accepted(db.session, routine, 7), "unchanged", reason="reason_a")
    x = finish(db.session, accepted(db.session, routine, 8), "unchanged", reason="reason_b")
    y = finish(db.session, accepted(db.session, routine, 9), "unchanged", reason="reason_b")
    skip(db.session, routine, 10)
    skip(db.session, routine, 11)
    skip(db.session, routine, 11, code="needs_attention")  # A final hold supersedes the earlier busy skip.
    drain()
    before = activity_audit(db.session, routine.workspace_id, page_size=1)["scheduled"]
    assert before["expected_memberships"] == 5 and before["missing_memberships"] == 0

    db.session.execute(delete(Event).where(Event.source_kind == "routine_incident", Event.execution_id == repeat.id))
    db.session.commit()
    gap = activity_audit(db.session, routine.workspace_id, page_size=1)["scheduled"]
    assert gap["missing_memberships_sample"] == [repeat.id]
    db.session.execute(delete(Slot).where(Slot.workspace_id == routine.workspace_id))
    db.session.execute(delete(Event).where(Event.source_kind == "routine_incident"))
    db.session.commit()

    result = activity_audit(db.session, routine.workspace_id, page_size=2)
    assert result["sources"]["execution"]["missing"] == 0
    scheduled = result["scheduled"]
    assert scheduled["missing_slots"] == scheduled["expected_slots"] == 14
    assert scheduled["missing_memberships"] == scheduled["expected_memberships"] == 5
    assert scheduled["missing_memberships_sample"] == [a.id, b.id, repeat.id, x.id, y.id]
    assert Slot.query.count() == 0


def test_duplicate_opening_attempt_log_has_only_bounded_type_and_unknown_sample_is_owner_scoped(db_app, caplog):
    from raccoon.models.activity_feed import insert_feed_event

    owner = make_workspace()
    other = make_workspace("foreign-owner")
    now = datetime.now(timezone.utc)
    unknown = []
    with caplog.at_level("INFO", logger="raccoon.models.activity_feed"):
        for number in range(13):
            ws = other if number == 1 else owner
            kind = "connection_paused" if number != 1 else "private-malformed-input"
            fact = dict(workspace_id=ws.id, source_kind="connection", source_id=f"private-fact-{number}",
                        transition="opened", type=kind, state="open", occurred_at=now, local_only=True)
            assert insert_feed_event(db.session.connection(), **fact) == 1
            if number < 2:
                assert insert_feed_event(db.session.connection(), **fact) == 0
            event = db.session.scalar(select(Event).where(Event.source_id == fact["source_id"]))
            row = Delivery(workspace_id=ws.id, event_id=event.id, activity_type=kind, recipient_version=1,
                           preference_version=1, delivery_key=f"activity-{number}", request_hash="0" * 64,
                           state="unknown", attempts=1, created_at=now, available_at=now)
            db.session.add(row)
            db.session.flush()
            if ws.id == owner.id:
                unknown.append(row.id)
    db.session.commit()
    signals = [r.getMessage() for r in caplog.records if r.name == "raccoon.models.activity_feed"]
    assert signals == ["activity_duplicate_opening_attempt type=connection_paused",
                       "activity_duplicate_opening_attempt type=other"]
    result = activity_audit(db.session, owner.id)
    assert result["duplicate_openings"] == 0
    assert result["unknown_delivery_sample"] == unknown[:10]
    assert result["deliveries"][0]["count"] == 12
    assert activity_audit(db.session, other.id)["deliveries"][0]["type"] == "other"

    # A distinct persisted opening on that same root is a separate signal
    # from the two insert attempts that the unique constraint rejected.
    root = db.session.scalar(select(Event).where(Event.workspace_id == owner.id).order_by(Event.id).limit(1))
    assert insert_feed_event(db.session.connection(), workspace_id=owner.id, source_kind="connection",
                             source_id="conflicting-source", root_id=root.id, transition="opened",
                             type=root.type, occurred_at=now, local_only=True)
    db.session.commit()
    assert activity_audit(db.session, owner.id)["duplicate_openings"] == 1


def test_export_preserves_retained_step_details_and_withholds_hidden_parent_history(db_app):
    from tests.services.test_routine_incidents import accepted, drain, events, finish, make_schedule

    routine = make_schedule(db.session)
    run = finish(db.session, accepted(db.session, routine, 0), "partial")
    foreign = make_schedule(db.session, "foreign-export-target")
    finish(db.session, accepted(db.session, foreign, 0), "unverified")
    drain()
    opening = next(e for e in events(db.session, "opened") if e.workspace_id == routine.workspace_id)
    # Local transition evidence can outlive the owner's access to its parent.
    local = Event(workspace_id=routine.workspace_id, root_id=opening.root_id, source_kind="owner_review",
                  source_id=str(opening.id), transition="reviewed", type=opening.type,
                  occurred_at=opening.occurred_at, local_only=True)
    db.session.add(local)
    db.session.commit()
    runner = db_app.test_cli_runner()
    visible = report(runner, "export-activity", routine.workspace_id)
    entry, = [r["entry"] for r in visible if r["record"] == "activity"]
    assert entry["run"]["id"] == run.id and entry["run"]["result_detail"]["steps"]
    assert {row["entry_id"] for row in visible if row["record"] == "history"} == {opening.root_id}
    assert "journal" not in str(visible) and "foreign-export-target" not in str(visible)
    workspace = db.session.get(Workspace, routine.workspace_id)
    workspace.spotify_connection.status, workspace.spotify_connection.broken_reason = "broken", "access_revoked"
    db.session.commit()
    hidden = report(runner, "export-activity", routine.workspace_id)
    assert [row["record"] for row in hidden] == ["email_settings"]


def test_threshold_audit_marks_lost_historical_cadence_without_guessing_a_pair(db_app):
    from raccoon.models.routine_slot_fact import RoutineSlotFact as Slot
    from tests.services.test_routine_incidents import DAY, MON, drain, make_schedule, skip

    routine = make_schedule(db.session)
    first, second = [skip(db.session, routine, day) for day in (0, 1)]
    drain()
    routine.definition_changed_at = MON + 2 * DAY
    db.session.commit()
    retained = activity_audit(db.session, routine.workspace_id)["scheduled"]
    assert retained["expected_memberships"] == 2 and not retained["cadence_unavailable"]
    db.session.execute(delete(Slot).where(Slot.workspace_id == routine.workspace_id))
    db.session.commit()
    lost = activity_audit(db.session, routine.workspace_id)["scheduled"]
    assert lost["expected_memberships"] == 0 and lost["cadence_unavailable_sample"] == [first.id, second.id]
    assert lost["missing_slots"] == 2
