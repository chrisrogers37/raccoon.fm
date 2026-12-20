"""Exercise one staged Workshop order over all three local harness transports."""

import json
import sys

import pytest

from tests.e2e.test_agent_writes import TARGET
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


@pytest.mark.parametrize("surface", ["web", "cli", "mcp"])
def test_shared_named_draft_lifecycle(alice, fake, connection, owner_cli, monkeypatch, surface, record_property):
    """One writer at a time. Check every saved revision through the other two readers."""
    from hashlib import sha256

    call, _ = connection
    before, previous = fake.uris(TARGET), _executions()
    current = alice.ok("get", f"/workshop/{TARGET}/current-state")
    dates = [row["added_at"] for row in current["current_tracks"]]
    assert len(before) >= 3 and all(dates) and len(set(zip(before, dates, strict=True))) == len(before)
    sources = [2, 0, 1, *range(3, len(before))]
    order = [before[i] for i in sources]
    baseline = list(zip(before, dates, strict=True))
    payload = json.dumps([1, TARGET, baseline, order, sources, None], separators=(",", ":"))
    mapping = {"version": 1, "baseline_count": len(before), "sources": sources, "snapshot_id": None,
               "fingerprint": sha256(payload.encode()).hexdigest()}
    web = f"/workshop/{TARGET}/sessions"
    url = f"https://open.spotify.com/playlist/{TARGET}"
    cli_ref = owner_cli("playlist", "resolve", "--url", url)["playlist_ref"]
    mcp_ref = call("resolve_playlist", url=url)["playlist_ref"]

    def confirm(verb, tool, **values):
        if surface == "cli":
            flags = [arg for key, value in values.items() for arg in ("--" + key.replace("_", "-"), value)]
            preview = owner_cli("session", verb, *flags)
            with monkeypatch.context() as streams:
                streams.setattr(sys, "stdin", Terminal("yes\n"))
                streams.setattr(sys, "stderr", Terminal())
                receipt = owner_cli("preview", "apply", "--preview-ref", preview["preview_ref"])
        else:
            preview = call(tool, **values)
            receipt = call("apply_preview", preview_ref=preview["preview_ref"], confirmed=True)
        assert preview["requires_confirmation"] and not preview["changes_spotify"]
        assert receipt["status"] == "applied"

    def inventory():
        return (alice.ok("get", web)["sessions"],
                owner_cli("session", "list", "--playlist-ref", cli_ref)["items"],
                call("list_saved_drafts", playlist_ref=mcp_ref)["items"])

    assert inventory() == ([], [], [])
    if surface == "web":
        alice.ok("post", web, json={"session_name": "Night", "track_uris": order, "occurrence_map": mapping})
    else:
        edits = [{"op": "move", "position": 3, "to": 1}]
        if surface == "cli":
            base = owner_cli("workshop", "get", "--playlist-ref", cli_ref)
            draft = owner_cli("draft", "stage", "--playlist-ref", cli_ref, "--expected-revision", base["revision"],
                              "--edits", json.dumps(edits))
        else:
            base = call("get_workshop", playlist_ref=mcp_ref)
            draft = call("stage_draft", playlist_ref=mcp_ref, expected_revision=base["revision"], edits=edits)
        confirm("save", "preview_saved_draft", draft_ref=draft["draft_ref"],
                expected_revision=draft["revision"], name="Night")

    [saved], [local], [remote] = inventory()
    assert saved["session_name"] == "Night" and saved["occurrence_map"] == mapping
    assert saved["track_uris"] == order and local["track_count"] == remote["track_count"] == len(order)
    record_property("owner.W10", "verified_result")
    record_property("owner.W08", "verified_result")
    web_row = f"/workshop/sessions/{saved['id']}"
    assert alice.ok("get", web_row)["session"]["occurrence_map"] == mapping
    for kind, summary in (("cli", local), ("mcp", remote)):
        ref = summary["session_ref"]
        load = [{"op": "load", "session_ref": ref, "expected_revision": summary["revision"]}]
        if kind == "cli":
            detail = owner_cli("session", "get", "--session-ref", ref)
            base = owner_cli("workshop", "get", "--playlist-ref", cli_ref)
            loaded = owner_cli("draft", "stage", "--playlist-ref", cli_ref, "--expected-revision", base["revision"],
                               "--edits", json.dumps(load))
        else:
            detail = call("get_saved_draft", session_ref=ref)
            base = call("get_workshop", playlist_ref=mcp_ref)
            loaded = call("stage_draft", playlist_ref=mcp_ref, expected_revision=base["revision"], edits=load)
        assert not detail["removed_identity"] and detail["revision"] == summary["revision"]
        items = list(loaded["items"])
        while loaded["next_cursor"]:
            if kind == "cli":
                loaded = owner_cli("draft", "get", "--draft-ref", loaded["draft_ref"],
                                   "--cursor", loaded["next_cursor"])
            else:
                loaded = call("get_draft", draft_ref=loaded["draft_ref"], cursor=loaded["next_cursor"])
            assert loaded["items"]
            items.extend(loaded["items"])
            assert len(items) <= len(sources)
        assert [row["source_position"] for row in items] == [index + 1 for index in sources]
    record_property("owner.W09", "verified_result")

    if surface == "web":
        alice.ok("put", web_row, json={"session_name": "Day", "track_uris": order,
                                       "occurrence_map": mapping, "expected_revision": saved["revision"]})
    else:
        selected = local if surface == "cli" else remote
        confirm("edit", "preview_saved_draft_edit", session_ref=selected["session_ref"],
                expected_revision=selected["revision"], name="Day")
    [changed], [updated_cli], [updated_mcp] = inventory()
    assert changed["session_name"] == "Day" and changed["occurrence_map"] == mapping
    for old, new in ((saved, changed), (local, updated_cli), (remote, updated_mcp)):
        assert old["revision"] != new["revision"]
    record_property("owner.W11", "verified_result")
    if surface == "web":
        alice.ok("delete", web_row, json={"expected_revision": changed["revision"]})
    else:
        selected = updated_cli if surface == "cli" else updated_mcp
        confirm("delete", "preview_saved_draft_delete", session_ref=selected["session_ref"],
                expected_revision=selected["revision"])
    assert inventory() == ([], [], [])
    assert fake.uris(TARGET) == before and _executions() == previous
    record_property("owner.W12", "verified_result")
