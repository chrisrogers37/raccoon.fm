"""Compare, save and unlink exact source, collection and archive changes."""

from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_live_operation_outcomes import SOURCE, TARGET
from tests.e2e.test_queued_direct_operations import complete
from tests.e2e.test_queued_routine_operations import _executions
from tests.routes.test_owner_authoring import GRAPH
from tests.routine_flow import save_setup

BASE = f"/playlist/{TARGET}"


def context(alice):
    return alice.ok("get", BASE + "/setup/context")["context"]


def save(alice, owner, *changes, playlist_ref=None):
    if owner.surface == "web":
        previous = context(alice)["configuration_revision"]
        save_setup(alice, TARGET, list(changes))
        assert context(alice)["configuration_revision"] != previous
        return
    view = owner("setup get", playlist_ref=playlist_ref or owner.playlist(TARGET))
    preview = owner("setup save", playlist_ref=view["playlist_ref"], expected_revision=view["revision"],
                    changes=list(changes), section_digests=view["section_digests"])
    assert not preview["changes_timers"] and not preview["spotify_write_now"]
    assert context(alice)["configuration_revision"] == view["revision"]
    receipt = owner.apply(preview)
    assert receipt["revision"] == context(alice)["configuration_revision"] != view["revision"]


@SURFACES
def test_sources(alice, fake, owner, surface, record_property):
    before = fake.playlists()
    initial = context(alice)
    assert not initial["sources"] and not initial["routines"] and not initial["collection"]
    pins = f"/workshop/{TARGET}/locks"
    assert alice.ok("get", pins)["locks"] == []
    web = surface == "web"
    proposal = {"routine": GRAPH, "changes": [{"op": "add_search_source", "query": "quiet"}],
                "pin": {"position": 1, "action": "pin"}}
    single = {"trigger": GRAPH["trigger"], "steps": [{"action": "shuffle", "method": "newest_first"}]}
    for command, body in (("graph draft", GRAPH), ("routine draft", single)):
        plan = (alice.ok("post", "/routines/draft", json=body)["routine"] if web else owner(command, **body))
        assert plan["safety"]["draft_only"] and plan["execution"]["support"] == "supported"
    if web:
        review = alice.ok("post", BASE + "/routines/graph/review", json=proposal)
        assert "approval" not in review
        draft = review["comparison"]
    else:
        ref = owner.playlist(TARGET)
        info = owner("playlist setup", playlist_ref=ref, pin_position=1)
        assert info["existing_routine_count"] == info["saved_source_count"] == info["active_pin_count"] == 0
        draft = owner("playlist draft", playlist_ref=ref, **proposal)
    record_property("owner.S01", "verified_result")
    assert draft["proposed"]["saved_source_count"] == draft["proposed"]["active_pin_count"] == 1
    assert "link_collection" in draft["missing"] and context(alice) == initial
    assert alice.ok("get", pins)["locks"] == []
    record_property("owner.S02", "verified_result")
    if web:
        save(alice, owner, {"op": "add_playlist_source", "playlist_id": SOURCE})
    else:
        preview = owner("source watch", playlist_ref=ref, expected_revision=initial["configuration_revision"],
                        url="https://open.spotify.com/playlist/" + SOURCE)
        assert not preview["auto_schedule"] and not preview["runs_now"]
        owner.apply(preview)
    watched = context(alice)
    source, = watched["sources"]
    assert source["playlist_id"] == SOURCE and not watched["routines"] and not watched["routine_only_sources"]
    record_property("owner.S06", "verified_result")
    if web:
        selector, count = {"source_id": source["id"]}, {"raid_count": 8}
    else:
        current = owner("setup get", playlist_ref=ref)
        item, = current["sources"]
        assert current["saved_source_count"] == 1 and current["routine_only_source_count"] == 0
        assert item["count"] == source["raid_count"] and current["collection"] is None
        selector, count = {"source_ref": item["source_ref"]}, {"count": 8}
    record_property("owner.S05", "verified_result")
    save(alice, owner, {"op": "set_source_count", **selector, **count})
    assert context(alice)["sources"] == [{**source, "raid_count": 8}]
    assert not _executions() and fake.playlists() == before
    record_property("owner.S03", "verified_result")
    record_property("owner.S07", "verified_result")
    if not web:
        selector["source_ref"] = owner("setup get", playlist_ref=ref)["sources"][0]["source_ref"]
    save(alice, owner, {"op": "remove_source", **selector})
    assert not context(alice)["sources"] and not alice.ok("get", "/routines")["routines"]
    assert fake.playlists() == before and not _executions()
    record_property("owner.S08", "verified_result")


@SURFACES
def test_assets(alice, fake, owner, surface, record_property):
    target = fake.playlist(TARGET)
    web = surface == "web"
    # Resolve the unchanged target once per grant. Still refresh setup before every decision.
    ref = None if web else owner.playlist(TARGET)

    def create(kind, endpoint, body, journey):
        old = {p["id"] for p in fake.playlists()}
        standalone = kind == "asset"
        if web:
            response = complete(alice, "/api" + BASE + endpoint, key=kind, json=body)
            assert response["result"]["privacy_confirmed"]
        else:
            args = body if standalone else {"create_new": True,
                                             "expected_revision": owner("setup get", playlist_ref=ref)["revision"]}
            receipt = owner.execute(alice, owner(kind + " " + ("create" if standalone else "link"),
                                                 playlist_ref=ref, **args))
            result = owner("asset result", run_ref=receipt["run_ref"])
            assert result["outcome"] == "created" and result["privacy_confirmed"]
            assert result["asset_ref"] and result["linked"] is not standalone
        created, = {p["id"] for p in fake.playlists()} - old
        asset = fake.playlist(created)
        assert not asset["public"] and asset["owner"] == target["owner"]
        if web:
            assert response["result"]["playlist"]["id"] == created
        else:
            expected = owner("workshop get", playlist_ref=owner.playlist(created))
            assert expected["status"] == "ready" and expected["revision"]
            assert owner("workshop get", playlist_ref=result["asset_ref"]) == expected
            if not standalone:
                linked = owner("setup get", playlist_ref=ref)[kind]["asset_ref"]
                assert owner("workshop get", playlist_ref=linked) == expected
        if standalone:
            assert asset["name"] == body["name"]
        assert fake.playlist(TARGET) == target
        current = context(alice)
        if standalone:
            assert not current["collection"] and not current["archive"]
        else:
            assert current[kind]["playlist_id"] == created
        record_property("owner." + journey, "verified_effect")
        return created

    separate = create("asset", "/setup/spotify-playlists", {"purpose": "archive", "name": "Standalone"}, "S04")
    collection = create("collection", "/raid-link", {"create_new": True, "target_playlist_name": "Morning Mix"}, "S09")
    archive = create("archive", "/pair", {"create_new": True, "production_playlist_name": "Morning Mix"}, "S13")
    view = context(alice) if web else owner("setup get", playlist_ref=ref)
    assert view["archive"]["auto_archive_on_remove"] and not view["collection"]["drip_enabled"]
    record_property("owner.S12", "verified_result")
    flag = "value" if web else "auto_archive_on_remove"
    previous = context(alice)["collection"]
    save(alice, owner, {"op": "set_auto_archive", flag: False}, playlist_ref=ref)
    changed = context(alice)
    assert changed["archive"]["auto_archive_on_remove"] is False and changed["collection"] == previous
    record_property("owner.S14", "verified_result")
    save(alice, owner, {"op": "set_drip", "drip_enabled": True, "drip_count": 5}, playlist_ref=ref)
    interim = context(alice)
    assert interim["archive"]["auto_archive_on_remove"] is False
    assert interim["collection"]["drip_enabled"] and interim["collection"]["drip_count"] == 5
    save(alice, owner, {"op": "set_drip", "drip_count": 7}, playlist_ref=ref)
    saved = context(alice)
    assert saved["collection"]["drip_enabled"] and saved["collection"]["drip_count"] == 7
    assert saved["archive"]["auto_archive_on_remove"] is False
    record_property("owner.S10", "verified_result")
    save(alice, owner, {"op": "unlink_collection"}, playlist_ref=ref)
    unlinked = context(alice)
    assert unlinked["collection"] is None and unlinked["archive"] == saved["archive"]
    save(alice, owner, {"op": "unpair_archive"}, playlist_ref=ref)
    final = context(alice)
    assert final["collection"] is None and final["archive"] is None
    assert {separate, collection, archive} <= {p["id"] for p in fake.playlists()}
    assert fake.playlist(TARGET) == target
    record_property("owner.S11", "verified_result")
    record_property("owner.S15", "verified_result")
