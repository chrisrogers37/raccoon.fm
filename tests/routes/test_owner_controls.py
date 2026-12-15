"""Current workspace controls under the same lifecycle and queue fences as the browser."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from shuffify.enums import BrokenReason, ConnectionStatus
from shuffify.models.db import JobExecution, Schedule, Workspace, db
from shuffify.services import agent_read, agent_writes, schedule_notifications
from shuffify.services.operations.repository import OperationRepository
from shuffify.services.workspace_control import read_control
from tests.playlist_setup_fixtures import add_routine
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import ORIGIN
from tests.routes.test_mcp_read_tools import call, rpc
from tests.routes.test_owner_settings import MAIL, connect, device, device_call, reviewed
from tests.routes.test_spotify_app import postgres_app as postgres_app
from tests.services.operations.test_repository import postgres_repository as postgres_repository

GET = "get_account_status"
PAUSE = "preview_workspace_pause"


@pytest.fixture(autouse=True)
def notifications(monkeypatch):
    pokes = []
    monkeypatch.setattr(schedule_notifications, "poke", pokes.append)
    return pokes


def review(app, token, paused):
    current = call(app, token, GET)["data"]
    return reviewed(app, token, PAUSE, {"paused": paused, "expected_revision": current["revision"]})


def enqueue(repository, workspace, target):
    return repository.enqueue(kind="shuffle", workspace_id=workspace, targets=[target], payload={}).id


def test_account_is_private_current_grant_only_and_closed_to_identity_changes(db_app):
    owner, _, token = connect(db_app)
    cli = device(db_app, owner)
    grant, reader = create(owner, label="Private Label")
    readonly = call(db_app, reader, GET)["data"]
    assert readonly["connection"]["grant_ref"] == grant["ref"]
    assert not readonly["connection"]["write_enabled"] and not readonly["can_pause"]
    assert PAUSE not in {entry["name"] for entry in rpc(db_app, reader, "tools/list").json["result"]["tools"]}
    selected = call(db_app, token, GET)["data"]
    own = device_call(db_app, cli, "/account/get", {})["data"]
    assert own["workspace_ref"] == selected["workspace_ref"] == readonly["workspace_ref"]
    assert own["revision"] == selected["revision"]
    assert own["connection"]["management_url"] == ORIGIN + "/settings#cli-sessions"
    assert selected["connection"]["management_url"] == ORIGIN + "/settings/agent-connections"
    assert own["connection"]["audience"] == "cli" and selected["connection"]["audience"] == "mcp"
    assert own["connection"]["grant_ref"] == cli["grant_ref"] and cli["grant_ref"] not in json.dumps(selected)
    assert selected["connected"] and selected["can_pause"] and not selected["can_resume"]
    assert selected["account_state"] == "active" and selected["workspace_state"] == "active"
    for secret in (MAIL, "Private Label", "google-", "user_id", "spotify_id", "refresh_token", "client_id"):
        assert secret not in json.dumps([selected, own, readonly])
    for args in ({}, {"paused": 0}, {"paused": None}, {"paused": "false"}, {"paused": True, "workspace_id": 1},
                 {"paused": True, "disconnect": True}, {"paused": False, "write_enabled": True}):
        result = call(db_app, token, PAUSE, {"expected_revision": selected["revision"], **args})
        assert result["error"]["code"] == "invalid_input"
    noop = call(db_app, token, PAUSE, {"expected_revision": selected["revision"], "paused": False})
    assert noop["data"]["status"] == "no_changes" and "preview_ref" not in noop["data"]


@pytest.mark.parametrize("fixture", ["db_app", pytest.param("postgres_app", marks=pytest.mark.integration)])
def test_pause_cancels_only_reviewed_workspace_queue_then_resume_keeps_disabled_timers(
    request, fixture, notifications,
):
    app = request.getfixturevalue(fixture)
    owner, workspace, token = connect(app)
    cli = device(app, owner)
    _, other, _ = sign_in(app, "other")
    with app.app_context():
        local = db.session.get(Workspace, workspace)
        add_routine(local, "shuffle")
        add_routine(local, "shuffle", enabled=False, target="disabled")
        repository = OperationRepository()
        queued = enqueue(repository, workspace, "queued")
        running = enqueue(repository, workspace, "running")
        assert repository.claim(operation_id=running)
        foreign = enqueue(repository, other, "foreign")
    notifications.clear()
    current = call(app, token, GET)["data"]
    assert current["enabled_routines"] == current["queued_count"] == current["running_count"] == 1
    preview = call(app, token, PAUSE, {"paused": True, "expected_revision": current["revision"]})["data"]
    assert preview["cancel_queued_count"] == preview["running_can_finish_count"] == 1
    assert not preview["changes_routine_definitions"] and not preview["changes_connections"]
    assert repository.get(queued).state == "queued" and not notifications
    change = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = call(app, token, "apply_preview", change)["data"]
    assert receipt["status"] == "applied" and receipt["paused"] and receipt["revision"] != current["revision"]
    assert call(app, token, "apply_preview", change)["data"] == receipt
    assert repository.get(queued).journal["result"]["error_code"] == "workspace_paused"
    assert repository.get(running).state == "running" and repository.get(foreign).state == "queued"
    assert notifications == [app]
    paused = device_call(app, cli, "/account/get", {})["data"]
    assert paused["revision"] == receipt["revision"] and paused["can_resume"] and not paused["can_pause"]
    assert paused["setup_step"] == "paused" and paused["connected"]
    preview = device_call(app, cli, "/workspace/pause/preview", {
        "paused": False, "expected_revision": paused["revision"],
    })["data"]
    assert preview["action"] == "workspace.resume" and not preview["restarts_cancelled_work"]
    approved = {"preview_ref": preview["preview_ref"], "confirmed": True}
    resumed = device_call(app, cli, "/previews/apply", approved)["data"]
    assert resumed["status"] == "applied" and resumed["paused"] is False
    assert device_call(app, cli, "/previews/apply", approved)["data"] == resumed
    assert call(app, token, GET)["data"]["setup_step"] == "ready"
    assert repository.get(queued).state == "failed" and repository.get(running).state == "running"
    assert notifications == [app, app]
    with app.app_context():
        assert read_control(db.session, workspace).cancel_queued_before is not None
        assert [s.is_enabled for s in Schedule.query.order_by(Schedule.id)] == [True, False]


def test_pause_refuses_new_queued_work_same_count_replacement_and_a_new_browser_decision(db_app):
    owner, workspace, token = connect(db_app)
    change = review(db_app, token, True)
    repository = OperationRepository()
    first = enqueue(repository, workspace, "one")
    assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"
    change = review(db_app, token, True)
    assert repository.claim(operation_id=first)
    second = enqueue(repository, workspace, "two")
    assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"
    assert repository.get(second).state == "queued"
    change = review(db_app, token, True)
    assert owner.post("/api/account/pause", json={"paused": True}).status_code == 200
    assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"


@pytest.mark.parametrize("lost", ["broken", "generation", "withdrawn", "routine"])
def test_resume_requires_same_eligible_connection_and_unchanged_enabled_routines(db_app, lost):
    owner, workspace, token = connect(db_app)
    row = db.session.get(Workspace, workspace)
    schedule = add_routine(row, "shuffle")
    assert owner.post("/api/account/pause", json={"paused": True}).status_code == 200
    change = review(db_app, token, False)
    if lost == "withdrawn":
        assert owner.post("/api/account/disconnect", json={}).status_code == 200
    else:
        if lost == "broken":
            row.spotify_connection.status = ConnectionStatus.BROKEN
            row.spotify_connection.broken_reason = BrokenReason.ACCESS_REVOKED
        elif lost == "generation":
            row.spotify_connection.control_generation += 1
        else:
            schedule.schedule_value = "weekly"
        db.session.commit()
    assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_changed"
    current = call(db_app, token, GET)["data"]
    if lost == "routine":
        assert current["paused"] and current["enabled_routines"] == 1
    else:
        assert not current["connected"] and not current["can_resume"]
        result = call(db_app, token, PAUSE, {"expected_revision": current["revision"], "paused": False})
        assert result["error"]["code"] == "setup_prerequisites"
        assert read_control(db.session, workspace).state != "active"


def test_failed_receipt_preserves_the_queue_cutoff_and_scheduler(db_app, monkeypatch, notifications):
    _, workspace, token = connect(db_app)
    repository = OperationRepository()
    job_id = enqueue(repository, workspace, "one")
    change = review(db_app, token, True)

    def fail(*args):
        raise agent_read.ToolError("review_expired")

    with monkeypatch.context() as patch:
        patch.setattr(agent_writes, "_finish", fail)
        assert call(db_app, token, "apply_preview", change)["error"]["code"] == "review_expired"
    assert read_control(db.session, workspace).cancel_queued_before is None
    assert repository.get(job_id).state == "queued" and not notifications
    assert call(db_app, token, "apply_preview", change)["data"]["paused"] and notifications == [db_app]


@pytest.mark.integration
def test_resume_does_not_resurrect_a_job_whose_claim_locked_the_queue_row(postgres_app):
    app = postgres_app
    _, workspace, token = connect(app)
    with app.app_context():
        repository = OperationRepository()
        job_id = enqueue(repository, workspace, "target")
        with Session(db.engine) as blocker, blocker.begin():
            blocker.scalar(select(JobExecution).where(JobExecution.id == job_id).with_for_update())
            for paused in (True, False):
                approval = review(app, token, paused)
                receipt = call(app, token, "apply_preview", approval)["data"]
                assert receipt["paused"] is paused
            assert repository.get(job_id).state == "queued"
        assert repository.claim(operation_id=job_id) is None
        assert repository.get(job_id).journal["result"]["error_code"] == "workspace_paused"
