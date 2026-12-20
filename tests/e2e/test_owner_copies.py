"""Occurrence identity, private staging and durable pins across the three Workshop surfaces."""

import json
import re

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import APP, pid
from tests.e2e.owner_clients import SURFACES
from tests.e2e.test_pages import Visit
from tests.e2e.test_pages import browser as browser
from tests.e2e.test_playlist_workspace import _close_tool, _open_tool, _panel, _rows, _shown
from tests.e2e.test_queued_routine_operations import _executions

DUP = pid("alice-on-repeat")
URL = f"https://open.spotify.com/playlist/{DUP}"
PATH = f"/workshop/{DUP}"
IMPORT = pid("alice-morning-mix")
IMPORT_URL = f"https://open.spotify.com/playlist/{IMPORT}"


def _newest_first(page):
    _open_tool(page, "Shuffle options")
    page.get_by_label("Shuffle algorithm", exact=True).select_option("NewestFirstShuffle")
    page.locator("#tools-param-jitter").fill("1")
    with page.expect_response(APP + "/api" + PATH + "/preview-shuffle"):
        _panel(page).get_by_role("button", name="Preview shuffle", exact=True).click()
    _close_tool(page)


def _discard(page, start):
    page.get_by_role("button", name="Discard draft changes", exact=True).click()
    page.get_by_role("button", name="Discard draft", exact=True).click()
    expect(_rows(page)).to_have_count(len(start))
    expect(_rows(page).first).to_have_attribute("data-occurrence", start[0][0])
    assert _shown(page) == start


def _browser_draft(browser, alice, before, catalog, external):
    view = Visit(browser, "desktop")
    try:
        view.context.add_cookies([{"name": c.name, "value": c.value, "url": APP} for c in alice.http.cookies])
        page = view.page
        page.set_default_timeout(10000)
        page.goto(APP + PATH, wait_until="networkidle")
        start = _shown(page)
        assert [uri for _, uri in start] == before and start[1][0] != start[6][0]
        _rows(page).nth(6).get_by_role("button", name=re.compile("^Actions for ")).click()
        page.get_by_role("button", name="Move up", exact=True).click()
        expect(_rows(page).nth(5)).to_have_attribute("data-occurrence", start[6][0])
        assert _shown(page)[1] == start[1]
        _newest_first(page)
        expect(_rows(page).first).to_have_attribute("data-occurrence", start[-1][0])
        assert _shown(page) == start[::-1]
        _discard(page, start)

        # The first catalog hit is also on the imported playlist. Only the latter has a date.
        _open_tool(page, "Add tracks")
        page.get_by_role("searchbox", name="Track, artist or album").fill("Velvet")
        page.get_by_role("button", name="Search tracks", exact=True).click()
        results = _panel(page).locator(".sh-tools-track")
        results.nth(1).get_by_role("button", name="Add to draft", exact=True).click()
        _close_tool(page)
        _open_tool(page, "Import playlist")
        page.get_by_label("Playlist link, ID or name", exact=True).fill(IMPORT_URL)
        page.get_by_role("button", name="Load playlist", exact=True).click()
        results.nth(11).get_by_role("button", name="Add to draft", exact=True).click()
        _close_tool(page)
        expect(_rows(page)).to_have_count(len(start) + 2)
        *live, song, imported = _shown(page)
        assert live == start and (song[1], imported[1]) == (catalog, external)
        _newest_first(page)
        expect(_rows(page).first).to_have_attribute("data-occurrence", imported[0])
        assert _shown(page) == [imported, *reversed(start), song]
        _discard(page, start)

        # Match the delegated draft with an extra dated copy ahead of its live twin.
        _open_tool(page, "Add tracks")
        results.first.get_by_role("button", name="Add to draft", exact=True).click()
        _close_tool(page)
        _open_tool(page, "Import playlist")
        page.get_by_label("Playlist link, ID or name", exact=True).fill(URL)
        with page.expect_response(APP + "/api/workshop/load-external-playlist"):
            page.get_by_role("button", name="Load playlist", exact=True).click()
        expect(results).to_have_count(len(start))
        expect(_panel(page).get_by_role("button", name="Add missing tracks to draft")).to_be_disabled()
        results.last.get_by_role("button", name="Add another copy", exact=True).click()
        _close_tool(page)
        expect(_rows(page)).to_have_count(len(start) + 2)
        *live, song, copy = _shown(page)
        assert live == start and song[1] == external and copy[1] == before[-1] and copy[0] != start[-1][0]
        for index, new_row in enumerate((song, copy)):
            _rows(page).nth(len(start) + index).get_by_role("button", name=re.compile("^Actions for ")).click()
            controls = page.locator("#workshop-selection")
            controls.get_by_label("Move to position", exact=True).fill(str(index + 1))
            controls.get_by_role("button", name="Move", exact=True).press("Enter")
            expect(_rows(page).nth(index)).to_have_attribute("data-occurrence", new_row[0])
        assert _shown(page) == [song, copy, *start]
        _newest_first(page)
        expect(_rows(page).first).to_have_attribute("data-occurrence", copy[0])
        assert _shown(page) == [copy, *reversed(start), song]
        _discard(page, start)
        assert not view.problems
    finally:
        view.close()


def _draft_version(draft):
    return {"draft_ref": draft["draft_ref"], "expected_revision": draft["revision"]}


@SURFACES
def test_private_draft(alice, fake, owner, surface, request, record_property):
    before = fake.uris(DUP)
    assert len(before) == 10 and before[1] == before[6]
    state = alice.ok("get", PATH + "/current-state")
    assert state["current_track_uris"] == before
    picks = {"query": "Velvet", "limit": 3}
    web_tracks = alice.ok("post", "/workshop/search", json=picks)["tracks"]
    web_more = alice.ok("post", "/workshop/search", json={**picks, "offset": 3})
    assert web_more["offset"] == 3 and len(web_more["tracks"]) == 3
    assert web_more["tracks"][0]["uri"] != web_tracks[0]["uri"]
    external = alice.ok("post", "/workshop/load-external-playlist", json={"url": URL})
    assert [row["uri"] for row in external["tracks"]] == before
    # The external copy ties the newest live occurrence. The catalog pick has no date.
    mixed = alice.ok("post", PATH + "/preview-shuffle", json={
        "algorithm": "NewestFirstShuffle", "jitter": 1,
        "tracks": [web_tracks[0], external["tracks"][-1], *state["current_tracks"]],
    })
    assert mixed["shuffled_sources"] == [1, *range(11, 1, -1), 0]
    assert mixed["shuffled_uris"] == [before[-1], *reversed(before), web_tracks[0]["uri"]]
    assert fake.uris(IMPORT)[11] == web_tracks[0]["uri"]
    assert not set(before).intersection(row["uri"] for row in web_tracks[:2])
    copies = [before.index(uri) + 1 if uri in before[:i] else None for i, uri in enumerate(before)]
    for read in (owner.cli, owner.mcp):
        ref = read("playlist resolve", url=URL)["playlist_ref"]
        live = read("workshop get", playlist_ref=ref)
        assert live["total"] == len(before)
        assert [row["duplicate_of"] for row in live["items"]] == copies
        assert live["items"][6]["occurrence_ref"] != live["items"][1]["occurrence_ref"]
        assert not read("pin list", playlist_ref=ref)["active_pin_count"]
        results = read("track search", **picks)
        assert len(results["items"]) == len(web_tracks) == 3 and results["next_offset"] == 3
        more = read("track search", **picks, offset=results["next_offset"])
        assert [row["position"] for row in more["items"]] == [4, 5, 6]
        assert more["items"][0]["occurrence_ref"] != results["items"][0]["occurrence_ref"]
        page = read("playlist external", url=URL)["tracks"]
        assert page["total"] == len(before) and [row["duplicate_of"] for row in page["items"]] == copies
        assert "spotify:track:" not in json.dumps([page, live, results, more])
    for journey in ("W01", "W02", "W03"):
        record_property("owner." + journey, "verified_result")

    if surface == "web":
        _browser_draft(request.getfixturevalue("browser"), alice, before, web_tracks[1]["uri"], web_tracks[0]["uri"])
    else:
        ref = owner.playlist(DUP)
        current = owner("workshop get", playlist_ref=ref)
        start = {"playlist_ref": ref, "expected_revision": current["revision"]}
        first = owner("draft stage", **start, edits=[])
        draft = owner("draft stage", **start, edits=[{"op": "move", "position": 7, "to": 6}])
        assert draft["draft_ref"] != first["draft_ref"]
        assert owner("draft get", draft_ref=draft["draft_ref"]) == draft
        assert [row["source_position"] for row in draft["items"]] == [1, 2, 3, 4, 5, 7, 6, 8, 9, 10]
        preview = owner("draft shuffle", **_draft_version(draft), algorithm_name="NewestFirstShuffle",
                        algorithm_params={"jitter": 1})
        assert [row["source_position"] for row in preview["items"]] == list(range(10, 0, -1))
        assert owner("draft discard", **_draft_version(preview)) == {"status": "discarded"}
        if surface == "cli":
            from raccoon_cli.client import Problem

            with pytest.raises(Problem, match="^not_found$"):
                owner("draft get", draft_ref=preview["draft_ref"])
        else:
            owner("draft get", draft_ref=preview["draft_ref"], expected_error="not_found")
        pick = owner("track search", **picks)["items"][0]
        copy = owner("playlist external", url=URL)["tracks"]["items"][-1]
        added = owner("draft stage", **start, edits=[
            {"op": "add", "position": 1, "catalog": picks, "occurrence_refs": [pick["occurrence_ref"]]},
            {"op": "add", "position": 2, "external": {"url": URL}, "occurrence_refs": [copy["occurrence_ref"]]},
        ])
        ordered = owner("draft shuffle", **_draft_version(added), algorithm_name="NewestFirstShuffle",
                        algorithm_params={"jitter": 1})
        assert [(row["source"], row["source_position"]) for row in ordered["items"]] == [
            ("external", 10), *(("live", i) for i in range(10, 0, -1)), ("catalog", 1),
        ]
        assert owner("draft discard", **_draft_version(ordered)) == {"status": "discarded"}
        pick = owner("track search", **picks)["items"][1]
        imported = owner("playlist external", url=IMPORT_URL)["tracks"]["items"][11]
        staged = owner("draft stage", **start, edits=[
            {"op": "add", "catalog": picks, "occurrence_refs": [pick["occurrence_ref"]]},
            {"op": "add", "external": {"url": IMPORT_URL}, "occurrence_refs": [imported["occurrence_ref"]]},
        ])
        sorted_draft = owner("draft shuffle", **_draft_version(staged), algorithm_name="NewestFirstShuffle",
                             algorithm_params={"jitter": 1})
        assert [(row["source"], row["source_position"]) for row in sorted_draft["items"]] == [
            ("external", 12), *(("live", i) for i in range(10, 0, -1)), ("catalog", 2),
        ]
        assert owner("draft discard", **_draft_version(sorted_draft)) == {"status": "discarded"}
        assert owner("draft get", draft_ref=first["draft_ref"]) == first
    assert fake.uris(DUP) == before and not _executions() and not alice.ok("get", PATH + "/sessions")["sessions"]
    for journey in ("W04", "W05", "W06", "W07"):
        record_property("owner." + journey, "verified_result")


@SURFACES
def test_exact_duplicate_pin(alice, fake, owner, surface, record_property):
    before = fake.uris(DUP)
    dates = [t["added_at"] for t in alice.ok("get", PATH + "/current-state")["current_tracks"]]
    assert before[1] == before[6] and dates[1] != dates[6]
    locks = PATH + "/locks"
    ref = owner.playlist(DUP) if surface != "web" else None
    pick = {"position": 1, "track_uri": before[1], "added_at": dates[1]}

    def change(command, **fields):
        revision = owner("pin list", playlist_ref=ref)["revision"]
        return owner.apply(owner(command, playlist_ref=ref, expected_revision=revision, **fields))

    if surface == "web":
        saved = alice.ok("post", locks + "/toggle", json=pick)["lock"]
        assert saved["position"] == 1 and saved["lock_tier"] == "standard"
        alice.ok("post", locks + "/toggle", json={**pick, "lock_id": saved["id"]})
    else:
        saved = change("pin update", position=2, action="pin")
        assert saved["tier"] == "standard" and saved["expires_at"]
        change("pin update", pin_ref=saved["pin_ref"], action="make_permanent")
    lock, = alice.ok("get", locks)["locks"]
    assert lock["position"] == 1 and lock["lock_tier"] == "super" and not lock["expires_at"]
    assert not _executions() and fake.uris(DUP) == before
    record_property("owner.W16", "verified_result")

    for read in (owner.cli, owner.mcp):
        target = read("playlist resolve", url=URL)["playlist_ref"]
        pin, = read("pin list", playlist_ref=target)["items"]
        assert pin["current_position"] == 2 and pin["proof"] == "date"
        assert read("pin get", playlist_ref=target, position=2)["pin"] == pin
        assert read("pin get", playlist_ref=target, position=7)["pin"] is None
    record_property("owner.W15", "verified_result")

    indices = [9, 1, 8, 7, 6, 5, 4, 3, 2, 0]
    expected = [before[i] for i in indices]

    def verify_order(order, stamps, count):
        actual = alice.ok("get", PATH + "/current-state")["current_tracks"]
        assert fake.uris(DUP) == order and [t["added_at"] for t in actual] == stamps
        assert len(_executions()) == count
        lock, = alice.ok("get", locks)["locks"]
        assert lock["position"] == 1 and lock["lock_tier"] == "super"

    moved_dates = [dates[i] for i in indices]
    if surface == "web":
        alice.write(PATH + "/commit", json={"baseline_track_uris": before, "track_uris": expected,
                                            "sources": indices, "baseline_added_at": dates})
    else:
        shuffle = owner("playlist shuffle", playlist_ref=ref, algorithm_name="NewestFirstShuffle",
                        algorithm_params={"jitter": 1})
        preview = owner("playlist reorder", playlist_ref=ref)
        for field in ("pinned_positions", "position_mapping", "move_count"):
            assert shuffle[field] == preview[field]
        assert not _executions() and fake.uris(DUP) == before
        assert preview["pinned_positions"] == [2] and preview["position_mapping"] == [i + 1 for i in indices]
        owner.execute(alice, preview)
        assert owner("playlist reorder", playlist_ref=ref)["status"] == "no_changes"
    verify_order(expected, moved_dates, 1)
    if surface != "web":
        # Recreate the same dated copies, then freshly review and confirm the shuffle too.
        alice.write(PATH + "/commit", json={"baseline_track_uris": expected, "track_uris": before,
                                            "sources": [indices.index(i) for i in range(len(indices))],
                                            "baseline_added_at": moved_dates})
        verify_order(before, dates, 2)
        again = owner("playlist shuffle", playlist_ref=ref, algorithm_name="NewestFirstShuffle",
                      algorithm_params={"jitter": 1})
        assert again["position_mapping"] == preview["position_mapping"] and again["pinned_positions"] == [2]
        owner.execute(alice, again)
        verify_order(expected, moved_dates, 3)
    record_property("owner.W14", "verified_effect")
    if surface == "web":
        alice.ok("post", locks + "/unlock-all", json={})
    else:
        assert change("pin clear")["removed"] == 1
    assert not alice.ok("get", locks)["locks"] and fake.uris(DUP) == expected
    record_property("owner.W17", "verified_result")
