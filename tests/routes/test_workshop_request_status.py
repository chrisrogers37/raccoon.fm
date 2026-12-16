"""Read the exact original Workshop admission without running a write."""

import hashlib
import json
from copy import deepcopy

import pytest

from shuffify.models.db import JobExecution, db
from shuffify.services.operations.repository import OperationRepository
from tests.routes.test_mcp_writes import worker as worker
from tests.routes.test_workshop_recovery import _plan
from tests.workspaces import saved_workspace, session_values, workspace_of

KEY = "original-save"


def _headers(wire, key=KEY):
    return {
        "Idempotency-Key": key,
        "X-Workshop-Request-Digest": hashlib.sha256(wire).hexdigest(),
    }


def _status(client, wire, key=KEY, target="target"):
    return client.get(
        f"/api/workshop/{target}/request-status?kind=workshop_commit",
        headers=_headers(wire, key),
    )


def _post(client, wire):
    return client.post(
        "/api/workshop/target/commit",
        headers={"Idempotency-Key": KEY},
        data=wire,
        content_type="application/json",
    )


def _assert_unresolved(response):
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json == {"success": True, "status": "unresolved"}


@pytest.fixture(autouse=True)
def forbid_provider(monkeypatch, worker):
    worker["workshop_review_version"] = 1

    def forbidden(*_args, **_kwargs):
        pytest.fail("Request status and admission must not contact a provider")

    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr("shuffify.spotify.api.SpotifyAPI.__init__", forbidden)


@pytest.mark.parametrize("linked", [False, True])
def test_status_binds_the_original_wire_bytes_and_keeps_replay_compatible(auth_client, monkeypatch, linked):
    body = _plan()
    if not linked:
        del body["source_plan"]
    original = json.dumps(body, separators=(",", ":")).encode()
    equivalent = json.dumps(body, indent=2, sort_keys=True).encode()

    _assert_unresolved(_status(auth_client, original))
    accepted = _post(auth_client, original)
    assert accepted.status_code == 202, accepted.json
    operation_id = accepted.json["operation_id"]
    frozen_payload = deepcopy(db.session.get(JobExecution, operation_id).payload)

    replay = _post(auth_client, equivalent)
    assert replay.status_code == 202
    assert replay.json["operation_id"] == operation_id
    db.session.expire_all()
    assert db.session.get(JobExecution, operation_id).payload == frozen_payload

    def forbidden(*_args, **_kwargs):
        pytest.fail("A status lookup must not enter admission")

    monkeypatch.setattr(OperationRepository, "enqueue", forbidden)
    response = _status(auth_client, original)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json == {"success": True, "status": "accepted", "state": "queued",
                             "operation_id": operation_id}
    _assert_unresolved(_status(auth_client, equivalent))
    _assert_unresolved(_status(auth_client, original, key="different-save"))
    _assert_unresolved(_status(auth_client, original, target="different"))
    assert JobExecution.query.count() == 1


@pytest.mark.parametrize("generation", ["control_generation", "credential_generation"])
def test_changed_connection_generation_hides_old_admission(auth_client, generation):
    wire = json.dumps(_plan()).encode()
    assert _post(auth_client, wire).status_code == 202
    workspace = workspace_of("user123")
    connection = workspace.spotify_connection
    setattr(connection, generation, getattr(connection, generation) + 1)
    db.session.commit()
    with auth_client.session_transaction() as session:
        session.update(session_values(workspace))
    _assert_unresolved(_status(auth_client, wire))


def test_foreign_workspace_cannot_read_matching_proof(auth_client):
    wire = json.dumps(_plan()).encode()
    assert _post(auth_client, wire).status_code == 202
    other = saved_workspace("other-listener")
    with auth_client.session_transaction() as session:
        session.clear()
        session.update(session_values(other))
    _assert_unresolved(_status(auth_client, wire))


@pytest.mark.parametrize("kind", ["workshop_commit", "shuffle"])
def test_existing_unproven_row_is_unresolved(auth_client, kind):
    workspace_id = workspace_of("user123").id
    OperationRepository().enqueue(
        kind=kind, workspace_id=workspace_id, request_key=KEY, targets=["target"], payload={},
    )
    _assert_unresolved(_status(auth_client, json.dumps(_plan()).encode()))


@pytest.mark.parametrize(
    ("query", "overrides"),
    [
        ("", {}),
        ("?kind=shuffle", {}),
        ("?kind=workshop_commit", {"Idempotency-Key": ""}),
        ("?kind=workshop_commit", {"X-Workshop-Request-Digest": "A" * 64}),
        ("?kind=workshop_commit", {"X-Workshop-Request-Digest": "0" * 63}),
    ],
)
def test_status_rejects_invalid_inputs(auth_client, query, overrides):
    response = auth_client.get(
        "/api/workshop/target/request-status" + query,
        headers={**_headers(b"{}"), **overrides},
    )
    assert response.status_code == 400
    assert "operation_id" not in response.json


def test_status_requires_sign_in(db_app):
    response = _status(db_app.test_client(), b"{}")
    assert response.status_code == 401
    assert "operation_id" not in response.json


def test_read_error_leaves_the_save_unresolved(auth_client, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def unavailable(*_args, **_kwargs):
        raise OperationalError(None, None, RuntimeError("internal database details"))

    monkeypatch.setattr("shuffify.routes.workshop.lookup_request_status", unavailable)
    response = _status(auth_client, b"{}")
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json == {"success": True, "status": "unresolved"}


def test_unkeyed_workshop_save_still_admits_without_request_proof(auth_client):
    body = _plan()
    del body["source_plan"]
    response = auth_client.post("/api/workshop/target/commit", json=body)

    assert response.status_code == 202
    row = db.session.get(JobExecution, response.json["operation_id"])
    assert row.request_key is None
    assert "workshop_request_proof" not in row.payload
