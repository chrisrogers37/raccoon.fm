"""The canonical Activity URL is local to the signed-in owner and survives paging."""

import pytest

from raccoon.models.db import ActivityLog, JobExecution, Schedule, db
from raccoon.services.scheduler_service import SchedulerService
from tests.contracts.test_page_contracts import check_response
from tests.workspaces import make_workspace, session_values, workspace_of


@pytest.mark.parametrize("path", ["", "/42", "/run/42"])
def test_owner_feed_requires_sign_in_and_never_caches(client, path):
    response = client.get(f"/api/activity/feed{path}")
    assert response.status_code == 401
    assert response.cache_control.no_store


def test_feed_pages_and_direct_reads_follow_the_current_workspace(auth_client):
    owner = workspace_of("user123")
    other = make_workspace("second-owner")
    events = [(owner, ["First shuffle", "Second shuffle"]), (other, ["Another owner's playlist"])]
    for workspace, descriptions in events:
        for description in descriptions:
            db.session.add(ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description=description))
    db.session.commit()

    first = auth_client.get("/api/activity/feed?limit=1")
    check_response(first, "activity-feed-page")
    assert first.cache_control.no_store
    assert first.json["workspace_id"] == owner.id
    assert "stats" in first.json
    assert len(first.json["entries"]) == 1
    cursor = first.json["next_cursor"]
    assert cursor
    later = auth_client.get("/api/activity/feed", query_string={"cursor": cursor, "limit": 1}).json
    assert later["entries"][0]["id"] != first.json["entries"][0]["id"]
    assert later["next_cursor"] is None
    entry_id = later["entries"][0]["id"]
    linked = auth_client.get(f"/api/activity/feed/{entry_id}")
    check_response(linked, "activity-feed-detail")
    assert linked.json["entry"]["id"] == entry_id
    assert linked.cache_control.no_store

    with auth_client.session_transaction() as session:
        session.clear()
        session.update(session_values(other))
    hidden = auth_client.get(f"/api/activity/feed/{entry_id}")
    missing = auth_client.get("/api/activity/feed/999999999")
    assert hidden.json == missing.json
    assert hidden.json["entry"] is None
    assert hidden.json["workspace_id"] == other.id


@pytest.mark.parametrize("query", ["limit=x", "limit=-2", "limit=10000", "type=unlisted", "state=bad",
                                   "origin=bad", "cursor=bad"])
def test_feed_rejects_invalid_pages_without_leaking_input(auth_client, query):
    response = auth_client.get(f"/api/activity/feed?{query}")
    assert response.status_code == 400
    assert response.cache_control.no_store


def test_broken_grant_cannot_expose_a_linked_spotify_activity(auth_client):
    owner = workspace_of("user123")
    db.session.add(ActivityLog(workspace_id=owner.id, activity_type="shuffle", description="Private playlist shuffle"))
    db.session.commit()
    entry_id = auth_client.get("/api/activity/feed").json["entries"][0]["id"]
    owner.spotify_connection.status = "broken"
    owner.spotify_connection.broken_reason = "access_revoked"
    db.session.commit()
    page = auth_client.get("/api/activity/feed")
    assert page.json["entries"] == []
    assert "stats" not in page.json
    assert auth_client.get(f"/api/activity/feed/{entry_id}").json["entry"] is None


def test_signed_in_inactive_owner_gets_an_unavailable_feed(auth_client):
    owner = workspace_of("user123")
    owner.user.is_active = False
    db.session.commit()
    response = auth_client.get("/api/activity/feed")
    assert response.status_code == 403
    assert response.cache_control.no_store
    assert "entries" not in response.json


def test_totals_require_a_matching_execution_and_schedule_owner(auth_client):
    owner = workspace_of("user123")
    other = make_workspace("other")
    schedule = Schedule(workspace_id=owner.id, job_type="shuffle", target_playlist_id="owned")
    db.session.add(schedule)
    db.session.flush()
    db.session.add(JobExecution(workspace_id=other.id, schedule_id=schedule.id, status="success"))
    db.session.commit()
    assert auth_client.get("/api/activity/feed").json["stats"]["total_scheduled_runs"] == 0
    assert auth_client.get("/api/activity").json["executions"] == []
    assert SchedulerService.get_execution_history(schedule.id, owner.id) == []
    assert SchedulerService.get_latest_executions(owner.id)[schedule.id] is None
    assert "stats" not in auth_client.get("/api/activity/feed?type=shuffle").json
    with auth_client.session_transaction() as session:
        session.clear()
        session.update(session_values(other))
    assert auth_client.get("/api/activity/feed").json["stats"]["total_scheduled_runs"] == 0


def test_owner_review_is_idempotent_and_preserves_the_partial_playlist_hold(auth_client):
    from datetime import datetime, timedelta, timezone

    from raccoon.models.activity_feed import WorkspaceFeedEvent
    from raccoon.services.routine_incidents import drain_routine_incidents

    owner = workspace_of("user123")
    other = make_workspace("second-owner")
    due = datetime.now(timezone.utc)
    schedule = Schedule(workspace_id=owner.id, job_type="shuffle", target_playlist_id="held",
                        created_at=due - timedelta(days=2))
    db.session.add(schedule)
    db.session.flush()
    operation = JobExecution(workspace_id=owner.id, schedule_id=schedule.id, scheduled_for=due,
                             started_at=due, completed_at=due, kind="schedule_run", state="needs_attention",
                             status="failed", targets=["held"], journal={"result": {"operation": {"resources": [
                                 {"resource": "target", "status": "complete", "dispatched": True, "affected_count": 2}
                             ]}}})
    db.session.add(operation)
    db.session.commit()
    assert drain_routine_incidents() == 1
    entry = auth_client.get("/api/activity/feed?state=open").json["entries"][0]
    assert entry["type"] == "routine_partial"
    url = f"/api/activity/feed/{entry['id']}/review"
    for _ in range(2):
        result = auth_client.post(url, json={"workspace_id": owner.id})
        assert result.status_code == 200 and result.json["state"] == "reviewed"
        assert result.cache_control.no_store
    assert WorkspaceFeedEvent.query.filter_by(root_id=entry["id"], transition="reviewed").count() == 1
    assert db.session.get(JobExecution, operation.id).state == "needs_attention"
    assert auth_client.get(f"/api/activity/feed/{entry['id']}").json["entry"]["state"] == "reviewed"
    assert auth_client.post(url, json={"workspace_id": other.id}).status_code == 404
    owner.spotify_connection.status = "broken"
    owner.spotify_connection.broken_reason = "access_revoked"
    db.session.commit()
    assert auth_client.post(url, json={"workspace_id": owner.id}).status_code == 404
    with auth_client.session_transaction() as session:
        session.clear()
        session.update(session_values(other))
    hidden = auth_client.post(url, json={"workspace_id": other.id})
    missing = auth_client.post("/api/activity/feed/99999999/review", json={"workspace_id": other.id})
    assert hidden.status_code == missing.status_code == 404
    assert hidden.json == missing.json


@pytest.mark.parametrize("token_state", ["missing", "expired"])
def test_feed_review_requires_current_csrf(csrf_client, csrf_headers, token_state):
    response = csrf_client.post("/api/activity/feed/42/review", json={"workspace_id": 1},
                                headers=csrf_headers(token_state))
    assert response.status_code == 400


def test_feed_access_snapshot_tracks_credential_renewal(auth_client):
    from raccoon.routes.activity_feed import _access

    workspace = workspace_of("user123")
    previous = _access(workspace.id)
    old_scope = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    assert auth_client.get("/api/activity/feed", headers={"X-Spotify-Grant-Scope": old_scope}).status_code == 200

    workspace.spotify_connection.credential_generation += 1
    db.session.commit()
    renewed = _access(workspace.id)
    assert renewed.connection_id == previous.connection_id
    assert renewed.control_generation == previous.control_generation
    assert renewed.credential_generation == previous.credential_generation + 1
    new_scope = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    assert new_scope and new_scope != old_scope
    stale = auth_client.get("/api/activity/feed", headers={"X-Spotify-Grant-Scope": old_scope})
    assert stale.status_code == 409 and stale.json["error_code"] == "session_changed"
    assert auth_client.get("/api/activity/feed", headers={"X-Spotify-Grant-Scope": new_scope}).status_code == 200
