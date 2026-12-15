"""Exercise one staged Workshop order over all three local harness transports."""

import json
import sys

import pytest

from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_agent_writes import connection as connection
from tests.e2e.test_owner_run_now import owner_cli as owner_cli
from tests.e2e.test_queued_routine_operations import _execution, _executions
from tests.routes.test_owner_routines import Terminal


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_reviewed_workshop_move_keeps_one_target_execution(
    alice, fake, connection, owner_cli, monkeypatch, surface, record_property,
):
    call, _ = connection
    before, previous = fake.uris(TARGET), _executions()
    assert len(before) >= 3 and before[0] != before[2]
    url = f"https://open.spotify.com/playlist/{TARGET}"
    ref = call("resolve_playlist", url=url)["playlist_ref"]
    local = owner_cli("playlist", "resolve", "--url", url)["playlist_ref"]
    edits = [{"op": "move", "position": 3, "to": 1}]
    workshop = call("get_workshop", playlist_ref=ref)
    draft = call("stage_draft", playlist_ref=ref, expected_revision=workshop["revision"], edits=edits)
    review = call("preview_workshop_commit", draft_ref=draft["draft_ref"], expected_revision=draft["revision"])
    base = owner_cli("workshop", "get", "--playlist-ref", local)
    selected = owner_cli("draft", "stage", "--playlist-ref", local, "--expected-revision", base["revision"],
                         "--edits", json.dumps(edits))
    preview = owner_cli("workshop", "commit", "--draft-ref", selected["draft_ref"],
                        "--expected-revision", selected["revision"])
    indices = [2, 0, 1, *range(3, len(before))]
    expected = [before[index] for index in indices]
    assert preview["position_mapping"] == review["position_mapping"] == [index + 1 for index in indices]
    assert fake.uris(TARGET) == before and _executions() == previous
    receipt = None
    current = alice.ok("get", f"/api/workshop/{TARGET}/current-state")
    assert current["current_track_uris"] == before
    dates = [row["added_at"] for row in current["current_tracks"]]
    assert all(dates)
    if surface == "web":
        body = {"baseline_track_uris": before, "track_uris": expected, "sources": indices, "baseline_added_at": dates}
        headers = {"Idempotency-Key": "one-reviewed-workshop-move"}
        path = f"/api/workshop/{TARGET}/commit"
        first = alice.post(path, json=body, headers=headers)
        duplicate = alice.post(path, json=body, headers=headers)
        assert first.status_code == duplicate.status_code == 202
        assert first.json()["operation_id"] == duplicate.json()["operation_id"]
    elif surface == "mcp":
        decision = {"preview_ref": review["preview_ref"], "confirmed": True}
        receipt = call("apply_preview", **decision)
        assert call("apply_preview", **decision) == receipt
    else:
        action = ("preview", "apply", "--preview-ref", preview["preview_ref"])
        with monkeypatch.context() as streams:
            streams.setattr(sys, "stdin", Terminal("yes\n"))
            streams.setattr(sys, "stderr", Terminal())
            receipt = owner_cli(*action, expected=6)
        assert owner_cli(*action, expected=6) == receipt
    operation_id, = _executions().keys() - previous.keys()
    settled = alice.wait_operation(f"/api/operations/{operation_id}", operation_id)
    assert settled["state"] == "succeeded" and fake.uris(TARGET) == expected
    assert _execution(operation_id, previous)["kind"] == "workshop_commit"
    current = alice.ok("get", f"/api/workshop/{TARGET}/current-state")
    assert current["current_track_uris"] == expected
    assert [row["added_at"] for row in current["current_tracks"]] == [dates[i] for i in indices]
    if surface == "web":
        assert first.json()["operation_id"] == operation_id
        # The browser receipt uses an integer ID. Resolve its public run reference through Activity.
        refs = {item["run_ref"] for item in call("list_activity")["items"] if item["run_ref"]}
        run, = [ref for ref in refs if alice.ok("get", f"/activity/runs/{ref}")["operation"]["id"] == operation_id]
    else:
        run = receipt["run_ref"]
        assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
    status = call("get_run", run_ref=run)
    assert status == owner_cli("operation", "get", "--run-ref", run)
    assert status == alice.ok("post", "/owner/web/v1/operations/get", json={"run_ref": run})["data"]
    assert status["effect"] == "target_verified" and call("list_cleanup", run_ref=run)["items"] == []
    record_property("owner.W13", "verified_effect")
