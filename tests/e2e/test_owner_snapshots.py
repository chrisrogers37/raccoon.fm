"""Restore the selected duplicate-bearing snapshot, then delete only that snapshot."""

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_activity_incident_journey import writes
from tests.e2e.test_owner_copies import DUP
from tests.e2e.test_queued_direct_operations import complete

PATH = f"/playlist/{DUP}/snapshots"


@SURFACES
def test_snapshot_history(alice, fake, owner, surface, record_property):
    before = fake.uris(DUP)
    assert len(set(before)) < len(before)
    description = "Original sequence"
    web = surface == "web"
    if web:
        alice.ok("post", PATH, json={"playlist_name": "On Repeat", "track_uris": before,
                                      "trigger_description": description})
    else:
        ref = owner.playlist(DUP)
        owner.apply(owner("snapshot create", playlist_ref=ref, description=description))
    saved, = alice.ok("get", PATH)["snapshots"]
    assert saved["trigger_description"] == description and saved["track_count"] == len(before)
    record_property("owner.A12", "verified_result")
    path = f"/snapshots/{saved['id']}"
    viewed = alice.ok("get", path)["snapshot"]
    assert viewed["track_uris"] == before and viewed["snapshot_type"] == "manual"
    if not web:
        row, = owner("snapshot list", playlist_ref=ref)["items"]
        assert row["track_count"] == len(before) and row["snapshot_type"] == "manual"
        selector = {"snapshot_ref": row["snapshot_ref"]}
        assert owner("snapshot get", **selector) == row
        page = owner("snapshot tracks", **selector, limit=1)
        tail = owner("snapshot tracks", **selector, cursor=page["next_cursor"])
        assert tail["revision"] == page["revision"] == row["revision"]
        items = page["items"] + tail["items"]
        assert len({item["occurrence_ref"] for item in items}) == len(before)
        assert [item["duplicate_of"] for item in items] == [
            before.index(uri) + 1 if before.index(uri) != index else None for index, uri in enumerate(before)
        ]
        selected = {**selector, "expected_revision": row["revision"]}
    record_property("owner.A10", "verified_result")
    record_property("owner.A11", "verified_result")

    if web:
        stale = alice.ok("get", path + "/restore-context")["context"]["review_binding"]
    changed = before[1:] + before[:1]
    complete(alice, f"/api/workshop/{DUP}/commit", key="rotate", json={
        "baseline_track_uris": before, "track_uris": changed,
    })
    assert fake.uris(DUP) == changed != before
    if web:
        restore = "/api" + path + "/restore"
        mutations = writes(fake)
        response = alice.post(restore, headers={"Idempotency-Key": "stale"}, json={
            "reviewed_scope": stale["scope"], "reviewed_before_order": stale["before_order"],
        })
        assert response.status_code == 202
        refused = alice.wait_operation(response.headers["Location"], response.json()["operation_id"])
        assert refused["state"] == "failed" and refused["result"]["operation"]["error_code"] == "resource_changed"
        assert writes(fake) == mutations and fake.uris(DUP) == changed
        context = alice.ok("get", path + "/restore-context")["context"]
        assert context["current"]["track_uris"] == changed and context["action"]["desired_track_uris"] == before
        binding = context["review_binding"]
        complete(alice, restore, key="restore", json={
            "reviewed_scope": binding["scope"], "reviewed_before_order": binding["before_order"],
        })
    else:
        review = owner("snapshot restore", **selected)
        assert fake.uris(DUP) == changed
        owner.execute(alice, review)
    assert fake.uris(DUP) == before
    record_property("owner.A14", "verified_effect")
    ids = {s["id"] for s in alice.ok("get", PATH)["snapshots"]}
    if web:
        alice.ok("delete", path)
    else:
        owner.apply(owner("snapshot delete", **selected))
    assert saved["id"] in ids and {s["id"] for s in alice.ok("get", PATH)["snapshots"]} == ids - {saved["id"]}
    assert fake.uris(DUP) == before
    record_property("owner.A13", "verified_result")
