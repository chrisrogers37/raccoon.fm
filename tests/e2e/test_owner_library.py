"""Library preferences are local to the workspace. Playlist writes are independently observed."""

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_activity_incident_journey import writes
from tests.e2e.test_agent_writes import TARGET
from tests.e2e.test_queued_routine_operations import _executions


def sections(alice):
    return {key: [row["id"] for row in items]
            for key, items in alice.ok("get", "/library?refresh=1")["sections"].items()}


def target(read):
    page = read("library list", section="all", name="Morning Mix")
    row, = page["items"]
    return {"playlist_ref": row["playlist_ref"], "expected_revision": page["revision"]}


@SURFACES
def test_library_preferences(alice, fake, owner, surface, record_property):
    original = sections(alice)
    untouched = fake.playlist(TARGET)
    inventory = [fake.playlist(key) for key in original["playlists"]]
    sizes = [len(item["uris"]) for item in inventory]
    assert len(sizes) == len(set(sizes))  # Each fixture playlist has a distinct size.
    assert original["playlists"][0] == TARGET and not original["hidden"]
    for read in (owner.mcp, owner.cli):
        page = read("library list", section="all", refresh=True)
        assert len(page["items"]) == len(original["playlists"]) and not page["next_cursor"]
        assert [item["track_count"] for item in page["items"]] == sizes
        assert all(item["preferences"]["section"] == "playlists" for item in page["items"])
        assert read("settings get")["default_algorithm"] is None
    record_property("owner.L01", "verified_result")

    editable = alice.ok("get", "/user-playlists")["playlists"]
    assert {row["id"] for row in editable} == set(original["playlists"])
    for read in (owner.mcp, owner.cli):
        options = read("playlist list", access="editable", refresh=True)["items"]
        assert len(options) == len(editable)
        shared, = [row for row in options if not row["owned"]]
        assert shared["collaborative"] and shared["blocked_reason"] == "owner_required"
        assert read("playlist get", playlist_ref=shared["playlist_ref"])["setup"] is None
        owned = read("playlist list", access="owned")
        assert not owned["next_cursor"] and owned["items"] and all(row["owned"] for row in owned["items"])
        assert [row["track_count"] for row in owned["items"]] == [
            len(row["uris"]) for row in inventory if row["owner"] == untouched["owner"]
        ]
    record_property("owner.L02", "verified_result")
    chosen, = [row for row in editable if row["name"] == untouched["name"]]
    assert chosen["id"] == TARGET
    for read in (owner.mcp, owner.cli):
        for criterion in ({"name": chosen["name"]}, {"url": f"https://open.spotify.com/playlist/{TARGET}"}):
            selection = read("playlist resolve", **criterion)
            result = read("playlist get", playlist_ref=selection["playlist_ref"])
            assert result["owned"] and result["track_count"] == len(untouched["uris"])
    record_property("owner.L03", "verified_result")

    for flag, section, desired in (("pinned", "favorites", True), ("hidden", "hidden", True),
                                   ("hidden", "favorites", False), ("pinned", "playlists", False)):
        if surface == "web":
            changed = alice.ok("post", f"/playlist-preferences/{TARGET}/toggle-{flag}", json={})
            assert changed["is_" + flag] is desired
        else:
            args = target(owner)
            review = owner("library update", **args, **{flag: desired})
            assert review["changes"] == {flag: desired} and not review["spotify_write_now"]
            assert owner.apply(review)["status"] == "applied"
        assert TARGET in sections(alice)[section]
        for read in (owner.cli, owner.mcp):
            row, = read("library list", section=section, name="Morning Mix")["items"]
            assert row["preferences"][flag] is desired
    record_property("owner.L04", "verified_result")

    sequence = original["playlists"].copy()
    sequence[:2] = sequence[:2][::-1]
    if surface == "web":
        alice.ok("post", "/playlist-preferences/order", json={"playlist_ids": sequence})
    else:
        review = owner("library move", **target(owner), position=2)
        assert review["before"] == {"section": "playlists", "position": 1}
        assert owner.apply(review)["status"] == "applied"
    assert sections(alice)["playlists"] == sequence
    record_property("owner.L05", "verified_result")

    # Reset must clear hidden rows and favorites as well as the saved sort order.
    for playlist, flag in zip(sequence[:2], ("pinned", "hidden"), strict=True):
        alice.ok("post", f"/playlist-preferences/{playlist}/toggle-{flag}", json={})
    staged = sections(alice)
    assert sequence[0] in staged["favorites"] and sequence[1] in staged["hidden"]

    if surface == "web":
        alice.ok("post", "/playlist-preferences/reset", json={})
    else:
        revision = owner("library list", section="all")["revision"]
        assert owner.apply(owner("library reset", expected_revision=revision))["status"] == "applied"
    assert sections(alice) == original
    assert fake.playlist(TARGET) == untouched and not _executions()
    record_property("owner.L06", "verified_result")


def dated_order(alice):
    view = alice.ok("get", f"/workshop/{TARGET}/current-state")
    return [(row["uri"], row["added_at"]) for row in view["current_tracks"]]


def web_action(alice, kind, **intent):
    context = alice.ok("post", f"/playlist/{TARGET}/live-context", json={"kind": kind, **intent})["context"]
    binding = context["review_binding"]
    data = {"reviewed_scope": binding["scope"]}
    if kind == "privacy":
        alice.write(f"/playlist/{TARGET}/toggle-visibility", json={**data, **intent})
    else:
        if kind == "undo":
            data.update(reviewed_before_order=binding["before_order"], reviewed_history=binding["history"])
        alice.write(f"/{kind}/{TARGET}", data={**data, **intent.get("form", {})})


@SURFACES
def test_direct_actions(alice, fake, owner, surface, record_property):
    before = fake.playlist(TARGET)
    order = before["uris"]
    dated = dated_order(alice)
    assert [uri for uri, _ in dated] == order and all(date for _, date in dated)
    mutations = writes(fake)
    refs = {read: target(read)["playlist_ref"] for read in (owner.cli, owner.mcp)}
    current = owner.playlist(TARGET) if surface != "web" else None
    if surface == "web":
        intent = {"kind": "shuffle", "exact_order": True, "form": {"algorithm": "NewestFirstShuffle", "jitter": "1"}}
        path = f"/playlist/{TARGET}/live-context"
        preview = alice.ok("post", path, json=intent)["context"]["action"]["order"]
        assert preview["position_mapping"] == list(range(len(order), 0, -1)) and preview["move_count"] > 0
        assert writes(fake) == mutations and not _executions() and dated_order(alice) == dated
        approval = {"json": {"preview_ref": preview["preview_ref"], "confirmed": True},
                    "headers": {"Idempotency-Key": preview["request_key"]}}
        accepted = alice.queued(f"/shuffle/{TARGET}", **approval)
        assert accepted["state"] == "succeeded" and accepted["result"]["bookkeeping"]["history"] == "confirmed"
        settled = writes(fake)
        assert alice.queued(f"/shuffle/{TARGET}", **approval)["id"] == accepted["id"]
        assert writes(fake) == settled
    else:
        preview = owner("playlist shuffle", playlist_ref=current, algorithm_name="NewestFirstShuffle",
                        algorithm_params={"jitter": 1})
        assert preview["position_mapping"] == list(range(len(order), 0, -1))
        assert fake.uris(TARGET) == order
        owner.execute(alice, preview)
    assert fake.uris(TARGET) == order[::-1] != order and dated_order(alice) == dated[::-1]
    assert len(writes(fake)) - len(mutations) == preview["move_count"]
    if surface == "web":
        no_change = alice.ok("post", path, json=intent)["context"]["action"]["order"]
        assert "preview_ref" not in no_change and "request_key" not in no_change
    else:
        no_change = owner("playlist shuffle", playlist_ref=current, algorithm_name="NewestFirstShuffle",
                          algorithm_params={"jitter": 1})
        assert no_change["status"] == "no_changes"
    assert not no_change["changes_spotify"] and not no_change["move_count"]
    assert len(writes(fake)) - len(mutations) == preview["move_count"]
    record_property("owner.L08", "verified_effect")

    previous = _executions()
    operation_id, = previous
    for read in (owner.mcp, owner.cli):
        entry, = [item for item in read("activity list")["items"] if item["type"] in ("shuffle", "workshop_commit")]
        assert entry["type"] == "shuffle" and entry["run_ref"]
    run = entry["run_ref"]
    assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
    retained = owner.mcp("operation get", run_ref=run)
    assert retained == owner.cli("operation get", run_ref=run) and retained["effect"] == "target_verified"

    def inspect(expected, comparison):
        prior, playlist = _executions(), fake.playlist(TARGET)
        response = alice.post(f"/api/playlist/{TARGET}/inspect-live",
                              json={"kind": "tracks", "desired_track_uris": order[::-1]})
        assert response.status_code == (200 if comparison == "match" else 502)
        operation = response.json()["operation"]
        assert operation["resources"][0]["current_track_uris"] == expected
        if comparison == "match":
            assert operation["aggregate_status"] == "complete"
        else:
            assert operation["error_code"] == "intent_not_observed"
        for read, ref in refs.items():
            assert read("playlist get", playlist_ref=ref)["track_count"] == len(expected)
            assert read("workshop get", playlist_ref=ref)["total"] == len(expected)
            observed = read("playlist inspect", playlist_ref=ref, run_ref=run)
            assert observed["inspection_only"] and observed["track_count"] == len(expected)
            assert observed["comparison"] == comparison and observed["run"] == retained
        assert fake.playlist(TARGET) == playlist and _executions() == prior

    inspect(order[::-1], "match")

    for read, ref in refs.items():
        history = read("playlist history", playlist_ref=ref)
        assert history["eligible"] == (owner.surface == ("cli" if read == owner.cli else "mcp"))
    if surface == "web":
        web_action(alice, "undo")
    else:
        history = owner("playlist history", playlist_ref=current)
        assert history["undo_steps"] == 1
        owner.execute(alice, owner("playlist undo", playlist_ref=current, expected_revision=history["revision"]))
        assert owner("playlist history", playlist_ref=current)["undo_steps"] == 0
    assert fake.uris(TARGET) == order
    inspect(order, "mismatch")
    record_property("owner.L07", "verified_result")
    record_property("owner.L09", "verified_effect")

    desired = not before["public"]
    if surface == "web":
        web_action(alice, "privacy", public=desired)
    else:
        owner.execute(alice, owner("playlist visibility", playlist_ref=current, public=desired))
    assert fake.playlist(TARGET)["public"] is desired and fake.uris(TARGET) == order
    assert len(_executions()) == 3
    record_property("owner.L10", "verified_effect")
