"""Activity JSON reads preserve owned stats, rich details, and bounded queries."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.orm import Session

from config import TestConfig
from raccoon import create_app
from raccoon.models.db import JobExecution, Schedule, Workspace, db
from raccoon.services.operations.retention import cleanup_page
from raccoon.services.scheduler_service import SchedulerService
from raccoon.services.starter_provenance import starter_incarnation
from raccoon.spotify.dispatch_guard import SpotifyDispatchBlocked
from tests.contracts.test_page_contracts import check_response
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import make_workspace, session_values, workspace_of


def test_activity_context_requires_authentication(client):
    response = client.get("/api/activity")
    assert response.status_code == 401
    assert response.json["success"] is False


@pytest.mark.parametrize("populated", [False, True])
def test_activity_context_preserves_stats_records_and_owned_read_limits(auth_client, populated):
    workspace_id = workspace_of("user123").id
    stats = {"total_shuffles": 42, "total_raids": 7}
    activities = [{"activity_type": "shuffle", "description": "Shuffled playlist", "metadata": {}}] if populated else []
    executions = [{"id": 1, "status": "success", "result_detail": {"version": 1}}] if populated else []
    with patch("raccoon.routes.require_auth", autospec=True, return_value=object()), patch(
        "raccoon.routes.contexts.DashboardService.get_quick_stats", autospec=True, return_value=stats
    ) as read_stats, patch(
        "raccoon.routes.contexts.ActivityLogService.get_recent", autospec=True, return_value=activities
    ) as read_activity, patch(
        "raccoon.routes.contexts.DashboardService.get_recent_executions", autospec=True, return_value=executions
    ) as read_executions:
        response = auth_client.get("/api/activity")
    assert response.status_code == 200
    assert response.json["stats"] == stats
    assert len(response.json["activities"]) == len(activities)
    assert len(response.json["executions"]) == len(executions)
    if populated:
        assert response.json["activities"][0]["description"] == "Shuffled playlist"
        assert response.json["executions"][0]["result_detail"] == {"version": 1}
    read_stats.assert_called_once_with(workspace_id)
    read_activity.assert_called_once_with(workspace_id, limit=100)
    read_executions.assert_called_once_with(workspace_id, limit=20)


def test_exact_run_survives_the_feed_limit_compaction_and_routine_deletion(auth_client, monkeypatch):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: pytest.fail("Activity must stay local"))
    workspace_id = workspace_of("user123").id
    other = make_workspace("other-owner")
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    schedule = Schedule(
        workspace_id=workspace_id, job_type="shuffle", target_playlist_id="target",
        target_playlist_name="Current playlist label", schedule_type="cron", schedule_value="0 7 * * *",
        created_at=start,
    )
    db.session.add(schedule)
    db.session.flush()
    schedule_id = schedule.id
    capture = {
        "policy_version": 1, "schedule_id": schedule_id, "schedule_created_at": start.isoformat(),
        "target_label": "Playlist at capture", "timezone": "America/New_York",
    }
    payload = {"version": 1, "command": {
        "triggered_by": "scheduler", "starter_attribution": capture,
        "private": "private-command-field",
    }}
    run = JobExecution(
        workspace_id=workspace_id, schedule_id=schedule_id, started_at=start, completed_at=start,
        scheduled_for=start, kind="schedule_run", state="succeeded", status="success", payload=payload,
        starter_incarnation=starter_incarnation(schedule_id, start), starter_outcome_version=1,
        starter_outcome="verified", starter_changed_positions=4,
        journal={"runtime": {"terminal_finalization": {"done": True, "state": "succeeded"}}, "result": {}},
    )
    foreign = JobExecution(workspace_id=other.id, status="success")
    db.session.add_all([run, foreign])
    db.session.flush()
    run_id, foreign_id = run.id, foreign.id
    db.session.add_all([
        JobExecution(workspace_id=workspace_id, schedule_id=schedule_id, started_at=start + timedelta(minutes=index),
                     status="success") for index in range(1, 26)
    ])
    db.session.commit()

    feed = check_response(auth_client.get("/api/activity"), "activity-context")
    assert len(feed["executions"]) == 20
    assert run_id not in {row["id"] for row in feed["executions"]}

    def exact(query):
        return check_response(auth_client.get(f"/api/activity?execution_id={query}"), "activity-run-context")

    unavailable = exact(2_147_483_647)
    assert unavailable["execution"] is None
    assert exact(foreign_id) == exact("2147483648") == exact("1&execution_id=2") == unavailable
    selected = exact(run_id)["execution"]
    assert selected["id"] == run_id
    assert selected["schedule_name"] == "Playlist at capture"
    assert selected["starter_timezone"] == "America/New_York"
    assert selected["triggered_by"] == "scheduler"
    assert selected["starter_outcome_version"] == 1
    assert selected["starter_outcome"] == "verified"
    assert selected["starter_changed_positions"] == 4
    assert "private-command-field" not in str(selected)

    db.session.rollback()
    assert cleanup_page(db.engine, now=start + timedelta(days=91))["compacted"] == 1
    db.session.expire_all()
    assert db.session.get(JobExecution, run_id).journal == {"result": {}}
    assert exact(run_id)["execution"] == selected
    SchedulerService.delete_schedule(schedule_id, workspace_id)
    assert exact(run_id)["execution"] == {**selected, "schedule_id": None}
    linked = check_response(auth_client.get(f"/api/activity/feed/run/{run_id}"), "activity-feed-detail")["entry"]["run"]
    proof_fields = ("id", "starter_outcome", "starter_changed_positions", "starter_timezone", "schedule_name")
    for key in (*proof_fields, "triggered_by"):
        assert linked[key] == selected[key]
    assert linked["schedule_id"] is None and "private-command-field" not in str(linked)

    assert auth_client.post("/api/account/disconnect", json={}).status_code == 200
    with patch("raccoon.routes.contexts.DashboardService.get_owned_execution") as lookup:
        assert exact(run_id) == unavailable
    lookup.assert_not_called()


@pytest.mark.parametrize("contended", [True, False])
def test_exact_run_requires_current_grant_under_workspace_lock(auth_client, contended):
    unavailable = auth_client.get("/api/activity?execution_id=2147483647").json
    workspace_id = workspace_of("user123").id
    with patch("raccoon.routes.contexts.lock_claim_control", autospec=True) as lock, patch(
        "raccoon.routes.contexts.require_current_grant", side_effect=SpotifyDispatchBlocked,
    ) as check, patch("raccoon.routes.contexts.DashboardService.get_owned_execution") as lookup:
        if contended:
            lock.return_value = None
        else:
            lock.return_value.blocks_spotify = False
        response = auth_client.get("/api/activity?execution_id=1")
    lock.assert_called_once_with(db.session, workspace_id, nowait=True)
    assert check.call_count == (0 if contended else 1)
    lookup.assert_not_called()
    assert response.status_code == 200
    assert response.json == unavailable


@pytest.mark.integration
def test_exact_run_is_unavailable_while_postgres_workspace_is_write_locked(postgres_repository, monkeypatch, tmp_path):
    engine = postgres_repository.engine
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS", {"execution_options": engine.get_execution_options()})
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: pytest.fail("Activity must stay local"))
    app = create_app("testing")
    with app.app_context():
        owner = make_workspace("activity-owner")
        workspace_id = owner.id
        run = JobExecution(workspace_id=workspace_id, status="success")
        db.session.add(run)
        db.session.flush()
        run_id, identity = run.id, session_values(owner)
        db.session.commit()
    try:
        with app.test_client() as client:
            with client.session_transaction() as session:
                session.update(identity)
            with Session(engine) as withdrawal, withdrawal.begin():
                withdrawal.scalar(db.select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
                unavailable = check_response(
                    client.get(f"/api/activity?execution_id={run_id}"), "activity-run-context",
                )
                assert unavailable["execution"] is None
            loaded = check_response(client.get(f"/api/activity?execution_id={run_id}"), "activity-run-context")
            assert loaded["execution"]["id"] == run_id
    finally:
        with app.app_context():
            db.engine.dispose()


@pytest.mark.parametrize(("origin", "version", "outcome", "positions", "projected"), [
    ("scheduler", None, None, None, None),
    ("scheduler", 2, "verified", 3, None),
    ("scheduler", 1, "verified", 0, None),
    ("scheduler", 1, "verified", 3, None),
    ("scheduler", 1, "unchanged", None, "unchanged"),
    ("scheduler", 1, "skipped", None, "skipped"),
    ("scheduler", 1, "failed", None, "failed"),
    ("scheduler", 1, "rolled_back", None, "rolled_back"),
    ("scheduler", 1, "uncertain", None, "uncertain"),
    ("manual", 1, "verified", 3, None),
])
def test_activity_uses_only_versioned_scheduled_outcomes(
    auth_client, origin, version, outcome, positions, projected,
):
    owner = workspace_of("user123")
    started = datetime(2026, 1, 1, tzinfo=timezone.utc)
    history_skip = projected == "skipped"
    run = JobExecution(
        workspace_id=owner.id, started_at=started,
        kind=None if history_skip else "schedule_run", status="skipped" if history_skip else "success",
        result_json={
            "metadata": {"triggered_by": "scheduler"}, "schedule_skip_code": "misfire",
        } if history_skip else {"metadata": {"triggered_by": "manual"}},
        payload={"command": {"triggered_by": origin, "starter_attribution": {
            "policy_version": 1, "schedule_id": 7, "schedule_created_at": started.isoformat(),
            "target_label": "Captured", "timezone": "Europe/London",
        }}},
        starter_incarnation=starter_incarnation(7, started), starter_outcome_version=version,
        starter_outcome=outcome, starter_changed_positions=positions,
    )
    db.session.add(run)
    db.session.commit()
    execution = check_response(
        auth_client.get(f"/api/activity?execution_id={run.id}"), "activity-run-context",
    )["execution"]
    assert execution["triggered_by"] == origin
    assert execution["schedule_name"] == "Captured"
    assert execution.get("starter_outcome") == projected
    if projected is None:
        assert "starter_changed_positions" not in execution
    if history_skip:
        assert execution["scheduled_skip"]["reason"] == "The scheduler missed the time window for this run."
