"""Library preferences are local to the workspace. Playlist writes are independently observed."""

from tests.e2e.owner_clients import SURFACES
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
    assert original["playlists"][0] == TARGET and not original["hidden"]
    for read in (owner.mcp, owner.cli):
        page = read("library list", section="all", refresh=True)
        assert len(page["items"]) == len(original["playlists"]) and not page["next_cursor"]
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
        assert all(row["owned"] for row in read("playlist list", access="owned")["items"])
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

    if surface == "web":
        alice.ok("post", "/playlist-preferences/reset", json={})
    else:
        revision = owner("library list", section="all")["revision"]
        assert owner.apply(owner("library reset", expected_revision=revision))["status"] == "applied"
    assert sections(alice) == original
    assert fake.playlist(TARGET) == untouched and not _executions()
    record_property("owner.L06", "verified_result")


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
    refs = {read: target(read)["playlist_ref"] for read in (owner.cli, owner.mcp)}
    current = owner.playlist(TARGET) if surface != "web" else None
    if surface == "web":
        web_action(alice, "shuffle", form={"algorithm": "NewestFirstShuffle", "jitter": "1"})
    else:
        preview = owner("playlist shuffle", playlist_ref=current, algorithm_name="NewestFirstShuffle",
                        algorithm_params={"jitter": 1})
        assert preview["position_mapping"] == list(range(len(order), 0, -1))
        assert fake.uris(TARGET) == order
        owner.execute(alice, preview)
    assert fake.uris(TARGET) == order[::-1] != order
    record_property("owner.L08", "verified_effect")

    previous = _executions()
    operation_id, = previous
    run = owner.mcp("activity list")["items"][0]["run_ref"]
    assert alice.ok("get", f"/activity/runs/{run}")["operation"]["id"] == operation_id
    alice.ok("post", f"/playlist/{TARGET}/inspect-live", json={"kind": "tracks", "desired_track_uris": order[::-1]})
    for read, ref in refs.items():
        observed = read("playlist inspect", playlist_ref=ref, run_ref=run)
        assert observed["inspection_only"] and observed["track_count"] == len(order)
        assert observed["run"]["run_ref"] == run and observed["run"]["effect"] == "target_verified"
    assert fake.uris(TARGET) == order[::-1] and _executions() == previous
    record_property("owner.L07", "verified_result")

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
    record_property("owner.L09", "verified_effect")

    desired = not before["public"]
    if surface == "web":
        web_action(alice, "privacy", public=desired)
    else:
        owner.execute(alice, owner("playlist visibility", playlist_ref=current, public=desired))
    assert fake.playlist(TARGET)["public"] is desired and fake.uris(TARGET) == order
    assert len(_executions()) == 3
    record_property("owner.L10", "verified_effect")
