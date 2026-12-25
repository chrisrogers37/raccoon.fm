"""The starter offer uses list metadata and enrollment uses only local state."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
from unittest.mock import Mock, call

import pytest

from config import TestConfig
from raccoon import create_app
from raccoon.enums import BrokenReason, ConnectionStatus
from raccoon.models.db import RoutineStarterVisit, Schedule, db
from raccoon.models.workspace_control import WorkspaceControl
from raccoon.routes import contexts
from raccoon.services import AuthService, signed_digest
from raccoon.services.routine_starter_eligibility import VISIT_ASSERTION_AGE_S
from raccoon.services.workspace_control import disconnect_workspace, set_workspace_paused
from raccoon.spotify.exceptions import SpotifyRateLimitError
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import saved_workspace, session_values, workspace_of

ELIGIBILITY = "/api/routines/starter/eligibility"
SESSION = "/api/routines/starter/session"
VISIT = "/api/routines/starter/visit"


def _playlist(playlist_id="mix", owner="user123", *, count=None, count_key="items", collaborative=False):
    row = {"id": playlist_id, "name": "Mix", "owner": {"id": owner}, "collaborative": collaborative}
    if count is not None:
        row[count_key] = {"total": count}
    return row


@pytest.fixture
def provider(monkeypatch):
    api = Mock(spec=["get_user_playlists"])
    api.get_user_playlists.return_value = [_playlist(count=2)]
    auth = Mock(return_value=api)
    monkeypatch.setattr(AuthService, "get_authenticated_api", auth)
    return api, auth


@pytest.fixture
def enabled(db_app):
    db_app.config.update(SCHEDULER_ENABLED=True)


def _offer(client, surface):
    response = client.get(ELIGIBILITY, query_string={"surface": surface})
    assert response.status_code == 200, response.json
    assert response.headers["Cache-Control"] == "no-store"
    return response.json


def _evidence(client, surface="library"):
    offer = _offer(client, surface)
    assert offer["status"] == "eligible", offer
    return {"surface": surface, "assertion": offer["assertion"]}


def _sign_in(app, workspace):
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(session_values(workspace, access_token=None))
    return client


def _add_disabled_routine(workspace):
    db.session.add(Schedule(workspace_id=workspace.id, job_type="shuffle", target_playlist_id="mix", is_enabled=False))
    db.session.commit()


def test_paused_scheduler_has_no_offer_or_spotify_preflight(auth_client, db_app, provider):
    _, auth = provider
    db_app.config["SCHEDULER_ENABLED"] = False
    for surface in ("library", "routines"):
        offer = _offer(auth_client, surface)
        assert offer["status"] == "unavailable"
        assert "assertion" not in offer
    auth.assert_not_called()
    assert RoutineStarterVisit.query.count() == 0


@pytest.mark.parametrize(("rows", "status"), [
    ([], "no_candidate"),
    ([_playlist(owner="other", collaborative=True, count=15), _playlist(count=0),
      _playlist(count=1, count_key="tracks"), _playlist(playlist_id="", count=4),
      _playlist(playlist_id="malformed-id", count=2)], "no_candidate"),
    ([_playlist(count=2, count_key="tracks")], "eligible"),
    ([_playlist()], "eligible"),
])
def test_both_surfaces_use_only_owned_playlist_metadata(auth_client, enabled, provider, rows, status):
    api, _ = provider
    api.get_user_playlists.return_value = rows
    for surface in ("library", "routines"):
        offer = _offer(auth_client, surface)
        assert offer["status"] == status
        assert ("assertion" in offer) == (status == "eligible")
        assert ("playlists" in offer) == (status == "eligible")
    assert api.mock_calls == [call.get_user_playlists(skip_cache=False)] * 2
    assert RoutineStarterVisit.query.count() == 0


def test_eligible_picker_lists_only_plausible_owned_targets(auth_client, enabled, provider):
    api, _ = provider
    api.get_user_playlists.return_value = [
        _playlist("mix", count=2), _playlist("no", count=1), _playlist("shared", owner="other", collaborative=True),
        {**_playlist("othermix"), "name": "Other mix", "description": "Not needed in the picker"},
        _playlist("mix", count=2),
    ]
    assert _offer(auth_client, "library")["playlists"] == [
        {"id": "mix", "name": "Mix", "track_count": 2}, {"id": "othermix", "name": "Other mix", "track_count": None},
    ]


def test_starter_session_uses_only_local_identity_and_scopes_each_workspace(auth_client, db_app, enabled, provider):
    workspace = workspace_of("user123")
    actor = workspace.user
    another_workspace = saved_workspace("another")
    another_workspace.user = actor
    db.session.commit()
    new_login = _sign_in(db_app, workspace)
    other_actor = _sign_in(db_app, saved_workspace("other"))

    response = auth_client.get(SESSION)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    scope = response.json["scope"]
    assert isinstance(scope, str) and scope
    assert response.json == {"success": True, "scope": scope, "available": True}
    assert auth_client.get(SESSION).json == response.json
    with auth_client.session_transaction() as session:
        assert scope != session.sid
    new_login_scope = new_login.get(SESSION).json["scope"]
    with new_login.session_transaction() as session:
        session["workspace_id"] = another_workspace.id
    assert len({
        scope, new_login_scope, new_login.get(SESSION).json["scope"], other_actor.get(SESSION).json["scope"],
    }) == 4
    assert db_app.test_client().get(SESSION).status_code == 401
    with new_login.session_transaction() as session:
        session["workspace_id"] = workspace_of("other").id
    spoofed = new_login.get(SESSION)
    assert spoofed.status_code == 401 and "scope" not in spoofed.json
    provider[1].assert_not_called()


def test_starter_session_preserves_scope_on_pause_and_breakage(auth_client, db_app, enabled, provider):
    active = auth_client.get(SESSION).json
    unavailable = {**active, "available": False}
    db_app.config["SCHEDULER_ENABLED"] = False
    assert auth_client.get(SESSION).json == {**unavailable, "unavailable_reason": "scheduler_paused"}
    db_app.config["SCHEDULER_ENABLED"] = True

    workspace = workspace_of("user123")
    set_workspace_paused(db.session, workspace.id, True)
    db.session.commit()
    assert auth_client.get(SESSION).json == {**unavailable, "unavailable_reason": "workspace_paused"}
    set_workspace_paused(db.session, workspace.id, False)
    db.session.commit()
    assert auth_client.get(SESSION).json == active

    connection = workspace.spotify_connection
    connection.status = ConnectionStatus.BROKEN
    connection.broken_reason = BrokenReason.APP_REJECTED
    db.session.commit()
    assert auth_client.get(SESSION).json == {**unavailable, "unavailable_reason": "spotify_unavailable"}
    connection.credential_generation += 1
    db.session.commit()
    assert auth_client.get(SESSION).json["scope"] != active["scope"]
    disconnect_workspace(db.session, workspace.id)
    db.session.commit()
    assert auth_client.get(SESSION).json == {"success": True, "scope": None, "available": False}
    provider[1].assert_not_called()


def test_starter_session_has_no_scope_without_retained_authority(auth_client, db_app, enabled, provider):
    unconnected = _sign_in(db_app, saved_workspace(spotify_id=None))
    expected = {"success": True, "scope": None, "available": False}
    assert unconnected.get(SESSION).json == expected

    workspace = workspace_of("user123")
    workspace.user.is_active = False
    db.session.commit()
    assert auth_client.get(SESSION).json == expected

    # Even a lingering OK grant cannot disclose a scope for a withdrawn workspace.
    workspace.user.is_active = True
    db.session.add(WorkspaceControl(
        workspace_id=workspace.id, state="withdrawn", generation=0, changed_at=datetime.now(timezone.utc),
    ))
    db.session.commit()
    assert auth_client.get(SESSION).json == expected
    provider[1].assert_not_called()


def test_refreshed_offer_scope_matches_only_the_current_login(auth_client, db_app, enabled, provider):
    original = _offer(auth_client, "library")
    assert original["scope"] == auth_client.get(SESSION).json["scope"]
    new_login = _sign_in(db_app, workspace_of("user123"))
    refreshed = _offer(new_login, "library")
    assert refreshed["scope"] == new_login.get(SESSION).json["scope"]
    assert original["scope"] != refreshed["scope"]


def test_session_reports_the_combined_offer_gate_without_spotify_reads(auth_client, db_app, enabled, provider):
    assert auth_client.get("/api/session").json["setup"]["routine_starter_enabled"] is True
    db_app.config["SCHEDULER_ENABLED"] = False
    assert auth_client.get("/api/session").json["setup"]["routine_starter_enabled"] is False
    provider[1].assert_not_called()


def test_unavailable_spotify_read_is_distinct_from_no_candidates(auth_client, enabled, provider):
    api, _ = provider
    api.get_user_playlists.side_effect = SpotifyRateLimitError("try later", retry_after=10)
    response = auth_client.get(ELIGIBILITY, query_string={"surface": "library"})
    assert response.json["status"] == "unavailable"
    assert "assertion" not in response.json
    assert response.headers["Retry-After"] == "10"


def test_routines_requires_an_actually_empty_workspace_at_get_and_post(auth_client, enabled, provider):
    _, auth = provider
    _add_disabled_routine(saved_workspace("other"))
    stale = _evidence(auth_client, "routines")
    _add_disabled_routine(workspace_of("user123"))
    _evidence(auth_client, "library")
    auth.reset_mock()
    assert _offer(auth_client, "routines")["status"] == "unavailable"
    assert auth_client.post(VISIT, json=stale).status_code == 409
    auth.assert_not_called()
    assert RoutineStarterVisit.query.count() == 0


def test_valid_visits_keep_first_utc_timestamp_surface_and_generation(auth_client, enabled, provider):
    _, auth = provider
    first, second = _evidence(auth_client, "routines"), _evidence(auth_client)
    auth.reset_mock()
    before = datetime.now(timezone.utc)
    accepted = auth_client.post(VISIT, json=first)
    assert accepted.status_code == 200, accepted.json
    assert accepted.headers["Cache-Control"] == "no-store"
    replay = auth_client.post(VISIT, json=second)
    assert replay.json == accepted.json
    row = RoutineStarterVisit.query.one()
    connection = workspace_of("user123").spotify_connection
    assert row.workspace_id == connection.workspace_id
    assert (row.credential_generation, row.control_generation) == (
        connection.credential_generation, connection.control_generation,
    )
    assert before <= row.eligible_at <= datetime.now(timezone.utc)
    assert row.eligible_at.isoformat() == accepted.json["eligible_at"]
    assert row.surface == accepted.json["surface"] == "routines"
    auth.assert_not_called()


@pytest.mark.parametrize("change", ["surface", "signature", "expired", "workspace", "credential", "connection"])
def test_assertion_is_fresh_and_bound_to_this_workspace_grant_and_surface(
    change, auth_client, db_app, enabled, provider, monkeypatch,
):
    _, auth = provider
    evidence = _evidence(auth_client)
    auth.reset_mock()
    client = auth_client
    with db_app.app_context():
        workspace = workspace_of("user123")
        connection = workspace.spotify_connection
        if change == "surface":
            evidence["surface"] = "routines"
        elif change == "signature":
            evidence["assertion"]["signature"] = "0" * 64
        elif change == "expired":
            expires = evidence["assertion"]["issued_at"] + VISIT_ASSERTION_AGE_S
            monkeypatch.setattr(signed_digest.time, "time", lambda: expires + 1)
        elif change == "workspace":
            client = _sign_in(db_app, saved_workspace("other"))
        elif change == "credential":
            connection.credential_generation += 1
        elif change == "connection":
            connection.id += 10
        db.session.commit()
    response = client.post(VISIT, json=evidence)
    assert response.status_code == 409, response.json
    assert response.json["error_code"] == "starter_ineligible"
    assert RoutineStarterVisit.query.count() == 0
    auth.assert_not_called()


@pytest.mark.parametrize("change", ["scheduler", "pause", "disconnect", "control_generation"])
def test_visit_rechecks_operational_state(auth_client, db_app, enabled, provider, change):
    _, auth = provider
    evidence = _evidence(auth_client)
    auth.reset_mock()
    workspace = workspace_of("user123")
    if change == "scheduler":
        db_app.config["SCHEDULER_ENABLED"] = False
    elif change == "pause":
        set_workspace_paused(db.session, workspace.id, True)
    elif change == "disconnect":
        disconnect_workspace(db.session, workspace.id)
    else:
        workspace.spotify_connection.control_generation += 1
        db.session.add(WorkspaceControl(
            workspace_id=workspace.id, state="active", generation=1, changed_at=datetime.now(timezone.utc),
        ))
    db.session.commit()
    assert auth_client.post(VISIT, json=evidence).status_code == (401 if change == "disconnect" else 409)
    if change != "control_generation":
        assert _offer(auth_client, "library")["status"] == "unavailable"
    auth.assert_not_called()
    assert RoutineStarterVisit.query.count() == 0


def test_visit_needs_authentication_valid_input_and_csrf(auth_client, db_app, enabled, provider):
    _, auth = provider
    evidence = _evidence(auth_client)
    auth.reset_mock()
    assert db_app.test_client().post(VISIT, json=evidence).status_code == 401
    assert auth_client.post(VISIT, json={"surface": "library"}).status_code == 400
    assert auth_client.get(ELIGIBILITY, query_string={"surface": "other"}).status_code == 400
    db_app.config["WTF_CSRF_ENABLED"] = True
    assert auth_client.post(VISIT, json=evidence).status_code == 400
    assert RoutineStarterVisit.query.count() == 0
    csrf = auth_client.get("/api/session").json["csrf_token"]
    assert auth_client.post(VISIT, json=evidence, headers={"X-CSRFToken": csrf}).status_code == 200
    auth.assert_not_called()


@pytest.mark.integration
def test_two_surfaces_enroll_one_workspace_concurrently(postgres_repository, provider, monkeypatch):
    engine = postgres_repository.engine
    monkeypatch.setattr(TestConfig, "REDIS_URL", None)
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_DATABASE_URI", engine.url.render_as_string(hide_password=False))
    monkeypatch.setattr(TestConfig, "SQLALCHEMY_ENGINE_OPTIONS", {"execution_options": engine.get_execution_options()})
    app = create_app("testing")
    app.config.update(SCHEDULER_ENABLED=True)
    arrivals = Barrier(2, timeout=10)
    record = contexts.record_starter_visit

    def compete(*args):
        arrivals.wait()
        return record(*args)

    monkeypatch.setattr(contexts, "record_starter_visit", compete)
    with app.app_context():
        workspace = saved_workspace(id=20)
        first, second = _sign_in(app, workspace), _sign_in(app, workspace)
        visits = (_evidence(first), _evidence(second, "routines"))
        provider[1].reset_mock()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(client.post, VISIT, json=visit) for client, visit in zip((first, second), visits)]
            accepted, replay = [future.result(timeout=10) for future in futures]
        assert accepted.status_code == replay.status_code == 200
        assert accepted.json == replay.json
        visit = RoutineStarterVisit.query.one()
        assert visit.workspace_id == workspace.id and visit.id != workspace.id
        assert visit.surface == accepted.json["surface"]
        assert visit.eligible_at.isoformat() == accepted.json["eligible_at"]
        provider[1].assert_not_called()
        db.session.remove()
        db.engine.dispose()
