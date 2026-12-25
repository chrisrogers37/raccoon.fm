"""Durable recovery of the exact source work approved at target admission."""

from copy import deepcopy

import pytest
from sqlalchemy.orm import Session

from raccoon.models.db import JobExecution, Workspace, db
from raccoon.services.workshop_recovery import capture_source_plan, pending_source_save
from tests.mutable_spotify import uri
from tests.paths import api_path
from tests.routes.test_mcp_writes import worker as worker
from tests.services.operations.test_repository import postgres_repository as postgres_repository
from tests.workspaces import new_workspace


def _plan():
    return {
        "baseline_track_uris": [uri(1), uri(2)], "track_uris": [uri(2)],
        "sources": [1], "baseline_added_at": [None, None], "reviewed_mode": "remove",
        "source_plan": {"steps": [{
            "key": "child", "kind": "archive_append", "source_name": "Archive",
            "body": {"source_playlist_id": "archive", "track_uris": [uri(1)], "baseline_track_uris": []},
        }]},
    }


def _post(client, body):
    return client.post(api_path("/workshop/target/commit"), json=body, headers={"Idempotency-Key": "parent"})


def test_recover_only_owned_source_work_in_order(auth_client, worker):
    worker["workshop_review_version"] = 1
    body = _plan()
    accepted = _post(auth_client, body)
    assert accepted.status_code == 202, accepted.json
    assert _post(auth_client, body).json["operation_id"] == accepted.json["operation_id"]
    changed = deepcopy(body)
    changed["source_plan"]["steps"][0]["key"] = "other"
    assert _post(auth_client, changed).status_code == 409

    row = db.session.get(JobExecution, accepted.json["operation_id"])
    owner = db.session.get(Workspace, row.workspace_id)
    assert pending_source_save(db.session, owner, "other", []) is None
    pending = pending_source_save(db.session, owner, "target", [uri(2)])
    assert pending["operation"]["state"] == "queued"
    assert pending["key"] == "parent"
    assert pending["children"] == []
    assert pending["tasks"][0]["key"] == "child"
    assert pending["tasks"][0]["body"] == {
        **body["source_plan"]["steps"][0]["body"], "target_track_uris": [uri(2)],
    }
    assert "payload" not in pending["operation"]
    row.state = row.status = "succeeded"
    row.journal = {"result": {"success": True, "target_status": "saved", "saved_track_uris": [uri(2)]}}
    db.session.flush()
    assert pending_source_save(db.session, owner, "target", [uri(2)])["operation"]["result"]["target_status"] == "saved"
    child = JobExecution(
        workspace_id=owner.id, request_key="child", kind="workshop_archive_append",
        state="running", status="running", targets=["target", "archive"],
        payload={"intent": {"playlist_id": "target", **pending["tasks"][0]["body"]}}, journal={},
    )
    db.session.add(child)
    db.session.flush()
    resumed = pending_source_save(db.session, owner, "target", [uri(2)])
    assert resumed["children"][0]["operation"]["id"] == child.id
    child.state = child.status = "failed"
    child.journal = {"result": {"success": False, "status": "failed"}}
    retry = JobExecution(
        workspace_id=owner.id, request_key="retry", kind=child.kind, state="succeeded", status="succeeded",
        targets=child.targets, payload={"intent": dict(child.payload["intent"], workshop_parent_key="unrelated")},
        journal={"result": {"success": True, "status": "complete"}},
    )
    db.session.add(retry)
    db.session.flush()
    assert pending_source_save(db.session, owner, "target", [uri(2)])["children"][0]["operation"]["id"] == child.id
    retry.payload = {"intent": dict(child.payload["intent"], workshop_parent_key="parent")}
    db.session.flush()
    assert pending_source_save(db.session, owner, "target", [uri(2)]) is None


def test_reject_duplicate_keys_and_unbound_removal_before_enqueue(auth_client):
    body = _plan()
    first = body["source_plan"]["steps"][0]
    first["key"] = "parent"
    assert _post(auth_client, body).status_code == 400
    first.update(key="child", kind="archive_restore")
    assert _post(auth_client, body).status_code == 400
    assert not JobExecution.query.filter_by(request_key="parent").count()


@pytest.mark.integration
def test_postgres_restore_dependency_and_account_isolation(postgres_repository):
    with Session(postgres_repository.engine) as storage, storage.begin():
        owner = new_workspace(spotify_id="account1")
        other = new_workspace(spotify_id="account2")
        storage.add_all([owner, other])
        storage.flush()
        body = _plan()
        body["track_uris"].append(uri(3))
        plan = body.pop("source_plan")
        plan["steps"].insert(0, {
            "key": "restore", "kind": "archive_restore", "source_name": "Archive",
            "body": {
                "source_playlist_id": "archive", "track_uris": [uri(3)],
                "source_review": {"snapshot_id": "version1", "track_uris": [uri(3)]},
            },
        })
        body["source_plan"] = capture_source_plan(
            plan, "target", body["track_uris"], "parent", owner.spotify_connection,
        )
        row = JobExecution(
            workspace_id=owner.id, request_key="parent", kind="workshop_commit", state="running", status="running",
            targets=["target"], payload={"intent": body}, journal={},
        )
        storage.add(row)
        storage.flush()
        assert pending_source_save(storage, other, "target", []) is None
        receipt = pending_source_save(storage, owner, "target", [])
        assert receipt["operation"]["id"] == row.id
        assert receipt["tasks"][1]["dependsOn"] == ["restore"]
        assert receipt["tasks"][0]["body"]["source_review"]["snapshot_id"] == "version1"
        owner.spotify_connection.spotify_id = "replacement"
        assert pending_source_save(storage, owner, "target", []) is None
