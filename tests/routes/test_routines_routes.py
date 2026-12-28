"""HTTP boundary for the reviewed routine API."""

from unittest.mock import patch

import pytest

from raccoon.models.db import ActivityLog, BlockingIncidentAlert, JobExecution, RoutineActivationReceipt, Schedule, db
from raccoon.services import playlist_setup_service as setup_service
from raccoon.services.routine_policy import RoutinePolicyError
from raccoon.services.schedule_utils import schedule_revision
from raccoon.services.scheduler_service import ScheduleBusyError, SchedulerService
from raccoon.spotify.exceptions import (
    SpotifyAppRejected,
    SpotifyForbiddenError,
    SpotifyGrantRevoked,
    SpotifyQuotaExceededError,
    SpotifyRateLimitError,
    SpotifyReadRejectedError,
    SpotifyReadTransientError,
    SpotifyUserNotAllowed,
)
from tests.busy_workspace import assert_busy_answer, busy_workspace, over_the_wire
from tests.paths import api_path
from tests.playlist_setup_fixtures import SetupSpotify, add_pair, add_routine
from tests.routes.live_review_helpers import reviewed_delete, reviewed_run
from tests.services.test_routine_graph_activation import accept, graph_args, saved
from tests.workspaces import workspace_of

BASE = "/playlist/target/routines"


@pytest.fixture
def api():
    return SetupSpotify()


@pytest.fixture
def workspace(auth_client):
    return workspace_of("user123")


def test_context_and_review_are_read_only(auth_client, workspace, api):
    with patch("raccoon.routes.require_auth", return_value=api):
        context = auth_client.get(api_path(f"{BASE}/context"))
        review = auth_client.post(api_path(f"{BASE}/review"), json={
            "request_key": "review-1",
            "definition": {
                "job_type": "shuffle", "algorithm_name": "BasicShuffle",
                "timing": {"kind": "weekly", "weekday": "mon", "time": "09:00", "timezone": "UTC"},
            },
        })
    assert context.status_code == review.status_code == 200
    assert context.headers["Cache-Control"] == review.headers["Cache-Control"] == "no-store"
    body = review.get_json()
    assert body["definition"]["schedule_value"] == "0 9 * * mon"
    assert body["resource_scope"]["target_id"] == "target"
    assert Schedule.query.count() == RoutineActivationReceipt.query.count() == ActivityLog.query.count() == 0
    assert api.writes == []


def test_approved_graph_changes_invalidate_delete_even_without_a_routine_edit(auth_client, workspace, api):
    anchor, child = (saved(workspace, target) for target in ("target", "arc1"))
    review = reviewed_delete(anchor)
    path = api_path(f"/schedules/{anchor.id}")
    accept(workspace, graph_args((1, [], None), (2, [1], None)), {1: anchor.id, 2: child.id})
    db.session.commit()
    assert schedule_revision(anchor) == review["expected_revision"]
    with patch("raccoon.routes.require_auth", return_value=api):
        assert auth_client.delete(path, json=review).status_code == 409
        fresh = reviewed_delete(anchor)
        for value in (1, "true", None, False):
            assert auth_client.delete(path, json={**fresh, "confirmed": value}).status_code == 409
        with patch("raccoon.services.signed_digest.time.time", return_value=fresh["intent"]["issued_at"] + 601):
            assert auth_client.delete(path, json=fresh).status_code == 409
        assert db.session.get(Schedule, anchor.id)
        sibling = reviewed_delete(child)
        assert auth_client.delete(path, json=fresh).status_code == 200
        assert auth_client.delete(path, json=fresh).status_code == 200
        assert auth_client.delete(api_path(f"/schedules/{child.id}"), json=sibling).status_code == 409
    assert len([log for log in ActivityLog.query.all() if log.description == f"Deleted schedule {anchor.id}"]) == 1
    assert not api.writes


def test_graph_linked_members_cannot_run_manually(auth_client, workspace, api):
    anchor, child, root = (saved(workspace, target) for target in ("target", "arc1", "arc2"))
    bindings = {1: anchor.id, 2: child.id, 3: root.id}
    accept(workspace, graph_args((1, [], None), (2, [1], None), (3, [], None)), bindings)
    db.session.commit()
    with patch("raccoon.routes.require_auth", return_value=api):
        for node in (2, 3):
            path = api_path(f"/schedules/{bindings[node]}")
            context = auth_client.get(f"{path}/run-context")
            assert context.status_code == 409
            assert context.json["operation"]["error_code"] == "routine_graph_linked"
            run = auth_client.post(f"{path}/run")
            assert run.status_code == 409
            assert run.json["error_code"] == "routine_graph_linked"
        assert JobExecution.query.count() == 0
        path = api_path(f"/schedules/{bindings[1]}/run")
        assert auth_client.post(path).status_code == 409
        assert auth_client.post(path, json=reviewed_run(auth_client, bindings[1])).status_code == 202


def test_graph_members_cannot_change_definition_but_can_pause_resume_and_delete(auth_client, workspace, api):
    anchor, child = (saved(workspace, target) for target in ("target", "arc1"))
    bindings = {1: anchor.id, 2: child.id}
    review_request = {
        "request_key": "graph-definition-edit",
        "schedule_id": anchor.id,
        "expected_revision": schedule_revision(anchor),
        "definition": {"timing": {"kind": "interval", "interval": "weekly"}},
    }
    with patch("raccoon.routes.require_auth", return_value=api):
        reviewed = auth_client.post(api_path(f"{BASE}/review"), json=review_request)
        assert reviewed.status_code == 200, reviewed.json
        activation = {**review_request, **{
            key: reviewed.json[key] for key in ("definition", "intent", "dependency_revision")
        }}
        accept(workspace, graph_args((1, [], None), (2, [1], None)), bindings)
        db.session.commit()

        refused = auth_client.post(api_path(f"{BASE}/activate"), json=activation)
        assert refused.status_code == 409
        assert refused.json["error_code"] == "routine_graph_member"
        for schedule in (anchor, child):
            response = auth_client.post(
                api_path(f"/playlist/{schedule.target_playlist_id}/routines/review"),
                json={**review_request, "schedule_id": schedule.id, "expected_revision": schedule_revision(schedule)},
            )
            assert response.status_code == 409
            assert response.json["error_code"] == "routine_graph_member"
            with pytest.raises(RoutinePolicyError, match="definition can only change"):
                SchedulerService.update_schedule(schedule.id, workspace.id, schedule_value="weekly")
            assert schedule.schedule_value == "daily"
        with pytest.raises(RoutinePolicyError, match="definition can only change"):
            SchedulerService.update_schedule(child.id, workspace.id, target_playlist_id="")
        assert child.target_playlist_id == "arc1"
        assert RoutineActivationReceipt.query.count() == 0

        for enabled in (False, True):
            response = auth_client.put(api_path(f"/routines/{child.id}/state"), json={
                "desired_enabled": enabled, "expected_revision": schedule_revision(child),
            })
            assert response.status_code == 200, response.json
            assert response.json["schedule"]["is_enabled"] is enabled
        path = api_path(f"/schedules/{child.id}")
        delete = reviewed_delete(child)
        assert auth_client.delete(path, json=delete).status_code == 200
        assert auth_client.delete(path, json=delete).status_code == 200
        assert db.session.get(Schedule, bindings[2]) is None


@pytest.mark.parametrize("path,method", [
    (api_path(f"{BASE}/context"), "get"), (api_path(f"{BASE}/review"), "post"),
    (api_path(f"{BASE}/activate"), "post"), (api_path("/routines/1/state"), "put"),
])
def test_signed_out_requests_are_refused(db_app, path, method):
    with db_app.test_client() as client:
        response = getattr(client, method)(path, json={})
    assert response.status_code == 401
    assert response.headers["Cache-Control"] == "no-store"


def test_wire_contract_rejects_unknown_and_untyped_values(auth_client, api):
    with patch("raccoon.routes.require_auth", return_value=api):
        extra = auth_client.post(api_path(f"{BASE}/review"), json={
            "request_key": "one", "definition": {"job_type": "shuffle", "algorithm_name": "BasicShuffle",
                                                    "timing": {"kind": "interval", "interval": "daily"}},
            "unreviewed_switch": True,
        })
        untyped = auth_client.put(
            api_path("/routines/1/state"), json={"desired_enabled": "false", "expected_revision": "a" * 64},
        )
    assert extra.status_code == untyped.status_code == 400
    assert extra.get_json()["field_errors"][0]["path"] == "unreviewed_switch"
    assert untyped.get_json()["field_errors"][0]["path"] == "desired_enabled"


def test_context_and_review_each_use_one_setup_snapshot(auth_client, api):
    with patch("raccoon.routes.require_auth", return_value=api), patch.object(
        setup_service, "read_state", wraps=setup_service.read_state
    ) as read_state:
        context = auth_client.get(api_path(f"{BASE}/context"))
        assert context.status_code == 200, context.get_json()
        assert read_state.call_count == 1
        read_state.reset_mock()
        review = auth_client.post(api_path(f"{BASE}/review"), json={
            "request_key": "same-snapshot",
            "definition": {"job_type": "shuffle", "algorithm_name": "BasicShuffle",
                           "timing": {"kind": "interval", "interval": "daily"}},
        })
        assert review.status_code == 200, review.get_json()
        assert read_state.call_count == 1
        assert review.get_json()["dependency_revision"] == context.get_json()["dependency_revision"]


@pytest.mark.parametrize("target,status,code", [
    ("missing", 404, "playlist_not_found"),
    ("foreign", 403, "access_denied"),
])
def test_target_errors_match_setup(auth_client, api, target, status, code):
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.get(api_path(f"/playlist/{target}/routines/context"))
    assert response.status_code == status
    assert response.get_json()["error_code"] == code


@pytest.mark.parametrize("phase", ["context", "review", "activate", "enable"])
@pytest.mark.parametrize("playlist_id", ["target", "arc1"], ids=["target", "linked-archive"])
@pytest.mark.parametrize(("failure", "status", "code", "incident"), [
    (SpotifyUserNotAllowed, 401, "spotify_app_broken", "spotify_unavailable"),
    (SpotifyAppRejected, 401, "spotify_app_broken", "spotify_unavailable"),
    (SpotifyGrantRevoked, 401, "spotify_not_connected", None),
    (SpotifyReadRejectedError, 400, "invalid_request", None),
    (SpotifyRateLimitError, 429, "rate_limited", None),
    (SpotifyQuotaExceededError, 429, "rate_limited", "spotify_unavailable"),
    (SpotifyReadTransientError, 503, "prerequisites_unavailable", "spotify_unavailable"),
])
def test_routine_playlist_reads_classify_failures_before_changing_state(
    auth_client, workspace, api, raccoon_logs, phase, playlist_id, failure, status, code, incident,
):
    add_pair(workspace)
    params = {"target_size": 100}
    request = {
        "request_key": "archive-review",
        "definition": {"job_type": "rotate", "algorithm_params": params, "timing": _TIMING},
    }
    with patch("raccoon.routes.require_auth", return_value=api):
        if phase == "enable":
            routine = add_routine(workspace, "rotate", params=params, enabled=False)
            request = {"desired_enabled": True, "expected_revision": schedule_revision(routine)}
        elif phase == "activate":
            review = auth_client.post(api_path(f"{BASE}/review"), json=request)
            assert review.status_code == 200, review.json
            request.update({key: review.json[key] for key in ("definition", "intent", "dependency_revision")})
        api.calls.clear()
        api.read_failures[playlist_id] = failure("fixture Spotify failure")

        if phase == "context":
            response = auth_client.get(api_path(f"{BASE}/context"))
        elif phase == "enable":
            response = auth_client.put(api_path(f"/routines/{routine.id}/state"), json=request)
        else:
            response = auth_client.post(api_path(f"{BASE}/{phase}"), json=request)

    assert ("get_playlist_summary", playlist_id) in api.calls
    assert (response.status_code, response.json["error_code"]) == (status, code)
    line = f"Routine playlist check failed ({failure.__name__})"
    assert raccoon_logs.messages.count(line) == int(code == "prerequisites_unavailable")
    assert list(db.session.scalars(db.select(BlockingIncidentAlert.incident_code))) == ([incident] if incident else [])
    assert RoutineActivationReceipt.query.count() == ActivityLog.query.count() == 0
    assert Schedule.query.filter_by(is_enabled=True).count() == 0
    assert api.writes == []


def test_an_inaccessible_archive_leaves_other_routine_capabilities_available(auth_client, workspace, api):
    add_pair(workspace)
    api.read_failures["arc1"] = SpotifyForbiddenError("archive access refused")
    with patch("raccoon.routes.require_auth", return_value=api):
        response = auth_client.get(api_path(f"{BASE}/context"))

    assert response.status_code == 200
    assert response.json["capabilities"]["rotate"]["available"] is False
    assert response.json["capabilities"]["shuffle"]["available"] is True
    assert BlockingIncidentAlert.query.count() == 0


def test_a_busy_workspace_checking_the_target_gets_the_shared_busy_answer(auth_client, api, monkeypatch):
    monkeypatch.setattr(api, "get_playlist_summary", over_the_wire(api.get_playlist_summary))
    with patch("raccoon.routes.require_auth", return_value=api), busy_workspace():
        response = auth_client.get(api_path(f"{BASE}/context"))
    assert_busy_answer(response)


@pytest.mark.parametrize("method,path,body,service_method", [
    ("delete", api_path("/schedules/1"),
     {"expected_revision": "0" * 64, "intent": {}, "confirmed": True}, "delete_schedule"),
])
def test_delete_schedule_busy_reply(auth_client, api, method, path, body, service_method):
    with patch("raccoon.routes.require_auth", return_value=api), patch.object(
        SchedulerService, service_method, side_effect=ScheduleBusyError("A routine is using this playlist. Try again.")
    ):
        response = getattr(auth_client, method)(path, json=body)
    assert response.status_code == 409
    assert response.get_json()["error_code"] == "playlist_busy"


# --- JSON object size bounds ------------------------------------------------

_TIMING = {"kind": "interval", "interval": "daily"}
_DEFINITION = {"job_type": "shuffle", "algorithm_name": "BasicShuffle", "timing": _TIMING}


def _blob(size):
    """A JSON object whose compact serialization is exactly ``size`` bytes."""
    return {"k": "x" * (size - 8)}


def _bounded_body(field, size):
    """A routine review or activate body with ``field`` set to a ``size``-byte object."""
    if field == "definition.algorithm_params":
        return "review", {"request_key": "k", "definition": {**_DEFINITION, "algorithm_params": _blob(size)}}
    if field == "definition.timing":
        return "review", {"request_key": "k", "definition": {**_DEFINITION, "timing": _blob(size)}}
    activate = {"request_key": "k", "definition": _DEFINITION, "intent": {}, "dependency_revision": "a" * 64}
    return "activate", {**activate, field: _blob(size)}


_BOUNDED_FIELDS = ["definition.algorithm_params", "definition.timing", "definition", "intent"]


@pytest.mark.parametrize("field", _BOUNDED_FIELDS)
def test_routine_object_over_16384_bytes_is_refused_before_service_or_spotify(auth_client, field):
    route, body = _bounded_body(field, 16_385)
    with (
        patch("raccoon.routes.require_auth", autospec=True) as spotify,
        patch(f"raccoon.routes.routines.RoutineActivationService.{route}", autospec=True) as service,
    ):
        response = auth_client.post(api_path(f"{BASE}/{route}"), json=body)
    assert response.status_code == 400 and response.json["error_code"] == "invalid_request"
    error, = response.json["field_errors"]
    assert error["path"] == field and "16,384 bytes" in error["message"]
    spotify.assert_not_called()
    service.assert_not_called()


@pytest.mark.parametrize("field", _BOUNDED_FIELDS)
def test_routine_object_at_16384_bytes_reaches_service_intact(auth_client, api, field):
    route, body = _bounded_body(field, 16_384)
    with patch("raccoon.routes.require_auth", return_value=api), patch(
        f"raccoon.routes.routines.RoutineActivationService.{route}", autospec=True,
        return_value=({"success": True}, 200),
    ) as service:
        response = auth_client.post(api_path(f"{BASE}/{route}"), json=body)
    assert response.status_code == 200
    assert service.call_args.args[-1] == body


@pytest.mark.parametrize("field", _BOUNDED_FIELDS)
@pytest.mark.parametrize("omit", [True, False], ids=["omitted", "empty"])
def test_routine_object_defaults_and_required_fields(auth_client, api, field, omit):
    route, body = _bounded_body(field, 8)
    parts = field.split(".")
    container = body["definition"] if len(parts) == 2 else body
    if omit:
        del container[parts[-1]]
    else:
        container[parts[-1]] = {}
    with patch("raccoon.routes.require_auth", return_value=api), patch(
        f"raccoon.routes.routines.RoutineActivationService.{route}", autospec=True,
        return_value=({"success": True}, 200),
    ) as service:
        response = auth_client.post(api_path(f"{BASE}/{route}"), json=body)
    if omit and route == "activate":
        assert response.status_code == 400 and response.json["field_errors"][0]["path"] == field
        service.assert_not_called()
    else:
        assert response.status_code == 200
        assert service.call_args.args[-1] == body
