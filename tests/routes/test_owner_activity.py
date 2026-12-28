"""Feed equivalence, redaction and review never release the underlying playlist hold."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from raccoon.models.activity_feed import WorkspaceFeedEvent
from raccoon.models.db import ActivityLog, JobExecution, Schedule, db
from raccoon.services.agent_read import make_ref
from raccoon.services.routine_incidents import drain_routine_incidents
from tests.routes.test_agent_confirmed_changes import set_write
from tests.routes.test_agent_connections import create, sign_in
from tests.routes.test_agent_oauth import oauth_app as oauth_app
from tests.routes.test_cli_oauth import issue
from tests.routes.test_mcp_read_tools import call, rpc
from tests.workspaces import make_workspace


def test_activity_views_never_emit_provider_content_or_credential_details(oauth_app):
    owner, wid, _ = sign_in(oauth_app)
    _, token = create(owner)
    issued = issue(oauth_app, owner)
    with oauth_app.app_context():
        other = make_workspace("other-owner")
        db.session.flush()
        for workspace_id in (wid, wid, other.id):
            db.session.add(ActivityLog(workspace_id=workspace_id, activity_type="shuffle", description="CANARY",
                                       playlist_name="CANARY", playlist_id="CANARY", metadata_json={"raw": "CANARY"}))
        db.session.commit()
        wrong = make_ref("activity", other.id, 1)
    first = call(oauth_app, token, "list_activity", {"limit": 1, "type": "shuffle"})["data"]
    assert first["history_visible"] and len(first["items"]) == 1
    assert "CANARY" not in json.dumps(first)
    cursor = first["next_cursor"]
    assert call(oauth_app, token, "list_activity", {"cursor": cursor})["error"]["code"] == "invalid_cursor"
    last = call(oauth_app, token, "list_activity", {"cursor": cursor, "type": "shuffle"})["data"]
    assert last["next_cursor"] is None and len(last["items"]) == 1
    assert first["items"] != last["items"]
    args = {"entry_ref": first["items"][0]["entry_ref"]}
    item = call(oauth_app, token, "get_activity", args)["data"]
    assert item == first["items"][0] and item["reviewable"] is False
    assert item.get("run_state") is None
    assert call(oauth_app, token, "get_activity", {"entry_ref": wrong})["error"]["code"] == "not_found"
    cli = oauth_app.test_client().post("/api/owner/v1/activity/get", json=args, headers={
        "Authorization": f"Bearer {issued['access_token']}",
    })
    assert cli.json["data"] == item
    stats = call(oauth_app, token, "get_activity_summary")["data"]
    assert stats == {**owner.get("/api/activity/feed").json["stats"], "history_visible": True}


def test_an_agent_is_offered_the_recorded_types_and_a_saved_filter_still_answers(oauth_app):
    owner, _, _ = sign_in(oauth_app)
    _, token = create(owner)
    tools = {tool["name"]: tool for tool in rpc(oauth_app, token, "tools/list").json["result"]["tools"]}
    offered = set(tools["list_activity"]["inputSchema"]["properties"]["type"]["enum"])
    assert offered == {kind["value"] for kind in owner.get("/api/activity/feed").json["types"]}
    assert {"shuffle", "snapshot_restore"} <= offered and not {"snapshot_create", "settings_change"} & offered
    saved = call(oauth_app, token, "list_activity", {"type": "snapshot_create"})["data"]
    assert saved["items"] == [] and saved["next_cursor"] is None
    assert call(oauth_app, token, "list_activity", {"type": "made_up"})["error"]["code"] == "invalid_input"


@pytest.mark.parametrize("code", ["busy", "unrecognized"])
def test_history_only_skip_is_addressable_by_entry_and_has_no_queue_receipt(oauth_app, code):
    from raccoon.services.execution_result_service import SCHEDULE_SKIP_REASONS

    owner, wid, _ = sign_in(oauth_app)
    _, token = create(owner)
    issued = issue(oauth_app, owner)
    due = datetime.now(timezone.utc)
    with oauth_app.app_context():
        schedule = Schedule(workspace_id=wid, job_type="shuffle", target_playlist_id="CANARY",
                            created_at=due - timedelta(days=2))
        db.session.add(schedule)
        db.session.flush()
        row = JobExecution(workspace_id=wid, schedule_id=schedule.id, started_at=due, completed_at=due,
                           status="skipped", error_message="CANARY",
                           result_json={"schedule_skip_code": code, "metadata": {"triggered_by": "scheduler"}})
        db.session.add(row)
        db.session.flush()
        db.session.add(ActivityLog(workspace_id=wid, activity_type="schedule_run", description="CANARY",
                                   metadata_json={"execution_id": row.id, "triggered_by": "scheduler"}))
        execution_id = row.id
        db.session.commit()
    run = owner.get(f"/api/activity/feed/run/{execution_id}").json["entry"]["run"]
    assert run["id"] == execution_id and not run["operation_available"]
    assert owner.get(f"/api/activity?execution_id={execution_id}").json["execution"]["operation_available"] is False
    item, = call(oauth_app, token, "list_activity", {"origin": "scheduler"})["data"]["items"]
    assert item["run_ref"] is None and "CANARY" not in json.dumps(item)
    assert run["status"] == item["run_state"] == "skipped" and item["state"] is None
    if code == "busy":
        skip = item["scheduled_skip"]
        assert datetime.fromisoformat(skip["scheduled_for"]) == due and skip["reason"] == SCHEDULE_SKIP_REASONS[code]
    else:
        assert "scheduled_skip" not in run and item.get("scheduled_skip") is None
        assert code not in json.dumps(item)
    args = {"entry_ref": item["entry_ref"]}
    assert call(oauth_app, token, "get_activity", args)["data"] == item
    cli = oauth_app.test_client().post("/api/owner/v1/activity/get", json=args, headers={
        "Authorization": f"Bearer {issued['access_token']}",
    })
    assert cli.json["data"] == item


def test_retained_rollback_is_a_recorded_state_without_a_receipt_or_inferred_effect(oauth_app):
    owner, wid, _ = sign_in(oauth_app)
    _, token = create(owner)
    with oauth_app.app_context():
        schedule = Schedule(workspace_id=wid, job_type="shuffle", target_playlist_id="CANARY")
        db.session.add(schedule)
        db.session.flush()
        run = JobExecution(workspace_id=wid, schedule_id=schedule.id, status="failed_rolled_back")
        db.session.add(run)
        db.session.flush()
        db.session.add(ActivityLog(workspace_id=wid, activity_type="schedule_run_rolled_back", description="CANARY",
                                   metadata_json={"execution_id": run.id, "triggered_by": "manual"}))
        db.session.commit()
    entry, = call(oauth_app, token, "list_activity", {})["data"]["items"]
    assert entry["run_state"] == "rolled_back" and entry["run_ref"] is None
    assert entry.get("rollback_scope") is None and "CANARY" not in json.dumps(entry)


def test_review_requires_the_exact_open_partial_and_does_not_release_a_hold(oauth_app):
    owner, wid, _ = sign_in(oauth_app)
    grant, token = create(owner)
    set_write(owner, grant["ref"], True)
    with oauth_app.app_context():
        due = datetime.now(timezone.utc)
        schedule = Schedule(workspace_id=wid, job_type="shuffle", target_playlist_id="CANARY",
                            created_at=due - timedelta(days=2))
        db.session.add(schedule)
        db.session.flush()
        row = JobExecution(workspace_id=wid, schedule_id=schedule.id, scheduled_for=due, started_at=due,
                           completed_at=due, kind="schedule_run", state="needs_attention", status="failed",
                           targets=["CANARY"], journal={"result": {"operation": {"resources": [
                               {"resource": "target", "status": "complete", "dispatched": True, "affected_count": 2}
                           ]}}})
        db.session.add(row)
        db.session.commit()
        run_id = row.id
        assert drain_routine_incidents() == 1
    item, = call(oauth_app, token, "list_activity", {"state": "open"})["data"]["items"]
    assert item["reviewable"] and item["type"] == "routine_partial"
    args = {"entry_ref": item["entry_ref"], "expected_revision": item["revision"]}
    preview = call(oauth_app, token, "preview_activity_review", args)["data"]
    assert preview["releases_hold"] is False and "CANARY" not in json.dumps(preview)
    confirm = {"preview_ref": preview["preview_ref"], "confirmed": True}
    receipt = call(oauth_app, token, "apply_preview", confirm)
    assert receipt["data"]["status"] == "applied" and receipt == call(oauth_app, token, "apply_preview", confirm)
    assert call(oauth_app, token, "preview_activity_review", args)["error"]["code"] == "review_changed"
    with oauth_app.app_context():
        assert db.session.get(JobExecution, run_id).state == "needs_attention"
        assert WorkspaceFeedEvent.query.filter_by(workspace_id=wid, transition="reviewed").count() == 1
