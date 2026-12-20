"""Operation admission and polling use the session and isolated queue."""

import json
from pathlib import Path

from jsonschema import Draft7Validator

from raccoon.models.db import JobExecution, db
from raccoon.services.account_closure import request_close
from tests.paths import api_path
from tests.queued_operations import run_operation
from tests.services.test_live_metadata_service import MetadataSpotify
from tests.workspaces import new_workspace, session_values, workspace_of


def check_contract(payload):
    schema = Path(__file__).resolve().parents[2] / "web/schemas/operation-context.schema.json"
    Draft7Validator(json.loads(schema.read_text())).validate(payload)


def test_operation_poll_requires_sign_in(client):
    response = client.get(api_path("/operations/1"))
    assert response.status_code == 401
    assert response.get_json()["error_code"] == "authentication_required"
    assert response.headers["Cache-Control"] == "no-store"


def test_operation_poll_is_owned_and_omits_private_storage(auth_client, db_app, monkeypatch):
    def forbidden_spotify(*args, **kwargs):
        raise AssertionError("Polling must not construct or call Spotify")

    monkeypatch.setattr("raccoon.services.AuthService.get_authenticated_api", forbidden_spotify)
    with db_app.app_context():
        workspace = workspace_of("user123")
        owned = JobExecution(
            workspace_id=workspace.id, kind="shuffle", targets=["example-playlist"], state="queued", status="queued",
            payload={"private_command": "example-payload"},
            journal={"baseline": ["private-track-order"]}, lease_owner="private-claim-token",
        )
        foreign = JobExecution(workspace_id=workspace.id + 100, kind="shuffle", state="queued", status="queued")
        legacy = JobExecution(workspace_id=workspace.id, status="success")
        db.session.add_all([owned, foreign, legacy])
        db.session.commit()
        owned_id, foreign_id, legacy_id = owned.id, foreign.id, legacy.id
    response = auth_client.get(api_path(f"/operations/{owned_id}"))
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.get_json()
    check_contract(body)
    assert body["success"] is True
    assert body["operation"]["id"] == owned_id
    assert body["operation"]["state"] == "queued"
    assert body["operation"]["started_at"] is None
    assert "private" not in response.get_data(as_text=True)
    for operation_id in (foreign_id, legacy_id, 99999):
        denied = auth_client.get(api_path(f"/operations/{operation_id}"))
        assert denied.status_code == 404
        assert denied.get_json()["success"] is False


def test_operation_poll_returns_stored_terminal_result_without_spotify(auth_client, db_app, monkeypatch):
    monkeypatch.setattr("raccoon.services.AuthService.get_authenticated_api", lambda *a: (_ for _ in ()).throw(
        AssertionError("Polling must not use Spotify")
    ))
    with db_app.app_context():
        workspace = workspace_of("user123")
        operation = JobExecution(
            workspace_id=workspace.id, kind="workshop_commit", targets=["example-playlist"], state="succeeded",
            status="success", journal={"result": {"success": True, "target_status": "applied"}},
        )
        db.session.add(operation)
        db.session.commit()
        operation_id = operation.id
    response = auth_client.get(api_path(f"/operations/{operation_id}"))
    assert response.status_code == 200
    check_contract(response.get_json())
    assert response.get_json()["operation"]["result"] == {"success": True, "target_status": "applied"}


def test_disconnected_owner_can_poll_only_sanitized_local_status(auth_client, monkeypatch):
    def forbidden_spotify(*args, **kwargs):
        raise AssertionError("Local status and refused mutations must not construct Spotify")

    monkeypatch.setattr("raccoon.routes.require_auth", forbidden_spotify)
    workspace = workspace_of("user123")
    other = new_workspace(spotify_id="foreign-user")
    db.session.add(other)
    db.session.flush()
    owned, foreign = [JobExecution(
        workspace_id=owner.id, kind="workshop_commit", state="needs_attention", status="unknown",
        targets=["private-playlist"], payload={"tracks": ["private-track"]},
        journal={"result": {"message": "private error", "playlist": "private-name"}},
    ) for owner in (workspace, other)]
    db.session.add_all([owned, foreign])
    db.session.commit()
    owner_id = workspace.user_id
    path = api_path(f"/operations/{owned.id}")
    unavailable = auth_client.get(path + "/restore-context")
    assert unavailable.status_code == 409
    assert unavailable.json["error_code"] == "operation_not_restorable"

    assert auth_client.post(api_path("/account/disconnect"), json={}).status_code == 200
    # Disconnect used a separate session. Reload the grant from committed storage.
    db.session.expire_all()
    session = auth_client.get(api_path("/session"))
    assert session.status_code == 200
    assert session.json["signed_in"] is True
    assert session.json["user"]["id"] == str(owner_id)
    assert session.json["setup"]["spotify_connected"] is False

    response = auth_client.get(path)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    check_contract(response.json)
    status = response.json["operation"]
    assert status["id"] == owned.id and status["state"] == "needs_attention"
    assert status["targets"] == []
    assert status["result"]["target_status"] == "unknown"
    assert status["result"]["message"] == "Outcome unknown."
    assert status["recovery"] == {"available": False, "action": None, "reason": None}
    assert "private" not in response.get_data(as_text=True)
    assert auth_client.get(api_path(f"/operations/{foreign.id}")).status_code == 404
    for refused in (auth_client.get(path + "/restore-context"), auth_client.post(path + "/restore", json={})):
        assert refused.status_code == 401
        assert refused.json["error_code"] == "spotify_not_connected"
    assert JobExecution.query.count() == 2

    request_close(db.session, owner_id, None)
    db.session.commit()
    assert auth_client.get(path).status_code == 401


def test_outstanding_cap_is_per_user_and_releases_capacity_on_completion(auth_client, db_app, sample_token):
    second = new_workspace(spotify_id="second-user")
    db.session.add(second)
    db.session.commit()
    other_client = db_app.test_client()
    with other_client.session_transaction() as session:
        session.update(session_values(second))

    def submit(client, target, key, *, public=True):
        return client.post(api_path(f"/playlist/{target}/toggle-visibility"),
                           headers={"Idempotency-Key": key}, json={"public": public})

    accepted = [submit(auth_client, f"playlist{i}", f"key-{i}") for i in range(5)]
    assert all(response.status_code == 202 for response in accepted), [response.json for response in accepted]
    first_id = accepted[0].get_json()["operation_id"]
    blocked = submit(auth_client, "overflow", "overflow")
    assert blocked.status_code == 429
    error = blocked.get_json()
    assert error["error_code"] == "outstanding_operation_limit"
    assert error["retryable"] is True
    assert "wait" in error["message"].lower() and "finish" in error["message"].lower()
    assert "operation_id" not in error and "Location" not in blocked.headers
    assert JobExecution.query.count() == 5

    replay = submit(auth_client, "playlist0", "key-0")
    assert replay.status_code == 202 and replay.get_json()["operation_id"] == first_id
    conflict = submit(auth_client, "playlist0", "key-0", public=False)
    assert conflict.status_code == 409 and conflict.get_json()["error_code"] == "request_key_conflict"

    other = submit(other_client, "otherplaylist", "key-0")
    assert other.status_code == 202
    other_spotify = MetadataSpotify()
    other_spotify.owner = "second-user"
    other_result = run_operation(other_client, other_spotify, other.get_json()["operation_id"], other)
    assert other_result.operation["state"] == "succeeded"
    assert other_spotify.public is True
    assert submit(auth_client, "overflow", "overflow").status_code == 429

    first_spotify = MetadataSpotify()
    assert run_operation(auth_client, first_spotify, first_id, accepted[0]).operation["state"] == "succeeded"
    assert first_spotify.public is True
    retry = submit(auth_client, "overflow", "overflow")
    assert retry.status_code == 202 and retry.get_json()["operation_id"] != first_id
    terminal_replay = submit(auth_client, "playlist0", "key-0")
    assert terminal_replay.status_code == 202 and terminal_replay.get_json()["operation_id"] == first_id
    assert JobExecution.query.count() == 7
