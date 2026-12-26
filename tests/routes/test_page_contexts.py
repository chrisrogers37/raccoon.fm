"""Read endpoints expose complete page contexts without losing private session state."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, create_autospec, patch

import pytest

from raccoon.models.db import ActivityLog, JobExecution, PlaylistPreference, Schedule, SpotifyGrantErasure, db
from raccoon.models.playlist import Playlist
from raccoon.services import PlaylistAccessError, PlaylistNotFoundError
from raccoon.services.account_closure import maintain_page
from raccoon.services.playlist_service import PlaylistService
from raccoon.services.workspace_control import read_control, withdraw_workspace
from raccoon.spotify.api import SpotifyAPI
from tests.busy_workspace import busy_workspace, over_the_wire
from tests.routes.test_core_routes import APP_ID, PUBLIC_ORIGIN, set_flow, spotify_callback
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.test_scheduler_registration import snapshot
from tests.workspaces import make_workspace, workspace_of


@pytest.fixture
def context_api(auth_client):
    api = create_autospec(SpotifyAPI, instance=True)
    with patch("raccoon.routes.require_auth", autospec=True, return_value=api):
        yield api


def raw_playlist(playlist_id, *, name=None, count=3):
    return {
        "id": playlist_id, "name": name or playlist_id, "owner": {"id": "user123"},
        "images": [{"url": "https://example.com/art.png"}], "items": {"total": count}, "public": False,
        "external_urls": {"spotify": f"https://open.spotify.com/playlist/{playlist_id}"},
    }


def test_session_is_public_and_consumes_only_authored_notices(client):
    with client.session_transaction() as session:
        session["auth_notice"] = {"code": "access_denied", "flow": "google"}
    response = client.get("/api/session")
    assert response.status_code == 200
    assert response.json["signed_in"] is False
    assert (response.json["user"], response.json["workspace"], response.json["setup"]) == (None, None, None)
    assert "csrf_token" not in response.json
    assert response.json["notice"]["code"] == "access_denied"
    assert client.get("/api/session").json["notice"] is None
    for stored in (
        "<script>untrusted</script>",
        {"code": "<script>untrusted</script>", "flow": "google"},
        {"code": "access_denied", "flow": "<script>untrusted</script>"},
        {"code": "consent_required", "flow": "spotify"},
        ["access_denied", "google"],
    ):
        with client.session_transaction() as session:
            session["auth_notice"] = stored
        assert client.get("/api/session").json["notice"] is None


def test_signed_in_session_projects_profile_and_issues_csrf(auth_client):
    workspace = workspace_of("user123")
    workspace.user.email = "private@example.invalid"
    workspace.user.profile_image_url = "https://example.com/user.png"
    db.session.commit()
    response = auth_client.get("/api/session")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["signed_in"] is True
    assert response.json["user"] == {"id": str(workspace.user_id), "display_name": "Test User",
                                     "image_url": "https://example.com/user.png"}
    assert response.json["workspace"] == {"id": workspace.id, "name": "My workspace"}
    scope = response.json["setup"]["spotify_grant_scope"]
    assert len(scope) == 64
    assert response.json["setup"] == {
        "spotify_app": "ok", "spotify_app_pending": False, "spotify_connected": True,
        "spotify_grant_scope": scope, "routine_starter_enabled": False,
        "redirect_url": None, "connect_notice": None,
        "broken_reason": None, "enabled_schedule_count": 0,
    }
    assert response.json["csrf_token"]
    assert "private@example.invalid" not in response.get_data(as_text=True)


def test_signed_in_session_advertises_activity_and_optional_email(auth_client):
    session = auth_client.get("/api/session").json
    assert session["activity_feed_enabled"] and session["activity_email_settings_enabled"]


def test_session_scope_changes_with_the_grant_and_the_local_login(auth_client, db_app):
    workspace = workspace_of("user123")
    first = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    assert first == auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    workspace.spotify_connection.credential_generation += 1
    db.session.commit()
    second = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    assert second and second != first
    with auth_client.session_transaction() as saved:
        db_app.session_interface.regenerate(saved)
    third = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    assert third and third not in {first, second}


@pytest.mark.parametrize("path", [
    "/api/activity", "/api/activity?execution_id", "/api/activity/feed",
    "/api/routines", "/api/inbox", "/api/account/status",
])
def test_proof_read_rejects_a_scope_from_the_previous_grant(auth_client, context_api, path):
    context_api.get_user_playlists.return_value = []
    old_scope = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    workspace = workspace_of("user123")
    execution_id = None
    if "execution_id" in path:
        run = JobExecution(workspace_id=workspace.id, status="success")
        db.session.add(run)
        db.session.flush()
        execution_id = run.id
        path = f"{path}={execution_id}"
    workspace.spotify_connection.credential_generation += 1
    db.session.commit()
    response = auth_client.get(path, headers={"X-Spotify-Grant-Scope": old_scope})
    assert response.headers["Cache-Control"] == "no-store"
    if execution_id is not None:
        assert response.status_code == 200 and response.json["execution"] is None
    else:
        assert response.status_code == 409 and response.json["error_code"] == "session_changed"
        assert "executions" not in response.json and "routines" not in response.json
        assert "destinations" not in response.json and "user_id" not in response.json
    current_scope = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    current = auth_client.get(path, headers={"X-Spotify-Grant-Scope": current_scope})
    assert current.status_code == 200
    if execution_id is not None:
        assert current.json["execution"]["id"] == execution_id
    assert auth_client.get(path).status_code == 200


@pytest.mark.parametrize("path, read", [
    ("/api/schedules/latest-results", "SchedulerService.get_latest_executions"),
    ("/api/schedules/1/history", "SchedulerService.get_execution_history"),
    ("/api/schedules/1/run-context", "LiveExecutorContextService.schedule"),
])
def test_routine_task_reads_reject_a_replaced_grant(auth_client, context_api, monkeypatch, path, read):
    workspace = workspace_of("user123")
    old_scope = auth_client.get("/api/session").json["setup"]["spotify_grant_scope"]
    workspace.spotify_connection.credential_generation += 1
    db.session.commit()
    lookup = Mock(side_effect=RuntimeError("stale read reached the routine"))
    monkeypatch.setattr(f"raccoon.routes.schedules.{read}", lookup)
    response = auth_client.get(path, headers={"X-Spotify-Grant-Scope": old_scope})
    assert response.status_code == 409 and response.json["error_code"] == "session_changed"
    assert response.headers["Cache-Control"] == "no-store"
    lookup.assert_not_called()


def test_a_connect_notice_is_reported_on_every_read_and_only_from_its_list(auth_client):
    set_flow(auth_client, {"connect_notice": "access_denied"})
    assert auth_client.get("/api/session").json["setup"]["connect_notice"] == "access_denied"
    assert auth_client.get("/api/session").json["setup"]["connect_notice"] == "access_denied"
    for stored in ("<script>untrusted</script>", "login_failed", {"code": "access_denied"}, ["access_denied"]):
        set_flow(auth_client, {"connect_notice": stored})
        assert auth_client.get("/api/session").json["setup"]["connect_notice"] is None


@pytest.mark.parametrize(
    "connection, spotify_app",
    [
        ({"status": "unchecked", "client_id": None, "encrypted_refresh_token": None}, "none"),
        ({"status": "unchecked", "client_id": None, "encrypted_refresh_token": None, "spotify_id": None}, "none"),
        ({"status": "broken", "broken_reason": "access_revoked"}, "broken"),
        (None, "none"),
    ],
    ids=["migrated-account", "no-account", "broken", "no-app"],
)
def test_a_person_whose_spotify_connection_cannot_act_is_signed_in_and_not_connected(
    auth_client, connection, spotify_app
):
    workspace = workspace_of("user123")
    if connection is None:
        db.session.delete(workspace.spotify_connection)
    else:
        for field, value in connection.items():
            setattr(workspace.spotify_connection, field, value)
    db.session.commit()

    response = auth_client.get("/api/session")

    assert response.json["signed_in"] is True
    assert response.json["setup"]["spotify_app"] == spotify_app
    assert response.json["setup"]["spotify_connected"] is False
    assert response.json["setup"]["spotify_grant_scope"] is None
    assert response.json["csrf_token"]


@pytest.mark.parametrize(
    "connection, reason",
    [
        ({"status": "broken", "broken_reason": "access_revoked"}, "access_revoked"),
        ({"status": "unchecked", "client_id": None, "encrypted_refresh_token": None}, None),
    ],
    ids=["broken", "app-replaced"],
)
def test_the_session_says_why_the_app_broke_and_counts_only_the_workspaces_enabled_schedules(
    auth_client, connection, reason
):
    workspace, other = workspace_of("user123"), make_workspace("someone-else")
    for number, (owner, enabled) in enumerate(
        [(workspace, True), (workspace, True), (workspace, False), (other, True)]
    ):
        db.session.add(Schedule(
            workspace_id=owner.id, job_type="shuffle", target_playlist_id=f"target-{number}",
            algorithm_name="BasicShuffle", schedule_type="interval", schedule_value="daily", is_enabled=enabled,
        ))
    for field, value in connection.items():
        setattr(workspace.spotify_connection, field, value)
    db.session.commit()

    setup = auth_client.get("/api/session").json["setup"]

    assert (setup["broken_reason"], setup["enabled_schedule_count"]) == (reason, 2)


@pytest.mark.parametrize(
    "origin, redirect_url",
    [
        ("https://raccoon.example", "https://raccoon.example/spotify/callback"),
        ("https://raccoon.example/", "https://raccoon.example/spotify/callback"),
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000/spotify/callback"),
    ],
)
def test_the_redirect_url_is_the_public_origin_plus_the_spotify_callback(auth_client, origin, redirect_url):
    auth_client.application.config["PUBLIC_ORIGIN"] = origin
    assert auth_client.get("/api/session").json["setup"]["redirect_url"] == redirect_url


def test_oauth_callback_exposes_safe_notice_to_signed_out_session(client):
    client.get("/auth/google/callback?error=access_denied&error_description=untrusted-description")
    response = client.get("/api/session")
    assert response.json["notice"]["code"] == "access_denied"
    assert "untrusted-description" not in response.get_data(as_text=True)
    assert client.get("/api/session").json["notice"] is None


def test_settings_read_and_update_return_the_same_complete_context(auth_client, context_api):
    before = auth_client.get("/api/settings").json
    assert before["algorithms"]
    response = auth_client.post("/api/settings", json={"extra": {"example": "value"},
                                                      "default_algorithm_params": {"keep_first": 2}})
    assert response.status_code == 200
    assert set(response.json) == set(before)
    assert response.json["settings"]["extra"] == {"example": "value"}
    assert response.json["settings"]["default_algorithm_params"] == {"keep_first": 2}


def test_library_orders_sections_projects_rows_and_preserves_undo(auth_client, context_api, db_app):
    context_api.get_user_playlists.return_value = [raw_playlist("regular"), raw_playlist("favorite"),
                                                  raw_playlist("hidden")]
    with db_app.app_context():
        workspace = workspace_of("user123")
        db.session.add_all([
            PlaylistPreference(workspace_id=workspace.id, spotify_playlist_id="favorite", is_pinned=True, sort_order=0),
            PlaylistPreference(workspace_id=workspace.id, spotify_playlist_id="hidden", is_hidden=True, sort_order=1),
        ])
        db.session.commit()
    history = {"regular": {"states": [["spotify:track:a"], ["spotify:track:b"]], "current_index": 1}}
    with auth_client.session_transaction() as session:
        session["playlist_states"] = history
    response = auth_client.get("/api/library?refresh=1")
    assert response.status_code == 200
    sections = response.json["sections"]
    assert [p["id"] for p in sections["favorites"]] == ["favorite"]
    assert [p["id"] for p in sections["playlists"]] == ["regular"]
    assert [p["id"] for p in sections["hidden"]] == ["hidden"]
    assert sections["playlists"][0]["can_undo"] is True
    assert sections["playlists"][0]["track_count"] == 3
    context_api.get_user_playlists.assert_called_with(skip_cache=True)
    with auth_client.session_transaction() as session:
        assert session["playlist_states"] == history
    summary = auth_client.get("/api/user-playlists").json["playlists"][0]
    assert set(summary) == {"id", "name", "image_url", "track_count", "spotify_url"}
    assert summary["spotify_url"] == sections["favorites"][0]["spotify_url"]


def test_activity_preserves_metadata_and_limits_each_feed(auth_client, db_app, monkeypatch):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: pytest.fail("Activity must not construct Spotify"))
    with db_app.app_context():
        workspace = workspace_of("user123")
        db.session.add(ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="Example action",
                                  metadata_json={"triggered_by": "manual", "counts": {"tracks": 4}}))
        db.session.commit()
    response = auth_client.get("/api/activity")
    assert response.status_code == 200
    assert response.json["activities"][0]["metadata"]["counts"] == {"tracks": 4}
    assert response.json["activities"][0]["triggered_by"] == "manual"
    assert len(response.json["activities"]) <= 100
    assert len(response.json["executions"]) <= 20


def test_disconnected_activity_hides_spotify_payloads(auth_client, monkeypatch):
    def forbidden_spotify():
        pytest.fail("Activity must not construct Spotify")

    monkeypatch.setattr("raccoon.routes.require_auth", forbidden_spotify)
    workspace = workspace_of("user123")
    other = make_workspace("foreign-owner")
    schedule = Schedule(
        workspace_id=workspace.id, job_type="shuffle", target_playlist_id="private-target",
        target_playlist_name="private-schedule", algorithm_name="BasicShuffle", schedule_type="interval",
        schedule_value="daily", is_enabled=True,
    )
    db.session.add(schedule)
    db.session.flush()
    db.session.add(ActivityLog(workspace_id=workspace.id, activity_type="shuffle", description="private-event"))
    db.session.add(JobExecution(
        workspace_id=workspace.id, kind="shuffle", state="needs_attention", status="unknown",
        schedule_id=schedule.id, targets=["private-target"],
        journal={"result": {"message": "private-result"}}, error_message="private-error",
    ))
    db.session.commit()
    assert auth_client.post("/api/account/disconnect", json={}).status_code == 200

    response = auth_client.get("/api/activity")

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json["activities"] == response.json["executions"] == []
    assert "private" not in response.get_data(as_text=True)

    # A user/subject pair must never gain access by swapping the workspace ID.
    with auth_client.session_transaction() as session:
        session["workspace_id"] = other.id
    assert auth_client.get("/api/activity").status_code == 401


def test_withdrawal_activity_reads_only_settlement_and_the_current_receipt(auth_client, monkeypatch):
    monkeypatch.setattr("raccoon.routes.require_auth", lambda: pytest.fail("Withdrawal status is local"))
    cache = Mock()
    cache.purge_account_page.return_value = (0, True)
    cache.purge_grant_page.return_value = (0, True)
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: cache)
    now = datetime.now(timezone.utc)
    monkeypatch.setattr("raccoon.services.account_closure.utcnow", lambda: now)
    workspace = workspace_of("user123")
    owner_id = workspace.id
    other = make_workspace("foreign-owner")
    other_id = other.id
    operation = JobExecution(
        workspace_id=owner_id, kind="workshop_commit", state="running", status="running", control_generation=0,
        targets=["private-playlist"], payload={"name": "private-name"},
    )
    foreign_control = withdraw_workspace(db.session, other_id)
    db.session.add_all([operation, SpotifyGrantErasure(
        workspace_id=other_id, generation=foreign_control.generation, observed_at=foreign_control.changed_at,
        outcome_unknown=True,
    )])
    db.session.commit()

    def check_status(expected):
        response = auth_client.get("/api/activity/withdrawal")
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.json == {"success": True, "withdrawal_status": expected}

    check_status("none")
    assert auth_client.post("/api/account/disconnect", json={}).status_code == 200
    check_status("pending")

    operation.state = "needs_attention"
    operation.journal = {"result": {"error_code": "spotify_access_ended", "message": "private-message"}}
    db.session.commit()
    check_status("outcome_unknown")

    # With a one-row budget, the derived feed reference and its source occupy
    # separate pages. The local unknown-outcome receipt remains readable across both.
    from raccoon.models.activity_feed import WorkspaceFeedEvent

    assert maintain_page(db.session, limit=1)["grants_pending"] == 1
    assert WorkspaceFeedEvent.query.filter_by(workspace_id=owner_id, execution_id=operation.id).count() == 0
    assert JobExecution.query.filter_by(workspace_id=owner_id).count() == 1
    check_status("outcome_unknown")
    assert maintain_page(db.session, limit=1)["grants_pending"] == 1
    assert JobExecution.query.filter_by(workspace_id=owner_id).count() == 0
    assert read_control(db.session, owner_id).state == "withdrawn"
    check_status("outcome_unknown")

    assert maintain_page(db.session)["grants_pending"] >= 1
    assert read_control(db.session, owner_id).state == "disconnected"
    cache.purge_account_page.assert_not_called()
    check_status("outcome_unknown")

    # Canceling a reconnect advances the dispatch fence without a new withdrawal.
    assert auth_client.post("/api/account/disconnect", json={}).status_code == 200
    check_status("outcome_unknown")

    now += timedelta(hours=1)
    assert maintain_page(db.session)["grants_erased"] >= 1
    cache.purge_account_page.assert_any_call("user123", 0, 100)
    check_status("outcome_unknown")

    assert auth_client.post("/api/account/close").json["state"] == "closing"
    check_status("outcome_unknown")
    result = maintain_page(db.session)
    assert result["settled"] == 1
    assert result["grants_erased"] >= 1
    assert auth_client.get("/api/account/status").json["state"] == "closed"
    check_status("outcome_unknown")
    assert auth_client.post("/api/account/restore").json["state"] == "active"
    check_status("outcome_unknown")

    monkeypatch.setitem(auth_client.application.config, "PUBLIC_ORIGIN", PUBLIC_ORIGIN)
    assert auth_client.put("/api/workspace/spotify-app", json={
        "dashboard_url": f"https://developer.spotify.com/dashboard/{APP_ID}",
    }).status_code == 200
    assert spotify_callback(auth_client).location == "/"
    assert auth_client.get("/api/account/status").json["connected"] is True
    check_status("none")
    later = auth_client.post("/api/account/disconnect", json={})
    assert later.status_code == 200
    check_status("none")
    assert maintain_page(db.session)["grants_erased"] >= 1
    assert db.session.get(SpotifyGrantErasure, (owner_id, later.json["generation"])).outcome_unknown is False
    check_status("none")
    with auth_client.session_transaction() as session:
        session["workspace_id"] = other_id
    unauthorized = auth_client.get("/api/activity/withdrawal")
    assert unauthorized.status_code == 401
    assert unauthorized.headers["Cache-Control"] == "no-store"


def test_closing_during_withdrawal_keeps_pending_then_unknown_activity(auth_client, monkeypatch):
    monkeypatch.setattr("raccoon.get_spotify_cache", lambda: None)
    workspace = workspace_of("user123")
    operation = JobExecution(
        workspace_id=workspace.id, kind="workshop_commit", state="running", status="running", control_generation=0,
        targets=["private-playlist"], payload={},
    )
    db.session.add(operation)
    db.session.commit()

    assert auth_client.post("/api/account/disconnect", json={}).status_code == 200
    assert auth_client.post("/api/account/close").json["state"] == "closing"
    assert maintain_page(db.session)["pending"] == 1
    assert auth_client.get("/api/activity/withdrawal").json == {"success": True, "withdrawal_status": "pending"}

    operation.state = "needs_attention"
    operation.journal = {"result": {"error_code": "spotify_access_ended"}}
    db.session.commit()
    result = maintain_page(db.session)
    assert result["settled"] == result["grants_erased"] == 1
    assert JobExecution.query.count() == 0
    assert auth_client.get("/api/activity/withdrawal").json == {
        "success": True, "withdrawal_status": "outcome_unknown",
    }


def test_routines_include_machine_state_and_playlist_refs(auth_client, context_api, db_app, monkeypatch):
    context_api.get_user_playlists.return_value = [raw_playlist("target")]
    with db_app.app_context():
        workspace = workspace_of("user123")
        active, paused = [Schedule(workspace_id=workspace.id, job_type="shuffle", target_playlist_id="target",
                                   target_playlist_name="Example", algorithm_name="BasicShuffle",
                                   schedule_type="interval", schedule_value="daily", is_enabled=enabled)
                          for enabled in (True, False)]
        db.session.add_all([active, paused])
        db.session.commit()
        expected = {active.id: ("active", "Active"), paused.id: ("paused", "Paused")}
        memory = snapshot(active)
    monkeypatch.setattr("raccoon.services.worker_control.WorkerControlClient.registrations", lambda self, ids: memory)
    response = auth_client.get("/api/routines")
    assert response.status_code == 200
    assert {row["schedule_id"]: (row["state"], row["state_label"]) for row in response.json["routines"]} == expected
    assert response.json["playlists"] == [{"id": "target", "name": "target", "track_count": 3}]


def test_a_routine_row_names_its_days_and_a_linked_one_has_those_of_the_first(auth_client, context_api, db_app):
    context_api.get_user_playlists.return_value = []
    timing = {"kind": "weekly", "weekday": "fri", "time": "09:00", "timezone": "UTC"}
    with db_app.app_context():
        workspace = workspace_of("user123")
        ids = [saved(workspace, target, kind="cron", value=f"0 9 * * {day}").id
               for target, day in (("first", "fri"), ("linked", "mon"), ("alone", "sat"))]
        accept(workspace, {**graph_args((1, [], None), (2, [1], None)), "trigger": timing}, {1: ids[0], 2: ids[1]})
        db.session.commit()
    rows = auth_client.get("/api/routines").json["routines"]
    assert {row["schedule_id"]: row["weekdays"] for row in rows} == dict(zip(ids, (["fri"], ["fri"], ["sat"])))


def test_routines_answer_a_failed_playlist_fetch_with_a_fixed_message(auth_client, context_api):
    context_api.get_user_playlists.side_effect = ConnectionError("upstream-7f3c.internal:5432")

    response = auth_client.get("/api/routines")

    assert response.status_code == 400
    assert response.json["message"] == "Playlist operation failed."
    assert "upstream-7f3c" not in response.get_data(as_text=True)


@pytest.mark.parametrize("failure", [PlaylistNotFoundError("Missing"), PlaylistAccessError("Inaccessible")])
def test_unavailable_workshop_returns_404_without_clearing_session(auth_client, context_api, failure):
    with patch("raccoon.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists:
        playlists.return_value.validate_user_can_edit.side_effect = failure
        response = auth_client.get("/api/workshop/missing")
    assert response.status_code == 404
    assert response.json["success"] is False
    with auth_client.session_transaction() as session:
        assert session["spotify_token"]["access_token"] == "test_token"


def test_workshop_context_contains_tracks_navigation_and_history(auth_client, context_api):
    with auth_client.session_transaction() as session:
        session["external_playlist_history"] = [{"id": "source", "name": "Source", "owner_id": "example",
                                                 "track_count": 5}]
    with patch("raccoon.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists:
        playlists.return_value.get_playlist.return_value = Playlist(id="target", name="Target", owner_id="user123")
        playlists.return_value.get_user_playlists.return_value = [raw_playlist("before"), raw_playlist("target"),
                                                                 raw_playlist("after")]
        response = auth_client.get("/api/workshop/target")
    assert response.status_code == 200
    assert "tracks" not in response.json["playlist"]
    assert response.json["tracks"] == []
    assert response.json["previous"] == {"id": "before", "name": "before"}
    assert response.json["next"] == {"id": "after", "name": "after"}
    assert response.json["recently_loaded"][0]["id"] == "source"


def test_the_workshop_loads_without_navigation_when_the_workspace_is_busy(auth_client, context_api):
    playlists_over_the_wire = over_the_wire(lambda **kwargs: [raw_playlist("before"), raw_playlist("target")])
    with patch("raccoon.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists, busy_workspace():
        playlists.return_value.get_playlist.return_value = Playlist(id="target", name="Target", owner_id="user123")
        playlists.return_value.get_user_playlists.side_effect = playlists_over_the_wire
        response = auth_client.get("/api/workshop/target")
    assert response.status_code == 200
    assert response.json["playlist"]["id"] == "target"
    assert (response.json["previous"], response.json["next"]) == (None, None)


def test_workshop_context_names_the_playlists_method_only_once_one_is_saved(auth_client, context_api):
    spacing = {"algorithm": "ArtistSpacingShuffle", "params": {"min_spacing": 4}}
    with patch("raccoon.routes.contexts.PlaylistService", autospec=PlaylistService) as playlists:
        playlists.return_value.get_playlist.return_value = Playlist(id="target", name="Target", owner_id="user123")
        playlists.return_value.get_user_playlists.return_value = [raw_playlist("target")]
        nothing = auth_client.get("/api/workshop/target")
        assert auth_client.put("/api/playlist-preferences/target/shuffle-method", json=spacing).status_code == 200
        remembered = auth_client.get("/api/workshop/target")
    assert nothing.status_code == 200 and "shuffle_method" not in nothing.json
    assert nothing.json["shuffle_defaults"] == {"algorithm": None, "params": {}}
    assert remembered.json["shuffle_method"] == spacing


@pytest.mark.parametrize("query", ["schedule_id=0", "schedule_id=-1", "schedule_id=１２", "schedule_id=" + "1" * 19,
                                    "from=https://example.com", "origin=https://example.com"])
def test_routine_context_rejects_invalid_navigation_before_spotify(auth_client, context_api, query):
    response = auth_client.get("/api/playlist/target/routines/context?" + query)
    assert response.status_code == 404
    context_api.get_playlist_summary.assert_not_called()


def test_setup_context_rejects_url_return_targets_before_spotify(auth_client, context_api):
    response = auth_client.get("/api/playlist/target/setup/context?return=https://example.com")
    assert response.status_code == 404
    context_api.get_playlist_summary.assert_not_called()


def test_refresh_write_route_is_absent(client):
    assert client.post("/api/refresh-playlists").status_code == 404


def test_settings_preserve_extensible_parameters_and_preferences(auth_client, context_api):
    params = {"retired_option": {"tracks": [1, None, {"enabled": True}]}, "keep_first": 2}
    extra = {"example": ["value", {"nested": False}]}
    response = auth_client.post("/api/settings", json={"default_algorithm_params": params, "extra": extra})
    assert response.status_code == 200
    assert response.json["settings"]["default_algorithm_params"] == params
    assert response.json["settings"]["extra"] == extra
    response = auth_client.get("/api/settings")
    assert response.json["settings"]["default_algorithm_params"] == params
    assert response.json["settings"]["extra"] == extra
